import json
from typing import Any

import httpx
from pydantic import ValidationError

from intake_gate.auth import AuthProvider
from intake_gate.contracts import (
    CorrectionRequestItem,
    DecisionEvaluation,
    DefectCategory,
    DeterministicCheckResult,
    PdfPayload,
    RemediationAction,
    RemediationErrorItem,
    RemediationReport,
    SopProfile,
    strict_remediation_json_schema,
)


def _gold_snippet_for_section(gold_text: str, header_hint: str) -> str:
    blocks = [b.strip() for b in gold_text.split("\n\n") if b.strip()]
    target = header_hint.upper()
    for block in blocks:
        first_line = block.splitlines()[0].strip().upper()
        if first_line in target or any(word in first_line for word in target.split() if len(word) > 4):
            compact = " | ".join(line.strip() for line in block.splitlines()[1:4])
            if compact:
                return compact[:240]
    return blocks[0][:240] if blocks else "Follow SOP gold-standard reference format."


def build_deterministic_remediation(
    payload: PdfPayload,
    precheck: DeterministicCheckResult,
    evaluation: DecisionEvaluation,
    sop: SopProfile,
    reference_lookup: dict[str, Any],
) -> RemediationReport:
    """Build deterministic SOP-grounded errors and correction prompts without an LLM call."""
    errors: list[RemediationErrorItem] = []
    requests: list[CorrectionRequestItem] = []
    seen_sections: set[str] = set()

    for issue in precheck.issues:
        errors.append(
            RemediationErrorItem(
                field_or_section=issue.field_or_section,
                rule_id=issue.code,
                category=issue.category,
                rule_probability=0.0,
                message=issue.message,
            )
        )
        act: RemediationAction = (
            "fix_format" if issue.category == "malformed_data" else "provide_missing"
        )
        key = f"{issue.field_or_section}:{act}"
        if key not in seen_sections:
            seen_sections.add(key)
            requests.append(
                CorrectionRequestItem(
                    field_or_section=issue.field_or_section,
                    action=act,
                    instruction=f"Resolve {issue.code}: {issue.message}",
                    gold_standard_hint=_gold_snippet_for_section(
                        sop.gold_standard_reference, issue.field_or_section
                    ),
                )
            )

    study_rec = (reference_lookup or {}).get("study_record")
    if isinstance(study_rec, dict) and study_rec.get("status") not in {None, "ACTIVE"}:
        errors.append(
            RemediationErrorItem(
                field_or_section="study_id",
                rule_id="reference_study_status",
                category="malformed_data",
                rule_probability=0.0,
                message=(
                    f"Referenced Study ID '{study_rec.get('study_id')}' has status "
                    f"'{study_rec.get('status')}' in reference master table (must be ACTIVE)."
                ),
            )
        )
        requests.append(
            CorrectionRequestItem(
                field_or_section="study_id",
                action="fix_format",
                instruction="Provide an ACTIVE registered Study ID matching the submitted sample lot.",
                gold_standard_hint="Study ID: BIO-7842-BIO-01 (ACTIVE)",
            )
        )

    rule_map = {r.rule_id: r for r in sop.rules}
    score_map = {r.rule_id: r.probability for r in evaluation.rule_scores}
    for rid in evaluation.failed_rule_ids:
        rule = rule_map[rid]
        prob = score_map.get(rid, 0.0)
        cat: DefectCategory = (
            "missing_data"
            if rule.remediation_action == "provide_missing"
            else ("malformed_data" if rule.remediation_action == "fix_format" else "poor_quality")
        )
        errors.append(
            RemediationErrorItem(
                field_or_section=rule.section,
                rule_id=rid,
                category=cat,
                rule_probability=prob,
                message=f"Failed {rid} (calibrated probability {prob:.2f}): {rule.description}",
            )
        )
        requests.append(
            CorrectionRequestItem(
                field_or_section=rule.section,
                action=rule.remediation_action,
                instruction=rule.remediation_template,
                gold_standard_hint=_gold_snippet_for_section(sop.gold_standard_reference, rule.section),
            )
        )

    if not errors:
        errors.append(
            RemediationErrorItem(
                field_or_section="document",
                rule_id="data_usefulness",
                category="poor_quality",
                rule_probability=round(
                    evaluation.usefulness_score / max(1, evaluation.usefulness_scale_max), 4
                ),
                message=(
                    f"Usefulness score {evaluation.usefulness_score:.2f}/"
                    f"{evaluation.usefulness_scale_max} fell below minimum threshold."
                ),
            )
        )
        requests.append(
            CorrectionRequestItem(
                field_or_section="DEVIATION / OBSERVATION SUMMARY",
                action="expand_detail",
                instruction=(
                    "Expand submission with quantitative measurements, exact timestamps, "
                    "affected vial counts, and named validated assays."
                ),
                gold_standard_hint=_gold_snippet_for_section(
                    sop.gold_standard_reference, "DEVIATION / OBSERVATION SUMMARY"
                ),
            )
        )

    defect_labels = ", ".join(evaluation.triggered_defects) or "sop_deviation"
    summary = (
        f"Document '{payload.filename}' marked NOT APPROVED under {sop.sop_id} due to "
        f"{defect_labels} (usefulness score {evaluation.usefulness_score:.2f}/"
        f"{evaluation.usefulness_scale_max}, min rule probability {evaluation.min_rule_prob:.2f})."
    )
    return RemediationReport(
        summary=summary,
        source="deterministic_sop_fallback",
        errors=errors,
        correction_and_expansion_requests=requests,
    )


