import json
from pathlib import Path

import pytest
from pypdf import PdfReader

from intake_gate.contracts import (
    AllClearSignal,
    CorrectionRequestItem,
    NotApprovedSignal,
    RemediationErrorItem,
    RemediationReport,
    SopProfile,
)
from intake_gate.pdf_io import (
    append_verdict_page,
    build_text_pdf,
    extract_pdf_payload,
    run_deterministic_precheck,
)
from scripts.generate_sample_pdfs import generate_sample_set

SOP_PATH = Path(__file__).resolve().parents[1] / "data" / "sop_qual_204.json"


@pytest.fixture()
def sop_profile() -> SopProfile:
    return SopProfile.model_validate(json.loads(SOP_PATH.read_text(encoding="utf-8")))


@pytest.mark.parametrize(
    ("raw_bytes", "expected_code"),
    [
        (b"", "pdf_empty"),
        (b"not-a-valid-pdf-stream", "pdf_malformed"),
        (b"%PDF-1.7 truncated garbage", "pdf_malformed"),
    ],
)
def test_extract_pdf_payload_returns_structured_error_on_bad_bytes(
    raw_bytes: bytes, expected_code: str
) -> None:
    result = extract_pdf_payload(raw_bytes, filename="broken.pdf")
    assert isinstance(result, dict)
    assert "error" in result
    assert result["code"] == expected_code


@pytest.mark.parametrize(
    ("sample_key", "expected_passed", "expected_issue_codes"),
    [
        ("conformant", True, set()),
        ("missing_fields", False, {"MISSING_SECTION", "MISSING_FIELD", "PLACEHOLDER_TOKEN"}),
        ("malformed_study", False, {"MALFORMED_FIELD"}),
        ("poor_quality_vague", True, set()),
    ],
)
def test_sample_pdfs_roundtrip_and_deterministic_precheck(
    tmp_path: Path,
    sop_profile: SopProfile,
    sample_key: str,
    expected_passed: bool,
    expected_issue_codes: set[str],
) -> None:
    generated = generate_sample_set(tmp_path)
    pdf_bytes = generated[sample_key].read_bytes()
    payload = extract_pdf_payload(pdf_bytes, filename=generated[sample_key].name)
    assert not isinstance(payload, dict)
    assert payload.page_count >= 1
    assert payload.char_count > 50
    assert payload.existing_verdict_tag is None

    precheck = run_deterministic_precheck(payload, sop_profile)
    assert precheck.passed is expected_passed
    observed_codes = {issue.code for issue in precheck.issues}
    assert expected_issue_codes.issubset(observed_codes)


def test_append_verdict_page_stamps_approved_and_sets_loop_guard_metadata() -> None:
    original = build_text_pdf("Original Intake", ["Study ID: BIO-7842-BIO-01", "Body line 1"])
    signal = AllClearSignal(
        job_id="job_ok_01",
        sop_id="SOP-QUAL-204",
        filename="intake.pdf",
        follows_format_prob=0.97,
        min_rule_prob=0.95,
        usefulness_score=2.85,
        usefulness_scale_max=3,
    )
    stamped = append_verdict_page(original, signal)
    assert isinstance(stamped, bytes)

    reader = PdfReader(Path_or_bytes := __import__("io").BytesIO(stamped))
    assert len(reader.pages) == 2
    verdict_text = reader.pages[-1].extract_text()
    assert "CONFORMANCE VERDICT: APPROVED" in verdict_text
    assert "job_ok_01" in verdict_text
    assert "ALL CLEAR" in verdict_text
    assert Path_or_bytes is not None

    re_extracted = extract_pdf_payload(stamped, filename="intake.pdf")
    assert not isinstance(re_extracted, dict)
    assert re_extracted.existing_verdict_tag == "APPROVED"
    assert re_extracted.existing_job_id == "job_ok_01"


def test_append_verdict_page_stamps_not_approved_with_errors_and_corrections() -> None:
    original = build_text_pdf("Deficient Intake", ["Study ID: BIO-7842-BIO-01", "Vague summary"])
    signal = NotApprovedSignal(
        job_id="job_rej_02",
        sop_id="SOP-QUAL-204",
        filename="deficient.pdf",
        triggered_defects=["missing_data", "poor_quality"],
        follows_format_prob=0.88,
        min_rule_prob=0.04,
        usefulness_score=0.35,
        usefulness_scale_max=3,
        remediation=RemediationReport(
            summary="Submission lacks quantitative storage telemetry and specific assay names.",
            source="deterministic_sop_fallback",
            errors=[
                RemediationErrorItem(
                    field_or_section="STORAGE & CHAIN OF CUSTODY",
                    rule_id="sop_204_r2_cold_chain",
                    category="missing_data",
                    rule_probability=0.04,
                    message="Numeric Celsius temperature and excursion duration are omitted.",
                )
            ],
            correction_and_expansion_requests=[
                CorrectionRequestItem(
                    field_or_section="STORAGE & CHAIN OF CUSTODY",
                    action="provide_missing",
                    instruction="Add logger temperature in C, duration in minutes, and seal status.",
                    gold_standard_hint=(
                        "Observed Logger Temperature: 11.4 C peak; Excursion Duration: 47 minutes."
                    ),
                )
            ],
        ),
    )
    stamped = append_verdict_page(original, signal)
    assert isinstance(stamped, bytes)

    re_extracted = extract_pdf_payload(stamped, filename="deficient.pdf")
    assert not isinstance(re_extracted, dict)
    assert re_extracted.existing_verdict_tag == "NOT_APPROVED"
    assert "CONFORMANCE VERDICT: NOT APPROVED" in re_extracted.raw_text
    assert "sop_204_r2_cold_chain" in re_extracted.raw_text
    assert "Add logger temperature in C" in re_extracted.raw_text
