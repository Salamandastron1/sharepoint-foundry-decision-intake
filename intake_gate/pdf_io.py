import base64
import hashlib
import io
import re
import textwrap
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError, PdfStreamError

from intake_gate.contracts import (
    AllClearSignal,
    DeterministicCheckResult,
    DeterministicIssue,
    NotApprovedSignal,
    PdfImageAsset,
    PdfPayload,
    SopProfile,
)

VERDICT_METADATA_KEY = "/IntakeVerdict"
JOB_ID_METADATA_KEY = "/IntakeJobId"

FIELD_LABEL_MAP: dict[str, str] = {
    "study_id": r"Study ID:\s*([^\r\n]+)",
    "lot_number": r"Lot Number:\s*([^\r\n]+)",
    "collection_date": r"Collection Date:\s*([^\r\n]+)",
}


def _escape_pdf_text(text: str) -> str:
    safe_ascii = text.encode("latin-1", errors="replace").decode("latin-1")
    return safe_ascii.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _render_pdf_pages(
    pages_ops: list[list[str]],
    page_width: int = 612,
    page_height: int = 792,
) -> bytes:
    """Assemble a minimal, standards-compliant PDF 1.7 document using Base-14 Helvetica fonts."""
    objects: list[bytes] = []

    def add_obj(body: bytes) -> int:
        objects.append(body)
        return len(objects)

    font_regular_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font_bold_id = add_obj(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>")
    pages_placeholder_id = add_obj(b"")

    kids_refs: list[str] = []
    for ops in pages_ops:
        stream_bytes = "\n".join(ops).encode("latin-1", errors="replace")
        content_id = add_obj(
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream"
        )
        page_dict = (
            f"<< /Type /Page /Parent {pages_placeholder_id} 0 R "
            f"/MediaBox [0 0 {page_width} {page_height}] "
            f"/Resources << /Font << /F1 {font_regular_id} 0 R /F2 {font_bold_id} 0 R >> >> "
            f"/Contents {content_id} 0 R >>"
        ).encode("ascii")
        page_id = add_obj(page_dict)
        kids_refs.append(f"{page_id} 0 R")

    objects[pages_placeholder_id - 1] = (
        f"<< /Type /Pages /Kids [{' '.join(kids_refs)}] /Count {len(kids_refs)} >>".encode("ascii")
    )
    catalog_id = add_obj(f"<< /Type /Catalog /Pages {pages_placeholder_id} 0 R >>".encode("ascii"))

    buf = io.BytesIO()
    buf.write(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for idx, obj in enumerate(objects, start=1):
        offsets.append(buf.tell())
        buf.write(f"{idx} 0 obj\n".encode("ascii"))
        buf.write(obj)
        buf.write(b"\nendobj\n")

    xref_pos = buf.tell()
    buf.write(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.write(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        buf.write(f"{offset:010d} 00000 n \n".encode("ascii"))
    buf.write(
        f"trailer\n<< /Size {len(objects) + 1} /Root {catalog_id} 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return buf.getvalue()


def build_text_pdf(
    title: str,
    lines: list[str],
    banner_rgb: tuple[float, float, float] | None = None,
) -> bytes:
    """Create a clean multi-page text PDF with optional top colored header banner."""
    wrapped_items: list[tuple[str, str, int]] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            wrapped_items.append(("", "F1", 10))
            continue
        is_heading = stripped.isupper() and len(stripped) <= 72 and ":" not in stripped
        font = "F2" if is_heading else "F1"
        size = 11 if is_heading else 10
        for chunk in textwrap.wrap(stripped, width=86) or [""]:
            wrapped_items.append((chunk, font, size))

    pages_ops: list[list[str]] = []
    idx = 0
    page_num = 0
    while idx < len(wrapped_items) or page_num == 0:
        ops: list[str] = []
        y = 742
        if page_num == 0:
            if banner_rgb is not None:
                r, g, b = banner_rgb
                ops.append(f"q {r:.3f} {g:.3f} {b:.3f} rg 36 726 540 38 re f Q")
                ops.append(
                    f"BT /F2 13 Tf 1 1 1 rg 48 740 Td ({_escape_pdf_text(title)}) Tj ET"
                )
                y = 704
            else:
                ops.append(
                    f"BT /F2 14 Tf 0.08 0.14 0.28 rg 44 742 Td ({_escape_pdf_text(title)}) Tj ET"
                )
                ops.append("q 0.75 0.78 0.84 RG 1 w 44 732 m 568 732 l S Q")
                y = 712

        while idx < len(wrapped_items) and y >= 54:
            text, font, size = wrapped_items[idx]
            if text:
                ops.append(
                    f"BT /{font} {size} Tf 0.1 0.1 0.1 rg 44 {y} Td ({_escape_pdf_text(text)}) Tj ET"
                )
                y -= 15 if font == "F2" else 13
            else:
                y -= 8
            idx += 1

        pages_ops.append(ops)
        page_num += 1
        if idx >= len(wrapped_items):
            break

    return _render_pdf_pages(pages_ops)


def extract_pdf_payload(pdf_bytes: bytes, filename: str) -> PdfPayload | dict[str, Any]:
    """Deterministically read raw PDF text, scan images (if textless), and verdict metadata."""
    if not pdf_bytes:
        return {"error": "Uploaded PDF payload is empty", "code": "pdf_empty"}

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        page_count = len(reader.pages)
        page_texts = [page.extract_text() or "" for page in reader.pages]
    except (PdfReadError, PdfStreamError, ValueError, OSError) as exc:
        return {"error": f"Invalid or unreadable PDF stream: {exc}", "code": "pdf_malformed"}

    if page_count == 0:
        return {"error": "PDF contains zero pages", "code": "pdf_malformed"}

    raw_text = "\n\n".join(t.strip() for t in page_texts if t.strip())
    char_count = len(raw_text)

    detected_fields: dict[str, str] = {}
    for key, pattern in FIELD_LABEL_MAP.items():
        match = re.search(pattern, raw_text)
        if match:
            detected_fields[key] = match.group(1).strip()

    meta = reader.metadata or {}
    verdict_tag = meta.get(VERDICT_METADATA_KEY)
    job_tag = meta.get(JOB_ID_METADATA_KEY)

    scan_assets: list[PdfImageAsset] = []
    if char_count == 0:
        for page_idx, page in enumerate(reader.pages):
            for img_idx, image_file in enumerate(getattr(page, "images", [])):
                ext = Path(image_file.name).suffix.lower().lstrip(".")
                fmt = "jpeg" if ext in {"jpg", "jpeg"} else "png"
                scan_assets.append(
                    PdfImageAsset(
                        name=f"page_{page_idx + 1}_{img_idx + 1}.{fmt}",
                        media_format=fmt,
                        data_base64=base64.b64encode(image_file.data).decode("ascii"),
                    )
                )

    return PdfPayload(
        filename=filename,
        sha256=hashlib.sha256(pdf_bytes).hexdigest(),
        page_count=page_count,
        char_count=char_count,
        raw_text=raw_text,
        detected_fields=detected_fields,
        existing_verdict_tag=str(verdict_tag) if verdict_tag else None,
        existing_job_id=str(job_tag) if job_tag else None,
        scan_assets=scan_assets,
    )


def run_deterministic_precheck(payload: PdfPayload, sop: SopProfile) -> DeterministicCheckResult:
    """Run fast, zero-cost structural syntax and placeholder checks before Microsoft-Decision-1.1."""
    issues: list[DeterministicIssue] = []

    if payload.char_count == 0 and not payload.scan_assets:
        issues.append(
            DeterministicIssue(
                code="EMPTY_DOCUMENT",
                category="missing_data",
                field_or_section="document",
                message="PDF contains neither extractable text nor embedded scan images.",
            )
        )
        return DeterministicCheckResult(passed=False, issues=issues)

    if payload.char_count > 0:
        upper_text = payload.raw_text.upper()
        for section in sop.required_sections:
            if section.upper() not in upper_text:
                issues.append(
                    DeterministicIssue(
                        code="MISSING_SECTION",
                        category="missing_data",
                        field_or_section=section,
                        message=f"Required SOP section '{section}' is missing from the PDF.",
                    )
                )

        placeholder_upper = {token.upper() for token in sop.forbidden_placeholders}
        for field_name, regex in sop.field_patterns.items():
            val = payload.detected_fields.get(field_name, "").strip()
            if not val:
                issues.append(
                    DeterministicIssue(
                        code="MISSING_FIELD",
                        category="missing_data",
                        field_or_section=field_name,
                        message=f"Required field '{field_name}' is missing or blank.",
                    )
                )
            elif val.upper() in placeholder_upper:
                issues.append(
                    DeterministicIssue(
                        code="PLACEHOLDER_TOKEN",
                        category="missing_data",
                        field_or_section=field_name,
                        message=f"Field '{field_name}' uses forbidden placeholder '{val}'.",
                    )
                )
            elif not re.fullmatch(regex, val):
                issues.append(
                    DeterministicIssue(
                        code="MALFORMED_FIELD",
                        category="malformed_data",
                        field_or_section=field_name,
                        message=(
                            f"Field '{field_name}' value '{val}' does not match required "
                            f"SOP pattern '{regex}'."
                        ),
                    )
                )

        for token in sop.forbidden_placeholders:
            token_pat = rf"(?i)(?::\s*{re.escape(token)}\b|\b{re.escape(token)}\b)"
            if re.search(token_pat, payload.raw_text):
                already_flagged = any(
                    i.code == "PLACEHOLDER_TOKEN" and token.upper() in i.message.upper()
                    for i in issues
                )
                if not already_flagged:
                    issues.append(
                        DeterministicIssue(
                            code="PLACEHOLDER_TOKEN",
                            category="missing_data",
                            field_or_section="document_body",
                            message=f"Document contains unfulfilled placeholder token '{token}'.",
                        )
                    )

    return DeterministicCheckResult(passed=len(issues) == 0, issues=issues)


def append_verdict_page(
    original_pdf_bytes: bytes,
    signal: AllClearSignal | NotApprovedSignal,
) -> bytes | dict[str, Any]:
    """Append an APPROVED or NOT APPROVED + itemized remediation appendix page onto the PDF."""
    try:
        original_reader = PdfReader(io.BytesIO(original_pdf_bytes))
    except (PdfReadError, PdfStreamError, ValueError, OSError) as exc:
        return {"error": f"Cannot append verdict page to invalid PDF: {exc}", "code": "pdf_malformed"}

    if isinstance(signal, AllClearSignal):
        banner_title = "CONFORMANCE VERDICT: APPROVED"
        banner_rgb = (0.08, 0.48, 0.27)
        verdict_tag = "APPROVED"
        lines = [
            f"Job ID: {signal.job_id}",
            f"Governing SOP: {signal.sop_id}",
            f"Document: {signal.filename}",
            f"Evaluated At (UTC): {signal.evaluated_at}",
            "",
            "CALIBRATED DECISION METRICS (MICROSOFT-DECISION-1.1)",
            f"Format Conformance Probability: {signal.follows_format_prob:.2%}",
            f"Minimum SOP Rule Probability: {signal.min_rule_prob:.2%}",
            f"Gold-Standard Usefulness Score: {signal.usefulness_score:.2f} / {signal.usefulness_scale_max}",
            "",
            "DOWNSTREAM DISPOSITION",
            "Status: ALL CLEAR - Document meets SOP conformance and gold-standard usefulness criteria.",
            "Action Required: None. Intake record routed to downstream All Clear queue.",
        ]
    else:
        banner_title = "CONFORMANCE VERDICT: NOT APPROVED - CORRECTIONS REQUIRED"
        banner_rgb = (0.72, 0.11, 0.14)
        verdict_tag = "NOT_APPROVED"
        defects_str = ", ".join(signal.triggered_defects) or "sop_deviation"
        lines = [
            f"Job ID: {signal.job_id}",
            f"Governing SOP: {signal.sop_id}",
            f"Document: {signal.filename}",
            f"Evaluated At (UTC): {signal.evaluated_at}",
            f"Triggered Defect Categories: {defects_str}",
            "",
            "CALIBRATED DECISION METRICS (MICROSOFT-DECISION-1.1)",
            f"Format Conformance Probability: {signal.follows_format_prob:.2%}",
            f"Minimum SOP Rule Probability: {signal.min_rule_prob:.2%}",
            f"Gold-Standard Usefulness Score: {signal.usefulness_score:.2f} / {signal.usefulness_scale_max}",
            "",
            "REMEDIATION SUMMARY",
            signal.remediation.summary,
            "",
            "ERRORS DETECTED",
        ]
        for idx, err in enumerate(signal.remediation.errors, start=1):
            lines.append(
                f"{idx}. [{err.category.upper()}] {err.field_or_section} "
                f"(Rule: {err.rule_id}, p={err.rule_probability:.2f}): {err.message}"
            )
        lines.append("")
        lines.append("REQUIRED CORRECTIONS & DATA EXPANSIONS")
        for idx, req in enumerate(signal.remediation.correction_and_expansion_requests, start=1):
            lines.append(f"{idx}. [{req.action.upper()}] {req.field_or_section}: {req.instruction}")
            lines.append(f"   Gold-Standard Reference Example: {req.gold_standard_hint}")

    verdict_pdf_bytes = build_text_pdf(banner_title, lines, banner_rgb=banner_rgb)
    verdict_reader = PdfReader(io.BytesIO(verdict_pdf_bytes))

    writer = PdfWriter()
    for page in original_reader.pages:
        writer.add_page(page)
    for page in verdict_reader.pages:
        writer.add_page(page)

    preserved_meta: dict[str, str] = {}
    if original_reader.metadata:
        for k, v in original_reader.metadata.items():
            if isinstance(k, str) and k.startswith("/") and v is not None:
                preserved_meta[k] = str(v)
    preserved_meta[VERDICT_METADATA_KEY] = verdict_tag
    preserved_meta[JOB_ID_METADATA_KEY] = signal.job_id
    writer.add_metadata(preserved_meta)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()
