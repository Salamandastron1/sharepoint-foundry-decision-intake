import json
from pathlib import Path

import pytest

from intake_gate.auth import StaticTokenProvider
from intake_gate.contracts import PdfImageAsset, SopProfile
from intake_gate.databricks_ref import DatabricksReferenceClient
from intake_gate.decision_gate import (
    DecisionGateClient,
    build_systemone_request,
)
from intake_gate.pdf_io import extract_pdf_payload, run_deterministic_precheck
from scripts.generate_sample_pdfs import generate_sample_set
from tests.standins import StandInServer

SOP_PATH = Path(__file__).resolve().parents[1] / "data" / "sop_qual_204.json"


@pytest.fixture()
def sop_profile() -> SopProfile:
    return SopProfile.model_validate(json.loads(SOP_PATH.read_text(encoding="utf-8")))


def test_build_systemone_request_structures_state_questions_and_scan_assets(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    samples = generate_sample_set(tmp_path)
    payload = extract_pdf_payload(samples["conformant"].read_bytes(), "01_conformant.pdf")
    assert not isinstance(payload, dict)
    payload.scan_assets.append(
        PdfImageAsset(name="page_1.png", media_format="png", data_base64="iVBORw0KGgo=")
    )
    precheck = run_deterministic_precheck(payload, sop_profile)

    req = build_systemone_request(
        deployment="microsoft-decision-1-1",
        payload=payload,
        precheck=precheck,
        sop=sop_profile,
        reference_lookup={"study_record": {"study_id": "BIO-7842-BIO-01", "status": "ACTIVE"}},
    )
    assert "error" not in req
    assert req["model"] == "microsoft-decision-1-1"
    assert req["state"]["intake_document"]["scan_image_refs"] == ["image:page_1.png"]
    assert "page_1.png" in req["assets"]
    assert req["questions"]["follows_format"]["type"] == "noul"
    assert req["questions"]["data_usefulness"]["type"] == "score"
    assert req["questions"]["disposition"]["type"] == "choice"
    assert "uncertain" in req["questions"]["disposition"]["criteria"]
    for rule in sop_profile.rules:
        assert req["questions"][rule.rule_id]["type"] == "noul"


def test_build_systemone_request_rejects_oversized_32k_token_context(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    samples = generate_sample_set(tmp_path)
    payload = extract_pdf_payload(samples["conformant"].read_bytes(), "huge.pdf")
    assert not isinstance(payload, dict)
    payload.raw_text = "X" * 130_000
    precheck = run_deterministic_precheck(payload, sop_profile)

    req = build_systemone_request(
        deployment="microsoft-decision-1-1",
        payload=payload,
        precheck=precheck,
        sop=sop_profile,
        reference_lookup={},
    )
    assert req["code"] == "decision_context_exceeded"
    assert "error" in req


@pytest.mark.parametrize(
    ("sample_key", "expected_approved", "expected_disposition", "expected_defect"),
    [
        ("conformant", True, "approved", None),
        ("missing_fields", False, "missing_data", "missing_data"),
        ("malformed_study", False, "malformed_data", "malformed_data"),
        ("poor_quality_vague", False, "poor_quality", "poor_quality"),
    ],
)
def test_decision_gate_evaluates_all_four_intake_outcomes_against_standin(
    tmp_path: Path,
    sop_profile: SopProfile,
    sample_key: str,
    expected_approved: bool,
    expected_disposition: str,
    expected_defect: str | None,
) -> None:
    samples = generate_sample_set(tmp_path)
    payload = extract_pdf_payload(samples[sample_key].read_bytes(), samples[sample_key].name)
    assert not isinstance(payload, dict)
    precheck = run_deterministic_precheck(payload, sop_profile)

    with StandInServer(expected_token="secret-tok") as srv:
        auth = StaticTokenProvider(token="secret-tok")
        dbx = DatabricksReferenceClient(
            host=srv.base_url,
            warehouse_id="wh_01",
            auth=auth,
            fallback_studies=sop_profile.reference_studies,
        )
        ref = dbx.lookup_study(payload.detected_fields.get("study_id"))
        assert "error" not in ref

        gate = DecisionGateClient(
            endpoint=srv.base_url,
            deployment="microsoft-decision-1-1",
            auth=auth,
            approve_threshold=0.90,
            usefulness_min_score=2.0,
        )
        verdict = gate.evaluate(
            payload=payload,
            precheck=precheck,
            sop=sop_profile,
            reference_lookup=ref,
        )
        assert not isinstance(verdict, dict)
        assert verdict.approved is expected_approved
        assert verdict.disposition_choice == expected_disposition
        if expected_defect is not None:
            assert expected_defect in verdict.triggered_defects
        else:
            assert verdict.triggered_defects == []
            assert verdict.usefulness_score >= 2.5


@pytest.mark.parametrize(
    ("http_status", "fault_body", "expected_code"),
    [
        (400, {"error": "bad shape"}, "decision_bad_request"),
        (401, {"error": "unauthorized"}, "decision_auth_failed"),
        (403, {"error": "forbidden"}, "decision_auth_failed"),
        (404, {"error": "not found"}, "decision_not_found"),
        (429, {"error": "rate limit"}, "decision_throttled"),
        (500, {"error": "server crash"}, "decision_unavailable"),
        (200, {"model": "m", "answers": {"wrong": {}}}, "decision_response_invalid"),
    ],
)
def test_decision_gate_returns_structured_errors_on_http_and_schema_failures(
    tmp_path: Path,
    sop_profile: SopProfile,
    http_status: int,
    fault_body: dict,
    expected_code: str,
) -> None:
    samples = generate_sample_set(tmp_path)
    payload = extract_pdf_payload(samples["conformant"].read_bytes(), "01_conformant.pdf")
    assert not isinstance(payload, dict)
    precheck = run_deterministic_precheck(payload, sop_profile)

    with StandInServer(expected_token="secret-tok") as srv:
        srv.state.enqueue_fault(
            "/providers/microsoft/v1/systemone",
            status=http_status,
            body=fault_body,
            headers={"Retry-After": "2"} if http_status == 429 else {},
        )
        gate = DecisionGateClient(
            endpoint=srv.base_url,
            deployment="microsoft-decision-1-1",
            auth=StaticTokenProvider(token="secret-tok"),
            max_retries_429=0,
        )
        result = gate.evaluate(payload=payload, precheck=precheck, sop=sop_profile, reference_lookup={})
        assert isinstance(result, dict)
        assert "error" in result
        assert result["code"] == expected_code


@pytest.mark.parametrize("http_status", [400, 401, 403, 404, 429, 500])
def test_databricks_client_returns_structured_errors_on_http_failures(http_status: int) -> None:
    with StandInServer(expected_token="secret-tok") as srv:
        srv.state.enqueue_fault("/api/2.0/sql/statements", status=http_status)
        dbx = DatabricksReferenceClient(
            host=srv.base_url,
            warehouse_id="wh_01",
            auth=StaticTokenProvider(token="secret-tok"),
        )
        result = dbx.lookup_study("BIO-7842-BIO-01")
        assert "error" in result
        assert result["status"] == http_status
