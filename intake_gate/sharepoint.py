import hashlib
import json
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx

from intake_gate.auth import AuthProvider
from intake_gate.contracts import AllClearSignal, NotApprovedSignal

WriteMode = Literal["in_place_append", "subfolder"]


@dataclass(frozen=True)
class SharePointFileCandidate:
    item_id: str
    name: str
    etag: str
    parent_path: str
    size: int


class SharePointConnector(Protocol):
    def poll_delta(self, delta_link: str | None = None) -> dict[str, Any]: ...

    def download_pdf(self, item_id: str) -> bytes | dict[str, Any]: ...

    def write_reviewed_pdf(
        self,
        item_id: str,
        filename: str,
        stamped_pdf: bytes,
        signal: AllClearSignal | NotApprovedSignal,
    ) -> dict[str, Any]: ...


def _summary_fields(signal: AllClearSignal | NotApprovedSignal) -> dict[str, Any]:
    if isinstance(signal, AllClearSignal):
        return {
            "ApprovalStatus": "Approved",
            "UsefulnessScore": round(signal.usefulness_score, 2),
            "ValidationJobId": signal.job_id,
            "ValidationSummary": "ALL CLEAR - Conforms to SOP and gold-standard criteria.",
        }
    return {
        "ApprovalStatus": "Not Approved",
        "UsefulnessScore": round(signal.usefulness_score, 2),
        "ValidationJobId": signal.job_id,
        "ValidationSummary": signal.remediation.summary[:255],
    }


class GraphSharePointConnector:
    """Read and write SharePoint Document Library PDFs via Microsoft Graph v1.0."""

    def __init__(
        self,
        drive_id: str,
        auth: AuthProvider,
        graph_base_url: str = "https://graph.microsoft.com",
        folder_path: str = "",
        write_mode: WriteMode = "in_place_append",
        timeout: float = 30.0,
    ) -> None:
        self._drive_id = drive_id.strip()
        self._auth = auth
        self._base = graph_base_url.strip().rstrip("/")
        self._folder_path = folder_path.strip("/")
        self._write_mode = write_mode
        self._http = httpx.Client(timeout=timeout, follow_redirects=True)

    def close(self) -> None:
        self._http.close()

    def _map_http_error(self, resp: httpx.Response, action: str) -> dict[str, Any]:
        if resp.status_code == 429:
            return {
                "error": f"SharePoint Graph throttled during {action}",
                "code": "sharepoint_throttled",
                "status": 429,
                "retry_after": resp.headers.get("Retry-After"),
            }
        if resp.status_code in {401, 403}:
            return {
                "error": f"SharePoint Graph denied access during {action} (check Sites.Selected)",
                "code": "sharepoint_auth_failed",
                "status": resp.status_code,
            }
        if resp.status_code == 404:
            return {
                "error": f"SharePoint drive or item not found during {action}",
                "code": "sharepoint_not_found",
                "status": 404,
            }
        return {
            "error": f"SharePoint Graph returned HTTP {resp.status_code} during {action}",
            "code": "sharepoint_unavailable",
            "status": resp.status_code,
        }

    def poll_delta(self, delta_link: str | None = None) -> dict[str, Any]:
        if not self._drive_id:
            return {"error": "SHAREPOINT_DRIVE_ID is not configured", "code": "sharepoint_not_configured"}

        hdrs = self._auth.auth_headers()
        if "error" in hdrs:
            return {"error": hdrs["error"], "code": "sharepoint_auth_unavailable", "status": 0}

        next_url = delta_link or f"{self._base}/v1.0/drives/{self._drive_id}/root/delta"
        candidates: dict[str, SharePointFileCandidate] = {}
        final_delta_link = next_url

        while next_url:
            try:
                resp = self._http.get(next_url, headers=hdrs)
            except httpx.HTTPError as exc:
                return {
                    "error": f"SharePoint Graph unreachable: {exc}",
                    "code": "sharepoint_unavailable",
                    "status": 0,
                }
            if resp.status_code != 200:
                return self._map_http_error(resp, "delta poll")

            data = resp.json()
            for entry in data.get("value") or []:
                if not isinstance(entry, dict) or "deleted" in entry or "file" not in entry:
                    continue
                name = str(entry.get("name") or "")
                if not name.lower().endswith(".pdf"):
                    continue
                parent_raw = str((entry.get("parentReference") or {}).get("path") or "")
                rel_parent = parent_raw.split("root:", 1)[-1].strip("/") if "root:" in parent_raw else ""
                if self._folder_path and not rel_parent.startswith(self._folder_path):
                    continue
                if self._write_mode == "subfolder" and rel_parent.endswith(("Approved", "NotApproved")):
                    continue
                item_id = str(entry["id"])
                candidates[item_id] = SharePointFileCandidate(
                    item_id=item_id,
                    name=name,
                    etag=str(entry.get("eTag") or ""),
                    parent_path=rel_parent,
                    size=int(entry.get("size") or 0),
                )

            if "@odata.nextLink" in data:
                next_url = str(data["@odata.nextLink"])
            else:
                final_delta_link = str(data.get("@odata.deltaLink") or final_delta_link)
                next_url = ""

        return {"items": list(candidates.values()), "delta_link": final_delta_link}

    def download_pdf(self, item_id: str) -> bytes | dict[str, Any]:
        hdrs = self._auth.auth_headers()
        if "error" in hdrs:
            return {"error": hdrs["error"], "code": "sharepoint_auth_unavailable", "status": 0}
        url = f"{self._base}/v1.0/drives/{self._drive_id}/items/{item_id}/content"
        try:
            resp = self._http.get(url, headers=hdrs)
        except httpx.HTTPError as exc:
            return {
                "error": f"SharePoint PDF download failed: {exc}",
                "code": "sharepoint_unavailable",
                "status": 0,
            }
        if resp.status_code != 200:
            return self._map_http_error(resp, "download_pdf")
        return resp.content

    def write_reviewed_pdf(
        self,
        item_id: str,
        filename: str,
        stamped_pdf: bytes,
        signal: AllClearSignal | NotApprovedSignal,
    ) -> dict[str, Any]:
        hdrs = self._auth.auth_headers()
        if "error" in hdrs:
            return {"error": hdrs["error"], "code": "sharepoint_auth_unavailable", "status": 0}

        if self._write_mode == "subfolder":
            sub = "Approved" if isinstance(signal, AllClearSignal) else "NotApproved"
            prefix = f"{self._folder_path}/{sub}" if self._folder_path else sub
            quoted = urllib.parse.quote(f"{prefix}/{filename}")
            put_url = f"{self._base}/v1.0/drives/{self._drive_id}/root:/{quoted}:/content"
        else:
            put_url = f"{self._base}/v1.0/drives/{self._drive_id}/items/{item_id}/content"

        try:
            put_resp = self._http.put(
                put_url,
                headers={**hdrs, "Content-Type": "application/pdf"},
                content=stamped_pdf,
            )
        except httpx.HTTPError as exc:
            return {
                "error": f"SharePoint PDF writeback failed: {exc}",
                "code": "sharepoint_unavailable",
                "status": 0,
            }
        if put_resp.status_code not in {200, 201}:
            return self._map_http_error(put_resp, "write_reviewed_pdf")

        put_json = put_resp.json()
        written_id = str(put_json.get("id") or item_id)
        new_etag = str(put_json.get("eTag") or "")

        fields_updated = False
        fields_url = f"{self._base}/v1.0/drives/{self._drive_id}/items/{item_id}/listItem/fields"
        try:
            patch_resp = self._http.patch(
                fields_url,
                headers={**hdrs, "Content-Type": "application/json"},
                json=_summary_fields(signal),
            )
            fields_updated = patch_resp.status_code == 200
        except httpx.HTTPError:
            fields_updated = False

        return {
            "item_id": written_id,
            "source_item_id": item_id,
            "etag": new_etag,
            "fields_updated": fields_updated,
        }


