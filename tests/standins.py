import hashlib
import json
import re
import threading
import urllib.parse
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]
    body_bytes: bytes
    json_body: Any = None


@dataclass
class SharePointItemState:
    item_id: str
    name: str
    parent_path: str
    content: bytes
    etag: str
    version: int
    fields: dict[str, Any] = field(default_factory=dict)


class StandInState:
    """Shared state and request log for stood-up Foundry, OpenAI, Databricks, and Graph servers."""

    def __init__(self, expected_token: str = "test-token") -> None:
        self.expected_token = expected_token
        self.lock = threading.Lock()
        self.requests: list[RecordedRequest] = []
        self.fault_queue: dict[str, list[tuple[int, dict[str, str], Any]]] = {}

        self.unity_catalog_studies: dict[str, dict[str, str]] = {
            "BIO-7842-BIO-01": {
                "study_id": "BIO-7842-BIO-01",
                "compound": "BIO-7842",
                "modality": "Monoclonal Antibody",
                "concentration": "100 mg/mL",
                "target_storage_c": "2.0 C to 8.0 C",
                "status": "ACTIVE",
            },
            "BIO-1009-OLD-01": {
                "study_id": "BIO-1009-OLD-01",
                "compound": "BIO-1009",
                "modality": "Peptide",
                "concentration": "10 mg/mL",
                "target_storage_c": "-20.0 C",
                "status": "CLOSED_TERMINATED",
            },
        }

        self.drive_items: dict[str, SharePointItemState] = {}
        self.delta_log: list[tuple[int, str]] = []
        self.delta_seq = 0

    def enqueue_fault(
        self,
        route_prefix: str,
        status: int,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        with self.lock:
            self.fault_queue.setdefault(route_prefix, []).append(
                (status, headers or {}, body if body is not None else {"error": f"fault {status}"})
            )

    def pop_fault(self, path: str) -> tuple[int, dict[str, str], Any] | None:
        with self.lock:
            for prefix, queue in self.fault_queue.items():
                if path.startswith(prefix) and queue:
                    return queue.pop(0)
        return None

    def put_drive_file(
        self,
        name: str,
        content: bytes,
        parent_path: str = "",
        item_id: str | None = None,
    ) -> SharePointItemState:
        with self.lock:
            if item_id is None:
                for existing in self.drive_items.values():
                    if existing.name == name and existing.parent_path == parent_path:
                        item_id = existing.item_id
                        break
            if item_id is None:
                item_id = f"sp_item_{len(self.drive_items) + 1:04d}"
            prev = self.drive_items.get(item_id)
            version = (prev.version + 1) if prev else 1
            digest = hashlib.sha1(content).hexdigest()[:10]
            etag = f'"{item_id}-v{version}-{digest}"'
            state = SharePointItemState(
                item_id=item_id,
                name=name,
                parent_path=parent_path.strip("/"),
                content=content,
                etag=etag,
                version=version,
                fields=dict(prev.fields) if prev else {},
            )
            self.drive_items[item_id] = state
            self.delta_seq += 1
            self.delta_log.append((self.delta_seq, item_id))
            return state

    def count_requests(self, prefix: str) -> int:
        with self.lock:
            return sum(1 for r in self.requests if r.path.startswith(prefix))


def _evaluate_doc_heuristics(state_obj: dict[str, Any], questions: dict[str, Any]) -> dict[str, Any]:
    """Produce realistic calibrated Decision-1.1 answers based on actual PDF text and SOP state."""
    intake = state_obj.get("intake_document", {})
    raw_text = str(intake.get("raw_text", ""))
    precheck = intake.get("deterministic_precheck", {})
    det_issues = precheck.get("issues", [])
    ref = state_obj.get("reference_lookup", {}) or {}
    study_record = ref.get("study_record") or {}
    study_closed = study_record.get("status") == "CLOSED_TERMINATED"

    has_malformed = any(i.get("category") == "malformed_data" for i in det_issues) or study_closed
    has_missing = any(i.get("category") == "missing_data" for i in det_issues)
    vague_markers = ["looked slightly strange", "standard quality checks", "just in case", "a while"]
    is_vague = any(marker in raw_text.lower() for marker in vague_markers)
    has_celsius = bool(re.search(r"-?\d+(?:\.\d+)?\s*C\b", raw_text))
    has_named_assay = any(
        token in raw_text.upper() for token in ["SEC-HPLC", "USP <788>", "CE-SDS", "ENDOTOXIN"]
    )

    answers: dict[str, Any] = {}
    for q_name, q_spec in questions.items():
        q_type = q_spec["type"]
        if q_type == "noul":
            if q_name == "follows_format":
                p = 0.08 if (has_malformed or has_missing) else 0.97
            elif "r1_identifiers" in q_name:
                p = 0.05 if (has_malformed or study_closed or "Lot Number:" not in raw_text) else 0.96
            elif "r2_cold_chain" in q_name:
                p = 0.04 if (not has_celsius or "TBD" in raw_text) else 0.95
            elif "r3_observation" in q_name:
                p = 0.09 if (is_vague or len(raw_text) < 400) else 0.94
            elif "r4_analytical" in q_name:
                p = 0.06 if (not has_named_assay or is_vague or "TBD" in raw_text) else 0.96
            else:
                p = 0.12 if (has_malformed or has_missing or is_vague) else 0.95
            answers[q_name] = {"type": "noul", "noul": p}
        elif q_type == "score":
            levels = q_spec["criteria"]
            n_levels = len(levels)
            if has_missing or has_malformed:
                probs = [0.72, 0.22, 0.05, 0.01][:n_levels]
            elif is_vague:
                probs = [0.55, 0.37, 0.07, 0.01][:n_levels]
            else:
                probs = [0.01, 0.03, 0.18, 0.78][:n_levels]
            total = sum(probs)
            norm = [round(x / total, 6) for x in probs]
            norm[-1] = round(1.0 - sum(norm[:-1]), 6)
            score_val = round(sum(i * p for i, p in enumerate(norm)), 6)
            answers[q_name] = {"type": "score", "score": score_val, "probabilities": norm}
        elif q_type == "choice":
            opts = list(q_spec["criteria"].keys())
            if has_missing:
                winner = "missing_data"
            elif has_malformed:
                winner = "malformed_data"
            elif is_vague:
                winner = "poor_quality"
            else:
                winner = "approved"
            dist: dict[str, float] = {}
            rem = round(0.08 / max(1, len(opts) - 1), 6)
            for opt in opts:
                dist[opt] = rem
            dist[winner] = round(1.0 - rem * (len(opts) - 1), 6)
            answers[q_name] = {"type": "choice", "choice": winner, "probabilities": dist}
    return answers


class _StandInHandler(BaseHTTPRequestHandler):
    server_state: StandInState

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _send_bytes(
        self, status: int, data: bytes, content_type: str = "application/pdf"
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _check_auth(self) -> bool:
        auth = self.headers.get("Authorization", "")
        api_key = self.headers.get("api-key", "")
        expected = self.server_state.expected_token
        if auth == f"Bearer {expected}" or api_key == expected:
            return True
        self._send_json(401, {"error": {"message": "Unauthorized credential"}})
        return False

    def _record(self) -> tuple[bytes, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        body_bytes = self.rfile.read(length) if length > 0 else b""
        json_body = None
        if body_bytes and "application/json" in self.headers.get("Content-Type", ""):
            try:
                json_body = json.loads(body_bytes.decode("utf-8"))
            except ValueError:
                json_body = None
        hdrs = {k.lower(): v for k, v in self.headers.items()}
        with self.server_state.lock:
            self.server_state.requests.append(
                RecordedRequest(
                    method=self.command,
                    path=self.path,
                    headers=hdrs,
                    body_bytes=body_bytes,
                    json_body=json_body,
                )
            )
        return body_bytes, json_body

    def do_GET(self) -> None:
        self._record()
        fault = self.server_state.pop_fault(self.path)
        if fault is not None:
            status, hdrs, payload = fault
            self._send_json(status, payload, hdrs)
            return
        if not self._check_auth():
            return

        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)

        delta_match = re.match(r"^/v1\.0/drives/([^/]+)/root/delta$", parsed.path)
        if delta_match:
            drive_id = delta_match.group(1)
            since = int(qs.get("token", ["0"])[0])
            with self.server_state.lock:
                changed_ids: list[str] = []
                for seq, item_id in self.server_state.delta_log:
                    if seq > since and item_id not in changed_ids:
                        changed_ids.append(item_id)
                items_json = []
                for item_id in changed_ids:
                    st = self.server_state.drive_items[item_id]
                    items_json.append(
                        {
                            "id": st.item_id,
                            "name": st.name,
                            "eTag": st.etag,
                            "size": len(st.content),
                            "file": {"mimeType": "application/pdf"},
                            "parentReference": {
                                "driveId": drive_id,
                                "path": f"/drives/{drive_id}/root:/{st.parent_path}".rstrip("/"),
                            },
                        }
                    )
                next_seq = self.server_state.delta_seq
            base = f"http://{self.headers['Host']}"
            delta_link = f"{base}/v1.0/drives/{drive_id}/root/delta?token={next_seq}"
            self._send_json(200, {"value": items_json, "@odata.deltaLink": delta_link})
            return

        content_match = re.match(r"^/v1\.0/drives/[^/]+/items/([^/]+)/content$", parsed.path)
        if content_match:
            item_id = content_match.group(1)
            st = self.server_state.drive_items.get(item_id)
            if st is None:
                self._send_json(404, {"error": {"code": "itemNotFound"}})
                return
            self._send_bytes(200, st.content)
            return

        self._send_json(404, {"error": "route not found"})

    def do_PUT(self) -> None:
        body_bytes, _ = self._record()
        fault = self.server_state.pop_fault(self.path)
        if fault is not None:
            status, hdrs, payload = fault
            self._send_json(status, payload, hdrs)
            return
        if not self._check_auth():
            return

        parsed = urllib.parse.urlparse(self.path)
        item_put = re.match(r"^/v1\.0/drives/[^/]+/items/([^/]+)/content$", parsed.path)
        if item_put:
            item_id = item_put.group(1)
            existing = self.server_state.drive_items.get(item_id)
            if existing is None:
                self._send_json(404, {"error": {"code": "itemNotFound"}})
                return
            updated = self.server_state.put_drive_file(
                name=existing.name,
                content=body_bytes,
                parent_path=existing.parent_path,
                item_id=item_id,
            )
            self._send_json(
                200,
                {"id": updated.item_id, "name": updated.name, "eTag": updated.etag},
            )
            return

        path_put = re.match(r"^/v1\.0/drives/[^/]+/root:/(.+):/content$", parsed.path)
        if path_put:
            rel_path = urllib.parse.unquote(path_put.group(1)).strip("/")
            parts = rel_path.rsplit("/", 1)
            parent_path, fname = (parts[0], parts[1]) if len(parts) == 2 else ("", parts[0])
            created = self.server_state.put_drive_file(
                name=fname, content=body_bytes, parent_path=parent_path
            )
            self._send_json(
                201,
                {"id": created.item_id, "name": created.name, "eTag": created.etag},
            )
            return

        self._send_json(404, {"error": "put route not found"})

    def do_PATCH(self) -> None:
        _, json_body = self._record()
        fault = self.server_state.pop_fault(self.path)
        if fault is not None:
            status, hdrs, payload = fault
            self._send_json(status, payload, hdrs)
            return
        if not self._check_auth():
            return

        parsed = urllib.parse.urlparse(self.path)
        fields_patch = re.match(r"^/v1\.0/drives/[^/]+/items/([^/]+)/listItem/fields$", parsed.path)
        if fields_patch:
            item_id = fields_patch.group(1)
            with self.server_state.lock:
                existing = self.server_state.drive_items.get(item_id)
                if existing is None:
                    self._send_json(404, {"error": {"code": "itemNotFound"}})
                    return
                if isinstance(json_body, dict):
                    existing.fields.update(json_body)
                fields_copy = dict(existing.fields)
            self._send_json(200, fields_copy)
            return

        self._send_json(404, {"error": "patch route not found"})

    def do_POST(self) -> None:
        _, json_body = self._record()
        fault = self.server_state.pop_fault(self.path)
        if fault is not None:
            status, hdrs, payload = fault
            self._send_json(status, payload, hdrs)
            return
        if not self._check_auth():
            return

        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/providers/microsoft/v1/systemone":
            if not isinstance(json_body, dict):
                self._send_json(400, {"error": "JSON body required"})
                return
            model = json_body.get("model")
            questions = json_body.get("questions")
            if not model or "state" not in json_body or not isinstance(questions, dict) or not questions:
                self._send_json(400, {"error": "Missing model, state, or questions"})
                return
            for q in questions.values():
                if not isinstance(q, dict) or q.get("type") not in {"noul", "score", "choice"}:
                    self._send_json(400, {"error": "Unsupported question primitive"})
                    return
            state_val = json_body["state"] if isinstance(json_body["state"], dict) else {}
            answers = _evaluate_doc_heuristics(state_val, questions)
            token_est = max(64, len(json.dumps(json_body)) // 4)
            self._send_json(
                200,
                {
                    "model": "microsoft-decision-1.1",
                    "answers": answers,
                    "usage": {
                        "prompt_tokens": token_est,
                        "completion_tokens": 0,
                        "total_tokens": token_est,
                    },
                },
            )
            return

        if parsed.path == "/api/2.0/sql/statements":
            if not isinstance(json_body, dict) or not json_body.get("warehouse_id"):
                self._send_json(400, {"error_code": "INVALID_PARAMETER_VALUE"})
                return
            params = {p["name"]: p["value"] for p in json_body.get("parameters", [])}
            study_id = params.get("study_id", "")
            row = self.server_state.unity_catalog_studies.get(study_id)
            cols = [
                {"name": "study_id"},
                {"name": "compound"},
                {"name": "modality"},
                {"name": "concentration"},
                {"name": "target_storage_c"},
                {"name": "status"},
            ]
            data_array = (
                [[row[c["name"]] for c in cols]] if row is not None else []
            )
            self._send_json(
                200,
                {
                    "statement_id": "stmt_01",
                    "status": {"state": "SUCCEEDED"},
                    "manifest": {"schema": {"columns": cols}},
                    "result": {"data_array": data_array},
                },
            )
            return

        if parsed.path == "/openai/v1/responses":
            if not isinstance(json_body, dict):
                self._send_json(400, {"error": "Invalid JSON"})
                return
            fmt = (json_body.get("text") or {}).get("format") or {}
            if fmt.get("type") != "json_schema" or fmt.get("strict") is not True:
                self._send_json(400, {"error": "Expected strict json_schema format"})
                return
            input_text = json.dumps(json_body.get("input", ""))
            structured = {
                "summary": "Intake PDF failed SOP-QUAL-204 conformance and usefulness gates.",
                "errors": [
                    {
                        "field_or_section": "DEVIATION / OBSERVATION SUMMARY",
                        "rule_id": "sop_204_r3_observation_specificity",
                        "category": "poor_quality" if "poor_quality" in input_text else "missing_data",
                        "rule_probability": 0.06,
                        "message": (
                            "Submission lacks required quantitative observations, timestamps, "
                            "or mandatory SOP identifiers."
                        ),
                    }
                ],
                "correction_and_expansion_requests": [
                    {
                        "field_or_section": "DEVIATION / OBSERVATION SUMMARY",
                        "action": "expand_detail",
                        "instruction": (
                            "Provide exact UTC timestamps, logger peak temperature in C, affected "
                            "vial count, and named validated assays (for example, SEC-HPLC)."
                        ),
                        "gold_standard_hint": (
                            "On 2026-12-07 between 08:15 UTC and 09:02 UTC, Lot LOT-2026-9941A "
                            "reached 11.4 C peak across 6 vials; quarantined at 4.6 C."
                        ),
                    }
                ],
            }
            self._send_json(
                200,
                {
                    "id": "resp_remediation_01",
                    "output_text": json.dumps(structured),
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": json.dumps(structured)}],
                        }
                    ],
                },
            )
            return

        self._send_json(404, {"error": "post route not found"})


class StandInServer:
    """Context manager running the multi-service HTTP stand-in on an ephemeral localhost port."""

    def __init__(self, expected_token: str = "test-token") -> None:
        self.state = StandInState(expected_token=expected_token)

        class BoundHandler(_StandInHandler):
            server_state = self.state

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), BoundHandler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address
        return f"http://{host}:{port}"

    def start(self) -> "StandInServer":
        self._thread.start()
        return self

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "StandInServer":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
