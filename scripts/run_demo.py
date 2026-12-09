import json
import os
import shutil
import socket
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from pypdf import PdfReader

from intake_gate.api import create_app
from intake_gate.auth import EntraOrKeyAuthProvider, StaticTokenProvider
from intake_gate.contracts import SopProfile
from intake_gate.databricks_ref import DatabricksReferenceClient
from intake_gate.decision_gate import DecisionGateClient
from intake_gate.queue_runner import IntakePipelineService
from intake_gate.remediation import RemediationClient
from intake_gate.sharepoint import LocalSharePointMirror
from scripts.generate_sample_pdfs import generate_sample_set
from tests.standins import StandInServer

REPO_ROOT = Path(__file__).resolve().parents[1]
SOP_PATH = REPO_ROOT / "data" / "sop_qual_204.json"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def run_end_to_end_demo(output_root: Path) -> dict[str, object]:
    """Run a live Uvicorn TCP server, poll SharePoint mirror PDFs, and write stamped PDFs."""
    if output_root.exists():
        shutil.rmtree(output_root)
    sp_dir = output_root / "sharepoint_library"
    generate_sample_set(sp_dir)

    sop = SopProfile.model_validate(json.loads(SOP_PATH.read_text(encoding="utf-8")))
    live_foundry = os.getenv("FOUNDRY_ENDPOINT", "").strip()

    standin = StandInServer(expected_token="demo-token") if not live_foundry else None
    if standin is not None:
        standin.start()

    try:
        endpoint = live_foundry if live_foundry else standin.base_url  # type: ignore[union-attr]
        auth = (
            EntraOrKeyAuthProvider(
                scope="https://cognitiveservices.azure.com/.default",
                api_key=os.getenv("FOUNDRY_API_KEY", ""),
            )
            if live_foundry
            else StaticTokenProvider("demo-token")
        )
        openai_endpoint = os.getenv("OPENAI_ENDPOINT", "").strip() or (
            standin.base_url if standin is not None else ""
        )

        service = IntakePipelineService(
            db_path=output_root / "intake_queue.db",
            sop=sop,
            decision_client=DecisionGateClient(
                endpoint=endpoint,
                deployment=os.getenv("DECISION_DEPLOYMENT", "microsoft-decision-1-1"),
                auth=auth,
            ),
            remediation_client=RemediationClient(
                endpoint=openai_endpoint,
                deployment=os.getenv("OPENAI_REMEDIATION_DEPLOYMENT", "gpt-5.4-mini"),
                auth=auth,
            ),
            sharepoint=LocalSharePointMirror(root_dir=sp_dir, write_mode="in_place_append"),
            databricks_client=DatabricksReferenceClient(
                host=standin.base_url if standin is not None else os.getenv("DATABRICKS_HOST", ""),
                warehouse_id="wh_demo" if standin is not None else os.getenv("DATABRICKS_WAREHOUSE_ID", ""),
                auth=auth,
                fallback_studies=sop.reference_studies,
            ),
            max_concurrent_jobs=4,
        )

        port = _free_port()
        config = uvicorn.Config(
            create_app(service),
            host="127.0.0.1",
            port=port,
            log_level="error",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        base_url = f"http://127.0.0.1:{port}"
        with httpx.Client(timeout=20.0) as client:
            for _ in range(50):
                try:
                    if client.get(f"{base_url}/healthz").status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.05)

            poll_1 = client.post(f"{base_url}/v1/poll/run?wait=true").json()
            poll_2 = client.post(f"{base_url}/v1/poll/run?wait=true").json()
            all_clear = client.get(f"{base_url}/v1/signals/all-clear").json()["items"]
            not_approved = client.get(f"{base_url}/v1/signals/not-approved").json()["items"]

        server.should_exit = True
        thread.join(timeout=5)
        service.close()

        stamped_files = []
        for pdf_file in sorted(sp_dir.glob("*.pdf")):
            reader = PdfReader(str(pdf_file))
            stamped_files.append(
                {
                    "filename": pdf_file.name,
                    "pages": len(reader.pages),
                    "verdict_tag": (reader.metadata or {}).get("/IntakeVerdict"),
                    "verdict_banner": reader.pages[-1].extract_text().splitlines()[0],
                }
            )

        return {
            "first_poll_enqueued": poll_1["enqueued_count"],
            "second_poll_enqueued": poll_2["enqueued_count"],
            "approved_count": len(all_clear),
            "not_approved_count": len(not_approved),
            "stamped_files": stamped_files,
            "sharepoint_mirror_dir": str(sp_dir),
        }
    finally:
        if standin is not None:
            standin.close()


def main() -> None:
    target = REPO_ROOT / "runtime_data"
    summary = run_end_to_end_demo(target)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