class LocalSharePointMirror:
    """Local folder implementation of SharePointConnector for offline development and demos."""

    def __init__(self, root_dir: Path, write_mode: WriteMode = "in_place_append") -> None:
        self._root = root_dir
        self._root.mkdir(parents=True, exist_ok=True)
        self._write_mode = write_mode

    @property
    def root_dir(self) -> Path:
        return self._root

    def _compute_etag(self, path: Path) -> str:
        digest = hashlib.sha1(path.read_bytes()).hexdigest()[:12]
        return f'"{path.name}-{digest}"'

    def poll_delta(self, delta_link: str | None = None) -> dict[str, Any]:
        items: list[SharePointFileCandidate] = []
        for path in sorted(self._root.glob("*.pdf")):
            if not path.is_file():
                continue
            items.append(
                SharePointFileCandidate(
                    item_id=path.name,
                    name=path.name,
                    etag=self._compute_etag(path),
                    parent_path="",
                    size=path.stat().st_size,
                )
            )
        return {"items": items, "delta_link": f"local://{self._root.as_posix()}"}

    def download_pdf(self, item_id: str) -> bytes | dict[str, Any]:
        target = self._root / item_id
        if not target.is_file():
            return {
                "error": f"Local SharePoint mirror file '{item_id}' not found",
                "code": "sharepoint_not_found",
                "status": 404,
            }
        return target.read_bytes()

    def write_reviewed_pdf(
        self,
        item_id: str,
        filename: str,
        stamped_pdf: bytes,
        signal: AllClearSignal | NotApprovedSignal,
    ) -> dict[str, Any]:
        if self._write_mode == "subfolder":
            sub = "Approved" if isinstance(signal, AllClearSignal) else "NotApproved"
            dest_dir = self._root / sub
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / filename
        else:
            dest = self._root / item_id

        dest.write_bytes(stamped_pdf)
        meta_sidecar = dest.with_suffix(".pdf.fields.json")
        meta_sidecar.write_text(json.dumps(_summary_fields(signal), indent=2), encoding="utf-8")
        new_etag = self._compute_etag(dest)
        item_key = (
            dest.name if self._write_mode == "in_place_append" else f"{dest.parent.name}/{dest.name}"
        )
        return {
            "item_id": item_key,
            "source_item_id": item_id,
            "etag": new_etag,
            "fields_updated": True,
        }
