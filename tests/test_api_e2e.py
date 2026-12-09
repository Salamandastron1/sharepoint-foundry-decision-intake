import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from intake_gate.api import create_app
from intake_gate.auth import StaticTokenProvider
from intake_gate.contracts import SopProfile
from intake_gate.databricks_ref import DatabricksReferenceClient
from intake_gate.decision_gate import DecisionGateClient
from intake_gate.queue_runner import IntakePipelineService
from intake_gate.remediation import RemediationClient
from intake_gate.sharepoint import GraphSharePointConnector
from scripts.generate_sample_pdfs import generate_sample_set
from scripts.run_demo import run_end_to_end_demo
from tests.standins import StandInServer

SOP_PATH = Path(__file__).resolve().parents[1] / "data" / "sop_qual_204.json"


@pytest.fixture()
def sop_profile() -> SopProfile:
    return SopProfile.model_validate(json.loads(SOP_PATH.read_text(encoding="utf-8")))


def _build_test_service(
    tmp_path: Path,
    srv: StandInServer,
    sop_profile: SopProfile,
    webhook_secret: str = "hook-secret-1",
) -> IntakePipelineService:
    auth = StaticTokenProvider("tok")
    sp = GraphSharePointConnector(
        drive_id="drv_bio",
        auth=auth,
        graph_base_url=srv.base_url,
        write_mode="in_place_append",
    )
    gate = DecisionGateClient(
        endpoint=srv.base_url,
        deployment="microsoft-decision-1-1",
        auth=auth,
        approve_threshold=0.90,
        usefulness_min_score=2.0,
        max_retries_429=2,
    )
    rem = RemediationClient(
        endpoint=srv.base_url,
        deployment="gpt-5.4-mini",
        auth=auth,
    )
    dbx = DatabricksReferenceClient(
        host=srv.base_url,
        warehouse_id="wh_01",
        auth=auth,
        fallback_studies=sop_profile.reference_studies,
    )
    return IntakePipelineService(
        db_path=tmp_path / "queue.db",
        sop=sop_profile,
        decision_client=gate,
        remediation_client=rem,
        sharepoint=sp,
        databricks_client=dbx,
        max_concurrent_jobs=4,
        webhook_client_state=webhook_secret,
    )


def test_webhook_validation_token_handshake_and_client_state_guard(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    with StandInServer(expected_token="tok") as srv:
        svc = _build_test_service(tmp_path, srv, sop_profile, webhook_secret="my-secret")
        app = create_app(svc)
        with TestClient(app) as client:
            health = client.get("/healthz")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            handshake = client.post("/v1/webhooks/sharepoint?validationToken=graph-check-99")
            assert handshake.status_code == 200
            assert handshake.text == "graph-check-99"

            bad_hook = client.post(
                "/v1/webhooks/sharepoint",
                json={"value": [{"clientState": "wrong-secret", "resource": "drives/drv_bio/root"}]},
            )
            assert bad_hook.status_code == 403


def test_sharepoint_poll_stamps_all_four_pdfs_and_prevents_repoll_loops(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    samples = generate_sample_set(tmp_path / "pdfs")
    with StandInServer(expected_token="tok") as srv:
        for path in samples.values():
            srv.state.put_drive_file(path.name, path.read_bytes())

        svc = _build_test_service(tmp_path, srv, sop_profile)
        app = create_app(svc)
        with TestClient(app) as client:
            poll_resp = client.post("/v1/poll/run?wait=true")
            assert poll_resp.status_code == 200
            poll_data = poll_resp.json()
            assert poll_data["enqueued_count"] == 4
            assert len(poll_data["job_ids"]) == 4

            all_clear = client.get("/v1/signals/all-clear").json()["items"]
            not_approved = client.get("/v1/signals/not-approved").json()["items"]
            assert len(all_clear) == 1
            assert len(not_approved) == 3
            assert all_clear[0]["filename"] == "01_conformant_biologics_intake.pdf"

            assert srv.state.count_requests("/openai/v1/responses") == 3

            for sp_item in srv.state.drive_items.values():
                reader = PdfReader(__import__("io").BytesIO(sp_item.content))
                assert len(reader.pages) >= 2
                last_page_text = reader.pages[-1].extract_text()
                if sp_item.name == "01_conformant_biologics_intake.pdf":
                    assert "CONFORMANCE VERDICT: APPROVED" in last_page_text
                    assert sp_item.fields["ApprovalStatus"] == "Approved"
                else:
                    assert "CONFORMANCE VERDICT: NOT APPROVED" in last_page_text
                    assert sp_item.fields["ApprovalStatus"] == "Not Approved"

            second_poll = client.post("/v1/poll/run?wait=true")
            assert second_poll.status_code == 200
            assert second_poll.json()["enqueued_count"] == 0


def test_direct_push_batch_parallel_jobs_429_recovery_and_stamped_pdf_download(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    samples = generate_sample_set(tmp_path / "pdfs")
    with StandInServer(expected_token="tok") as srv:
        srv.state.enqueue_fault(
            "/providers/microsoft/v1/systemone",
            status=429,
            headers={"Retry-After": "1"},
        )
        svc = _build_test_service(tmp_path, srv, sop_profile)
        app = create_app(svc)
        with TestClient(app) as client:
            bad_upload = client.post(
                "/v1/intakes?wait=true",
                files={"file": ("corrupt.pdf", b"not-a-pdf", "application/pdf")},
            )
            assert bad_upload.status_code == 400
            assert bad_upload.json()["code"] == "pdf_malformed"

            missing_job = client.get("/v1/jobs/job_nonexistent")
            assert missing_job.status_code == 404

            files_payload = [
                ("files", (p.name, p.read_bytes(), "application/pdf"))
                for p in samples.values()
            ]
            batch_resp = client.post("/v1/intakes/batch", files=files_payload)
            assert batch_resp.status_code == 202
            batch_id = batch_resp.json()["batch_id"]

            deadline = time.monotonic() + 15.0
            batch_status = {}
            while time.monotonic() < deadline:
                batch_status = client.get(f"/v1/batches/{batch_id}").json()
                if batch_status["completed_jobs"] == 4:
                    break
                time.sleep(0.1)

            assert batch_status["completed_jobs"] == 4
            assert batch_status["approved_jobs"] == 1
            assert batch_status["not_approved_jobs"] == 3

            first_job_id = batch_status["jobs"][0]["job_id"]
            dl = client.get(f"/v1/jobs/{first_job_id}/pdf")
            assert dl.status_code == 200
            assert dl.headers["content-type"] == "application/pdf"
            dl_reader = PdfReader(__import__("io").BytesIO(dl.content))
            assert "CONFORMANCE VERDICT:" in dl_reader.pages[-1].extract_text()


def test_live_uvicorn_demo_runner_exercises_tcp_http_and_stamps_pdfs(tmp_path: Path) -> None:
    summary = run_end_to_end_demo(tmp_path / "demo_out")
    assert summary["first_poll_enqueued"] == 4
    assert summary["second_poll_enqueued"] == 0
    assert summary["approved_count"] == 1
    assert summary["not_approved_count"] == 3
