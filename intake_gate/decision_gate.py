import json
import math
import time
from typing import Any

import httpx

from intake_gate.auth import AuthProvider
from intake_gate.contracts import (
    DecisionEvaluation,
    DefectCategory,
    DeterministicCheckResult,
    DispositionChoice,
    PdfPayload,
    RuleScore,
    SopProfile,
)

SYSTEMONE_PATH = "/providers/microsoft/v1/systemone"
MAX_CONTEXT_TOKENS = 32_000
DISPOSITION_OPTIONS: tuple[DispositionChoice, ...] = (
    "approved",
    "missing_data",
    "malformed_data",
    "poor_quality",
    "uncertain",
)


def estimate_request_tokens(body: dict[str, Any], image_count: int) -> int:
    serialized = json.dumps(body, ensure_ascii=False)
    return math.ceil(len(serialized) / 3.5) + (512 * image_count)


def build_systemone_request(
    deployment: str,
    payload: PdfPayload,
    precheck: DeterministicCheckResult,
    sop: SopProfile,
    reference_lookup: dict[str, Any],
) -> dict[str, Any]:
    """Construct a structured Microsoft-Decision-1.1 /systemone request across noul, score, and choice."""
    state: dict[str, Any] = {
        "intake_document": {
            "filename": payload.filename,
            "page_count": payload.page_count,
            "char_count": payload.char_count,
            "raw_text": payload.raw_text,
            "detected_fields": payload.detected_fields,
            "scan_image_refs": [f"image:{asset.name}" for asset in payload.scan_assets],
            "deterministic_precheck": precheck.model_dump(),
        },
        "reference_lookup": reference_lookup,
        "sop_conformance_criteria": {
            "sop_id": sop.sop_id,
            "version": sop.version,
            "title": sop.title,
            "required_sections": sop.required_sections,
            "rules": [
                {
                    "rule_id": rule.rule_id,
                    "section": rule.section,
                    "description": rule.description,
                }
                for rule in sop.rules
            ],
        },
        "gold_standard_reference": sop.gold_standard_reference,
    }

    questions: dict[str, Any] = {
        "follows_format": {
            "type": "noul",
            "instructions": (
                "Does intake_document follow all structural sections, identifier patterns, "
                "ISO-8601 date formats, and quantitative unit rules defined in sop_conformance_criteria?"
            ),
            "criteria": {
                "true": (
                    "All required SOP section headings are present and every identifier, date, "
                    "and measurement follows exact SOP syntax without placeholders."
                ),
                "false": (
                    "One or more required sections are missing, field formats/units are malformed, "
                    "or placeholder tokens (such as TBD or N/A) appear."
                ),
            },
        }
    }

    for rule in sop.rules:
        questions[rule.rule_id] = {
            "type": "noul",
            "instructions": (
                f"Evaluate {rule.section} ({rule.rule_id}): {rule.description} "
                "Cross-check against reference_lookup and gold_standard_reference."
            ),
            "criteria": {
                "true": rule.true_criteria,
                "false": rule.false_criteria,
            },
        }

    questions["data_usefulness"] = {
        "type": "score",
        "instructions": (
            "Rate how operationally useful, specific, and actionable intake_document is "
            "compared against gold_standard_reference."
        ),
        "criteria": list(sop.usefulness_rubric),
    }

    questions["disposition"] = {
        "type": "choice",
        "instructions": (
            "Select the single primary conformance disposition for intake_document based on "
            "sop_conformance_criteria, reference_lookup, and gold_standard_reference."
        ),
        "criteria": {
            "approved": (
                "Follows required format, satisfies every SOP rule, aligns with active "
                "reference_lookup records, and provides actionable gold-standard specificity."
            ),
            "missing_data": (
                "Omits required SOP sections, mandatory sample/storage attributes, or uses "
                "placeholder tokens in place of required facts."
            ),
            "malformed_data": (
                "Contains invalid identifier syntax, non-ISO dates, wrong measurement units, "
                "or references a closed/mismatched study in reference_lookup."
            ),
            "poor_quality": (
                "Syntactically present but narrative or analytical justification is vague, "
                "generic, unquantified, or insufficient for laboratory execution."
            ),
            "uncertain": (
                "Ambiguous borderline submission where conformance cannot be determined with "
                "high confidence."
            ),
        },
    }

    body: dict[str, Any] = {
        "model": deployment,
        "state": state,
        "questions": questions,
    }
    if payload.scan_assets:
        body["assets"] = {
            asset.name: {
                "type": "image",
                "format": asset.media_format,
                "data_base64": asset.data_base64,
            }
            for asset in payload.scan_assets
        }

    est_tokens = estimate_request_tokens(body, len(payload.scan_assets))
    if est_tokens > MAX_CONTEXT_TOKENS:
        return {
            "error": (
                f"Estimated request size ({est_tokens} tokens) exceeds Microsoft-Decision-1.1 "
                f"{MAX_CONTEXT_TOKENS}-token context window"
            ),
            "code": "decision_context_exceeded",
            "estimated_tokens": est_tokens,
        }
    return body