def _extract_responses_text(resp_json: dict[str, Any]) -> str | None:
    if isinstance(resp_json.get("output_text"), str) and resp_json["output_text"].strip():
        return resp_json["output_text"]
    for item in resp_json.get("output") or []:
        if isinstance(item, dict):
            for content in item.get("content") or []:
                if isinstance(content, dict) and isinstance(content.get("text"), str):
                    return content["text"]
    return None


class RemediationClient:
    """Author NOT_APPROVED error and expansion guidance using Azure OpenAI strict JSON Schema."""

    def __init__(
        self,
        endpoint: str = "",
        deployment: str = "",
        auth: AuthProvider | None = None,
        timeout: float = 25.0,
    ) -> None:
        self._endpoint = endpoint.strip().rstrip("/")
        self._deployment = deployment.strip()
        self._auth = auth
        self._http = httpx.Client(timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def generate(
        self,
        payload: PdfPayload,
        precheck: DeterministicCheckResult,
        evaluation: DecisionEvaluation,
        sop: SopProfile,
        reference_lookup: dict[str, Any],
    ) -> RemediationReport:
        if evaluation.approved:
            raise ValueError("RemediationClient.generate must never be invoked on APPROVED evaluations")

        if not self._endpoint or not self._deployment or self._auth is None:
            return build_deterministic_remediation(payload, precheck, evaluation, sop, reference_lookup)

        hdrs = self._auth.auth_headers()
        if "error" in hdrs:
            return build_deterministic_remediation(payload, precheck, evaluation, sop, reference_lookup)

        failed_rules = [
            r.model_dump() for r in sop.rules if r.rule_id in set(evaluation.failed_rule_ids)
        ]
        prompt_context = {
            "filename": payload.filename,
            "raw_pdf_text": payload.raw_text,
            "deterministic_issues": [i.model_dump() for i in precheck.issues],
            "decision_evaluation": {
                "follows_format_prob": evaluation.follows_format_prob,
                "usefulness_score": evaluation.usefulness_score,
                "usefulness_scale_max": evaluation.usefulness_scale_max,
                "disposition_choice": evaluation.disposition_choice,
                "triggered_defects": evaluation.triggered_defects,
                "rule_scores": [rs.model_dump() for rs in evaluation.rule_scores],
            },
            "failed_sop_rules": failed_rules,
            "reference_lookup": reference_lookup,
            "gold_standard_reference": sop.gold_standard_reference,
        }

        request_body = {
            "model": self._deployment,
            "instructions": (
                "You generate actionable conformance error reports for rejected intake PDFs. "
                "Ground every error and correction request strictly in failed_sop_rules, "
                "deterministic_issues, reference_lookup, and gold_standard_reference. "
                "Do not invent rules outside the provided SOP."
            ),
            "input": json.dumps(prompt_context, ensure_ascii=False),
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "intake_remediation_report",
                    "strict": True,
                    "schema": strict_remediation_json_schema(),
                }
            },
        }

        try:
            resp = self._http.post(
                f"{self._endpoint}/openai/v1/responses",
                headers={**hdrs, "Content-Type": "application/json"},
                json=request_body,
            )
            if resp.status_code != 200:
                return build_deterministic_remediation(
                    payload, precheck, evaluation, sop, reference_lookup
                )
            raw_text = _extract_responses_text(resp.json())
            if not raw_text:
                return build_deterministic_remediation(
                    payload, precheck, evaluation, sop, reference_lookup
                )
            parsed = json.loads(raw_text)
            return RemediationReport(
                summary=parsed["summary"],
                source="azure_openai_structured",
                errors=[RemediationErrorItem.model_validate(e) for e in parsed["errors"]],
                correction_and_expansion_requests=[
                    CorrectionRequestItem.model_validate(c)
                    for c in parsed["correction_and_expansion_requests"]
                ],
            )
        except (httpx.HTTPError, ValueError, KeyError, ValidationError):
            return build_deterministic_remediation(payload, precheck, evaluation, sop, reference_lookup)
