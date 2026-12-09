import json
from pathlib import Path

import pytest

from intake_gate.contracts import SopProfile, strict_remediation_json_schema

SOP_PATH = Path(__file__).resolve().parents[1] / "data" / "sop_qual_204.json"


def test_sop_profile_loads_all_rules_and_gold_standard() -> None:
    raw = json.loads(SOP_PATH.read_text(encoding="utf-8"))
    profile = SopProfile.model_validate(raw)
    assert profile.sop_id == "SOP-QUAL-204"
    assert len(profile.rules) == 4
    assert len(profile.usefulness_rubric) == 4
    assert "BIO-7842-BIO-01" in profile.gold_standard_reference


@pytest.mark.parametrize(
    ("node_getter", "expected_required"),
    [
        (lambda s: s, ["summary", "errors", "correction_and_expansion_requests"]),
        (
            lambda s: s["properties"]["errors"]["items"],
            ["field_or_section", "rule_id", "category", "rule_probability", "message"],
        ),
        (
            lambda s: s["properties"]["correction_and_expansion_requests"]["items"],
            ["field_or_section", "action", "instruction", "gold_standard_hint"],
        ),
    ],
)
def test_strict_remediation_schema_disallows_additional_properties(
    node_getter, expected_required: list[str]
) -> None:
    schema = strict_remediation_json_schema()
    node = node_getter(schema)
    assert node["additionalProperties"] is False
    assert node["required"] == expected_required


def test_partner_handoff_doc_covers_setup_runbook_and_no_ai_punctuation() -> None:
    handoff_path = SOP_PATH.parents[1] / "docs" / "PARTNER_HANDOFF.md"
    content = handoff_path.read_text(encoding="utf-8")
    for required in [
        "/providers/microsoft/v1/systemone",
        "Sites.Selected",
        "az cognitiveservices account deployment create",
        "Unity Catalog",
    ]:
        assert required in content
    for forbidden in ["\u2014", "\u2013", "\u2018", "\u2019", "\u201c", "\u201d"]:
        assert forbidden not in content