def _valid_prob(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, int | float):
        return None
    fval = float(val)
    if math.isnan(fval) or math.isinf(fval) or not (0.0 <= fval <= 1.0):
        return None
    return fval


def _compute_margin(probs: list[float]) -> float:
    ranked = sorted(probs, reverse=True)
    if len(ranked) < 2:
        return ranked[0] if ranked else 0.0
    return round(ranked[0] - ranked[1], 6)


def evaluate_systemone_response(
    raw_response: dict[str, Any],
    precheck: DeterministicCheckResult,
    sop: SopProfile,
    latency_ms: float,
    approve_threshold: float = 0.90,
    usefulness_min_score: float = 2.0,
) -> DecisionEvaluation | dict[str, Any]:
    """Validate wire response probabilities and apply calibrated gating algebra."""
    answers = raw_response.get("answers")
    if not isinstance(answers, dict):
        return {
            "error": "Decision response is missing answers object",
            "code": "decision_response_invalid",
        }

    fmt_ans = answers.get("follows_format")
    if not isinstance(fmt_ans, dict) or fmt_ans.get("type") != "noul":
        return {
            "error": "Missing or invalid follows_format noul answer",
            "code": "decision_response_invalid",
        }
    follows_format_prob = _valid_prob(fmt_ans.get("noul"))
    if follows_format_prob is None:
        return {
            "error": "Invalid probability in follows_format noul answer",
            "code": "decision_response_invalid",
        }

    rule_scores: list[RuleScore] = []
    for rule in sop.rules:
        r_ans = answers.get(rule.rule_id)
        if not isinstance(r_ans, dict) or r_ans.get("type") != "noul":
            return {
                "error": f"Missing or invalid noul answer for rule '{rule.rule_id}'",
                "code": "decision_response_invalid",
            }
        prob = _valid_prob(r_ans.get("noul"))
        if prob is None:
            return {
                "error": f"Out-of-range probability for rule '{rule.rule_id}'",
                "code": "decision_response_invalid",
            }
        rule_scores.append(
            RuleScore(rule_id=rule.rule_id, probability=prob, passed=prob >= approve_threshold)
        )

    score_ans = answers.get("data_usefulness")
    n_levels = len(sop.usefulness_rubric)
    if not isinstance(score_ans, dict) or score_ans.get("type") != "score":
        return {
            "error": "Missing or invalid data_usefulness score answer",
            "code": "decision_response_invalid",
        }
    raw_level_probs = score_ans.get("probabilities")
    level_probs: list[float] = []
    if isinstance(raw_level_probs, list) and len(raw_level_probs) == n_levels:
        for item in raw_level_probs:
            p = _valid_prob(item)
            if p is None:
                return {
                    "error": "Invalid level probability in data_usefulness",
                    "code": "decision_response_invalid",
                }
            level_probs.append(p)
    elif isinstance(raw_level_probs, dict) and len(raw_level_probs) == n_levels:
        for idx in range(n_levels):
            p = _valid_prob(raw_level_probs.get(str(idx)))
            if p is None:
                return {
                    "error": "Invalid keyed level probability in data_usefulness",
                    "code": "decision_response_invalid",
                }
            level_probs.append(p)
    else:
        return {
            "error": "data_usefulness probabilities length does not match rubric levels",
            "code": "decision_response_invalid",
        }

    expected_score = round(sum(i * p for i, p in enumerate(level_probs)), 6)

    disp_ans = answers.get("disposition")
    if not isinstance(disp_ans, dict) or disp_ans.get("type") != "choice":
        return {
            "error": "Missing or invalid disposition choice answer",
            "code": "decision_response_invalid",
        }
    chosen = disp_ans.get("choice")
    raw_disp_probs = disp_ans.get("probabilities")
    if chosen not in DISPOSITION_OPTIONS or not isinstance(raw_disp_probs, dict):
        return {
            "error": "Invalid choice label or probability map in disposition",
            "code": "decision_response_invalid",
        }
    disp_probs: dict[str, float] = {}
    for opt in DISPOSITION_OPTIONS:
        p = _valid_prob(raw_disp_probs.get(opt))
        if p is None:
            return {
                "error": f"Missing or invalid probability for disposition option '{opt}'",
                "code": "decision_response_invalid",
            }
        disp_probs[opt] = p

    min_rule_prob = min((r.probability for r in rule_scores), default=follows_format_prob)
    all_rules_pass = all(r.passed for r in rule_scores)
    approved = (
        precheck.passed
        and follows_format_prob >= approve_threshold
        and all_rules_pass
        and expected_score >= usefulness_min_score
        and chosen == "approved"
    )

    failed_sorted = [
        r.rule_id for r in sorted(rule_scores, key=lambda x: x.probability) if not r.passed
    ]

    defects: list[DefectCategory] = []

    def add_defect(cat: DefectCategory) -> None:
        if cat not in defects:
            defects.append(cat)

    if not approved:
        for issue in precheck.issues:
            add_defect(issue.category)
        if chosen in {"missing_data", "malformed_data", "poor_quality"}:
            add_defect(chosen)
        rule_map = {r.rule_id: r for r in sop.rules}
        for rid in failed_sorted:
            action = rule_map[rid].remediation_action
            if action == "provide_missing":
                add_defect("missing_data")
            elif action == "fix_format":
                add_defect("malformed_data")
            else:
                add_defect("poor_quality")
        if follows_format_prob < approve_threshold and "missing_data" not in defects:
            add_defect("malformed_data")
        if expected_score < usefulness_min_score and not defects:
            add_defect("poor_quality")
        if not defects:
            add_defect("poor_quality")

    usage = raw_response.get("usage") if isinstance(raw_response.get("usage"), dict) else {}
    return DecisionEvaluation(
        approved=approved,
        model=str(raw_response.get("model") or "microsoft-decision-1.1"),
        latency_ms=round(latency_ms, 2),
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        follows_format_prob=follows_format_prob,
        rule_scores=rule_scores,
        min_rule_prob=min(follows_format_prob, min_rule_prob),
        usefulness_score=expected_score,
        usefulness_scale_max=n_levels - 1,
        usefulness_level_probs=level_probs,
        disposition_choice=chosen,
        disposition_probs=disp_probs,
        disposition_margin=_compute_margin(list(disp_probs.values())),
        triggered_defects=defects,
        failed_rule_ids=failed_sorted,
    )


