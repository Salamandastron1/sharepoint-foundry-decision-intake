import json
from pathlib import Path

import pytest

from intake_gate.auth import StaticTokenProvider
from intake_gate.contracts import AllClearSignal, NotApprovedSignal, SopProfile
from intake_gate.decision_gate import DecisionGateClient
from intake_gate.pdf_io import (
    append_verdict_page,
    extract_pdf_payload,
    run_deterministic_precheck,
)
from intake_gate.remediation import RemediationClient, build_deterministic_remediation
from intake_gate.sharepoint import GraphSharePointConnector, LocalSharePointMirror
from scripts.generate_sample_pdfs import generate_sample_set
from tests.standins import StandInServer

SOP_PATH = Path(__file__).resolve().parents[1] / "data" / "sop_qual_204.json"


@pytest.fixture()
def sop_profile() -> SopProfile:
    return SopProfile.model_validate(json.loads(SOP_PATH.read_text(encoding="utf-8")))


def test_remediation_client_uses_openai_strict_json_on_reject_and_never_on_approved(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    samples = generate_sample_set(tmp_path)
    with StandInServer(expected_token="tok") as srv:
        auth = StaticTokenProvider("tok")
        gate = DecisionGateClient(srv.base_url, "microsoft-decision-1-1", auth)
        rem = RemediationClient(srv.base_url, "gpt-5.4-mini", auth)

        ok_payload = extract_pdf_payload(samples["conformant"].read_bytes(), "ok.pdf")
        assert not isinstance(ok_payload, dict)
        ok_pre = run_deterministic_precheck(ok_payload, sop_profile)
        ok_eval = gate.evaluate(ok_payload, ok_pre, sop_profile, {})
        assert not isinstance(ok_eval, dict)
        assert ok_eval.approved is True
        assert srv.state.count_requests("/openai/v1/responses") == 0

        bad_payload = extract_pdf_payload(samples["poor_quality_vague"].read_bytes(), "vague.pdf")
        assert not isinstance(bad_payload, dict)
        bad_pre = run_deterministic_precheck(bad_payload, sop_profile)
        bad_eval = gate.evaluate(bad_payload, bad_pre, sop_profile, {})
        assert not isinstance(bad_eval, dict)
        assert bad_eval.approved is False

        report = rem.generate(bad_payload, bad_pre, bad_eval, sop_profile, {})
        assert report.source == "azure_openai_structured"
        assert srv.state.count_requests("/openai/v1/responses") == 1
        assert len(report.errors) >= 1
        assert len(report.correction_and_expansion_requests) >= 1


def test_remediation_falls_back_to_deterministic_sop_templates_on_llm_outage(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    samples = generate_sample_set(tmp_path)
    with StandInServer(expected_token="tok") as srv:
        auth = StaticTokenProvider("tok")
        gate = DecisionGateClient(srv.base_url, "microsoft-decision-1-1", auth)
        srv.state.enqueue_fault("/openai/v1/responses", status=500)
        rem = RemediationClient(srv.base_url, "gpt-5.4-mini", auth)

        bad_payload = extract_pdf_payload(samples["missing_fields"].read_bytes(), "missing.pdf")
        assert not isinstance(bad_payload, dict)
        bad_pre = run_deterministic_precheck(bad_payload, sop_profile)
        bad_eval = gate.evaluate(bad_payload, bad_pre, sop_profile, {})
        assert not isinstance(bad_eval, dict)

        report = rem.generate(bad_payload, bad_pre, bad_eval, sop_profile, {})
        assert report.source == "deterministic_sop_fallback"
        assert len(report.errors) >= 2
        assert any(r.action == "provide_missing" for r in report.correction_and_expansion_requests)

        direct_fallback = build_deterministic_remediation(
            bad_payload, bad_pre, bad_eval, sop_profile, {}
        )
        assert direct_fallback.source == "deterministic_sop_fallback"


def test_graph_sharepoint_delta_read_in_place_append_and_loop_guard(
    tmp_path: Path, sop_profile: SopProfile
) -> None:
    samples = generate_sample_set(tmp_path)
    with StandInServer(expected_token="tok") as srv:
        srv.state.put_drive_file("01_conformant.pdf", samples["conformant"].read_bytes())
        srv.state.put_drive_file("02_missing.pdf", samples["missing_fields"].read_bytes())

        sp = GraphSharePointConnector(
            drive_id="drv_bio_01",
            auth=StaticTokenProvider("tok"),
            graph_base_url=srv.base_url,
            write_mode="in_place_append",
        )

        poll_1 = sp.poll_delta(delta_link=None)
        assert "error" not in poll_1
        assert len(poll_1["items"]) == 2
        cursor_1 = poll_1["delta_link"]

        processed_etags: dict[str, str] = {}
        for item in poll_1["items"]:
            raw_pdf = sp.download_pdf(item.item_id)
            assert isinstance(raw_pdf, bytes)
            parsed = extract_pdf_payload(raw_pdf, item.name)
            assert not isinstance(parsed, dict)
            assert parsed.existing_verdict_tag is None

            if "01_conformant" in item.name:
                sig: AllClearSignal | NotApprovedSignal = AllClearSignal(
                    job_id="job_1",
                    sop_id=sop_profile.sop_id,
                    filename=item.name,
                    follows_format_prob=0.97,
                    min_rule_prob=0.95,
                    usefulness_score=2.8,
                    usefulness_scale_max=3,
                )
            else:
                pre = run_deterministic_precheck(parsed, sop_profile)
                gate = DecisionGateClient(srv.base_url, "microsoft-decision-1-1", StaticTokenProvider("tok"))
                ev = gate.evaluate(parsed, pre, sop_profile, {})
                assert not isinstance(ev, dict)
                rep = build_deterministic_remediation(parsed, pre, ev, sop_profile, {})
                sig = NotApprovedSignal(
                    job_id="job_2",
                    sop_id=sop_profile.sop_id,
                    filename=item.name,
                    triggered_defects=ev.triggered_defects,
                    follows_format_prob=ev.follows_format_prob,
                    min_rule_prob=ev.min_rule_prob,
                    usefulness_score=ev.usefulness_score,
                    usefulness_scale_max=ev.usefulness_scale_max,
                    remediation=rep,
                )

            stamped = append_verdict_page(raw_pdf, sig)
            assert isinstance(stamped, bytes)
            wb = sp.write_reviewed_pdf(item.item_id, item.name, stamped, sig)
            assert "error" not in wb
            processed_etags[wb["item_id"]] = wb["etag"]

        poll_2 = sp.poll_delta(delta_link=cursor_1)
        assert "error" not in poll_2
        unseen = []
        for item in poll_2["items"]:
            if processed_etags.get(item.item_id) == item.etag:
                continue
            re_read = sp.download_pdf(item.item_id)
            assert isinstance(re_read, bytes)
            re_parsed = extract_pdf_payload(re_read, item.name)
            if not isinstance(re_parsed, dict) and re_parsed.existing_verdict_tag:
                continue
            unseen.append(item)
        assert unseen == []

        sp_items = list(srv.state.drive_items.values())
        assert sp_items[0].fields["ApprovalStatus"] == "Approved"
        assert sp_items[1].fields["ApprovalStatus"] == "Not Approved"


def test_local_sharepoint_mirror_roundtrip(tmp_path: Path, sop_profile: SopProfile) -> None:
    lib_dir = tmp_path / "sp_mirror"
    lib_dir.mkdir()
    samples = generate_sample_set(tmp_path / "src")
    (lib_dir / "intake_a.pdf").write_bytes(samples["conformant"].read_bytes())

    mirror = LocalSharePointMirror(root_dir=lib_dir)
    poll = mirror.poll_delta(None)
    assert len(poll["items"]) == 1
    item = poll["items"][0]
    raw = mirror.download_pdf(item.item_id)
    assert isinstance(raw, bytes)

    sig = AllClearSignal(
        job_id="job_local_1",
        sop_id=sop_profile.sop_id,
        filename=item.name,
        follows_format_prob=0.98,
        min_rule_prob=0.96,
        usefulness_score=2.9,
        usefulness_scale_max=3,
    )
    stamped = append_verdict_page(raw, sig)
    assert isinstance(stamped, bytes)
    wb = mirror.write_reviewed_pdf(item.item_id, item.name, stamped, sig)
    assert "error" not in wb

    re_parsed = extract_pdf_payload((lib_dir / "intake_a.pdf").read_bytes(), "intake_a.pdf")
    assert not isinstance(re_parsed, dict)
    assert re_parsed.existing_verdict_tag == "APPROVED"


@pytest.mark.parametrize("http_status", [401, 403, 404, 429, 500])
def test_graph_sharepoint_returns_structured_errors_on_http_failures(http_status: int) -> None:
    with StandInServer(expected_token="tok") as srv:
        srv.state.enqueue_fault("/v1.0/drives/drv_01/root/delta", status=http_status)
        sp = GraphSharePointConnector(
            drive_id="drv_01",
            auth=StaticTokenProvider("tok"),
            graph_base_url=srv.base_url,
        )
        res = sp.poll_delta(None)
        assert "error" in res
        assert res["status"] == http_status
