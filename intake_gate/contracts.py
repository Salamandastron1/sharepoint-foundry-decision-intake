from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

DefectCategory = Literal["missing_data", "malformed_data", "poor_quality"]
DispositionChoice = Literal["approved", "missing_data", "malformed_data", "poor_quality", "uncertain"]
RemediationAction = Literal["provide_missing", "fix_format", "expand_detail"]


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class SopRule(BaseModel):
    rule_id: str
    section: str
    description: str
    true_criteria: str
    false_criteria: str
    remediation_action: RemediationAction
    remediation_template: str


class SopProfile(BaseModel):
    sop_id: str
    version: str
    title: str
    domain: str
    required_sections: list[str]
    field_patterns: dict[str, str] = Field(default_factory=dict)
    forbidden_placeholders: list[str] = Field(default_factory=list)
    rules: list[SopRule]
    usefulness_rubric: list[str] = Field(min_length=2)
    gold_standard_reference: str
    reference_studies: dict[str, dict[str, Any]] = Field(default_factory=dict)


class PdfImageAsset(BaseModel):
    name: str
    media_format: Literal["png", "jpeg"] = "png"
    data_base64: str


class PdfPayload(BaseModel):
    filename: str
    sha256: str
    page_count: int
    char_count: int
    raw_text: str
    detected_fields: dict[str, str] = Field(default_factory=dict)
    existing_verdict_tag: str | None = None
    existing_job_id: str | None = None
    scan_assets: list[PdfImageAsset] = Field(default_factory=list)


class DeterministicIssue(BaseModel):
    code: str
    category: DefectCategory
    field_or_section: str
    message: str


class DeterministicCheckResult(BaseModel):
    passed: bool
    issues: list[DeterministicIssue] = Field(default_factory=list)


class RuleScore(BaseModel):
    rule_id: str
    probability: float = Field(ge=0.0, le=1.0)
    passed: bool


class DecisionEvaluation(BaseModel):
    approved: bool
    model: str
    latency_ms: float
    prompt_tokens: int = 0
    follows_format_prob: float = Field(ge=0.0, le=1.0)
    rule_scores: list[RuleScore]
    min_rule_prob: float = Field(ge=0.0, le=1.0)
    usefulness_score: float = Field(ge=0.0)
    usefulness_scale_max: int
    usefulness_level_probs: list[float]
    disposition_choice: DispositionChoice
    disposition_probs: dict[str, float]
    disposition_margin: float = Field(ge=0.0, le=1.0)
    triggered_defects: list[DefectCategory] = Field(default_factory=list)
    failed_rule_ids: list[str] = Field(default_factory=list)


class RemediationErrorItem(BaseModel):
    field_or_section: str
    rule_id: str
    category: DefectCategory
    rule_probability: float = Field(ge=0.0, le=1.0)
    message: str


class CorrectionRequestItem(BaseModel):
    field_or_section: str
    action: RemediationAction
    instruction: str
    gold_standard_hint: str


class RemediationReport(BaseModel):
    summary: str
    source: Literal["azure_openai_structured", "deterministic_sop_fallback"]
    errors: list[RemediationErrorItem]
    correction_and_expansion_requests: list[CorrectionRequestItem]


class AllClearSignal(BaseModel):
    signal_type: Literal["ALL_CLEAR"] = "ALL_CLEAR"
    job_id: str
    sop_id: str
    filename: str
    sharepoint_item_id: str | None = None
    sharepoint_etag: str | None = None
    evaluated_at: str = Field(default_factory=utc_now_iso)
    detected_fields: dict[str, str] = Field(default_factory=dict)
    follows_format_prob: float
    min_rule_prob: float
    usefulness_score: float
    usefulness_scale_max: int


class NotApprovedSignal(BaseModel):
    signal_type: Literal["NOT_APPROVED"] = "NOT_APPROVED"
    job_id: str
    sop_id: str
    filename: str
    sharepoint_item_id: str | None = None
    sharepoint_etag: str | None = None
    evaluated_at: str = Field(default_factory=utc_now_iso)
    triggered_defects: list[DefectCategory]
    follows_format_prob: float
    min_rule_prob: float
    usefulness_score: float
    usefulness_scale_max: int
    remediation: RemediationReport


def strict_remediation_json_schema() -> dict[str, Any]:
    """Return an Azure OpenAI strict=true compatible JSON Schema for NOT_APPROVED feedback."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "errors", "correction_and_expansion_requests"],
        "properties": {
            "summary": {
                "type": "string",
                "description": (
                    "Concise 1-2 sentence explanation of why the intake PDF was marked NOT APPROVED."
                ),
            },
            "errors": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "field_or_section",
                        "rule_id",
                        "category",
                        "rule_probability",
                        "message",
                    ],
                    "properties": {
                        "field_or_section": {"type": "string"},
                        "rule_id": {"type": "string"},
                        "category": {
                            "type": "string",
                            "enum": ["missing_data", "malformed_data", "poor_quality"],
                        },
                        "rule_probability": {"type": "number"},
                        "message": {"type": "string"},
                    },
                },
            },
            "correction_and_expansion_requests": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["field_or_section", "action", "instruction", "gold_standard_hint"],
                    "properties": {
                        "field_or_section": {"type": "string"},
                        "action": {
                            "type": "string",
                            "enum": ["provide_missing", "fix_format", "expand_detail"],
                        },
                        "instruction": {"type": "string"},
                        "gold_standard_hint": {"type": "string"},
                    },
                },
            },
        },
    }