class DecisionGateClient:
    """Reusable Microsoft-Decision-1.1 client for POST <endpoint>/providers/microsoft/v1/systemone."""

    def __init__(
        self,
        endpoint: str,
        deployment: str,
        auth: AuthProvider,
        approve_threshold: float = 0.90,
        usefulness_min_score: float = 2.0,
        timeout: float = 20.0,
        max_retries_429: int = 2,
    ) -> None:
        self._endpoint = endpoint.strip().rstrip("/")
        self._deployment = deployment.strip()
        self._auth = auth
        self._approve_threshold = approve_threshold
        self._usefulness_min_score = usefulness_min_score
        self._max_retries_429 = max_retries_429
        self._http = httpx.Client(timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def evaluate(
        self,
        payload: PdfPayload,
        precheck: DeterministicCheckResult,
        sop: SopProfile,
        reference_lookup: dict[str, Any],
    ) -> DecisionEvaluation | dict[str, Any]:
        if not self._endpoint or not self._deployment:
            return {
                "error": "FOUNDRY_ENDPOINT and DECISION_DEPLOYMENT must be configured",
                "code": "decision_not_configured",
                "status": 0,
            }

        req_body = build_systemone_request(
            deployment=self._deployment,
            payload=payload,
            precheck=precheck,
            sop=sop,
            reference_lookup=reference_lookup,
        )
        if "error" in req_body:
            return req_body

        hdrs = self._auth.auth_headers()
        if "error" in hdrs:
            return {"error": hdrs["error"], "code": "decision_auth_unavailable", "status": 0}

        url = f"{self._endpoint}{SYSTEMONE_PATH}"
        attempt = 0
        while True:
            started = time.perf_counter()
            try:
                resp = self._http.post(
                    url,
                    headers={**hdrs, "Content-Type": "application/json", "Accept": "application/json"},
                    json=req_body,
                )
            except httpx.HTTPError as exc:
                return {
                    "error": f"Microsoft-Decision-1.1 endpoint unreachable: {exc}",
                    "code": "decision_unavailable",
                    "status": 0,
                }
            latency_ms = (time.perf_counter() - started) * 1000.0

            if resp.status_code == 429:
                retry_hdr = resp.headers.get("Retry-After")
                if attempt < self._max_retries_429:
                    delay = float(retry_hdr) if (retry_hdr and retry_hdr.isdigit()) else (0.25 * (2**attempt))
                    time.sleep(min(delay, 2.0))
                    attempt += 1
                    continue
                return {
                    "error": "Microsoft-Decision-1.1 deployment rate limit exceeded",
                    "code": "decision_throttled",
                    "status": 429,
                    "retry_after": retry_hdr,
                }
            if resp.status_code == 400 or resp.status_code == 422:
                return {
                    "error": "Microsoft-Decision-1.1 rejected question or state shape",
                    "code": "decision_bad_request",
                    "status": resp.status_code,
                }
            if resp.status_code in {401, 403}:
                return {
                    "error": "Microsoft-Decision-1.1 authentication or RBAC authorization failed",
                    "code": "decision_auth_failed",
                    "status": resp.status_code,
                }
            if resp.status_code == 404:
                return {
                    "error": "Microsoft-Decision-1.1 /providers/microsoft/v1/systemone endpoint not found",
                    "code": "decision_not_found",
                    "status": 404,
                }
            if resp.status_code != 200:
                return {
                    "error": f"Microsoft-Decision-1.1 returned HTTP {resp.status_code}",
                    "code": "decision_unavailable",
                    "status": resp.status_code,
                }

            try:
                raw_json = resp.json()
            except ValueError:
                return {
                    "error": "Microsoft-Decision-1.1 returned non-JSON response",
                    "code": "decision_response_invalid",
                    "status": 200,
                }

            return evaluate_systemone_response(
                raw_response=raw_json,
                precheck=precheck,
                sop=sop,
                latency_ms=latency_ms,
                approve_threshold=self._approve_threshold,
                usefulness_min_score=self._usefulness_min_score,
            )
