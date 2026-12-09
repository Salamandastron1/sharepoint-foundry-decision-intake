import argparse
from pathlib import Path

from intake_gate.pdf_io import build_text_pdf


def generate_sample_set(output_dir: Path) -> dict[str, Path]:
    """Generate four realistic SOP-QUAL-204 intake PDFs covering every conformance outcome."""
    output_dir.mkdir(parents=True, exist_ok=True)

    conformant_lines = [
        "DOCUMENT HEADER",
        "Form: SOP-QUAL-204 Biologics Sample Intake Record",
        "Submitter: Dr. Marcus Vance, Principal QC Analyst, Harborview Biologics",
        "",
        "SAMPLE & STUDY IDENTIFICATION",
        "Study ID: BIO-7842-BIO-01",
        "Compound: BIO-7842 (Anti-IL23 Monoclonal Antibody, 100 mg/mL)",
        "Lot Number: LOT-2026-8820C",
        "Collection Date: 2026-12-08",
        "Sample Quantity: 8 x 2.0 mL Type I borosilicate glass vials",
        "",
        "STORAGE & CHAIN OF CUSTODY",
        "Target Storage Condition: 2.0 C to 8.0 C",
        "Observed Logger Temperature: 10.8 C peak (calibrated logger ID ELPRO-9104)",
        "Excursion Duration: 38 minutes during airlock staging at Cold Vault B2",
        "Tamper-Evident Seal Status: Intact across all 8 vials",
        "",
        "DEVIATION / OBSERVATION SUMMARY",
        "On 2026-12-08 from 13:10 UTC to 13:48 UTC, pallet staging held Lot LOT-2026-8820C at 10.8 C "
        "peak (2.8 C above the 8.0 C upper limit) for 38 minutes due to airlock interlock reset. "
        "Inspection of 8 retention vials at 3,000 lux Tyndall lighting confirmed clear, colorless "
        "solution with zero visible particulates or opalescence shifts. All 8 vials were quarantined "
        "at 4.4 C in Stability Chamber QC-02 at 13:52 UTC.",
        "",
        "REQUESTED ANALYTICAL TESTING & JUSTIFICATION",
        "1. SEC-HPLC (Method TM-410): Measure High-Molecular-Weight soluble aggregates against <= 1.5% "
        "limit post short-duration thermal excursion.",
        "2. USP <788> Light Obscuration Subvisible Particulates: Confirm >= 10 um and >= 25 um counts "
        "remain within clinical release specifications.",
        "Turnaround Priority: Urgent-GMP (48-hour clinical lot disposition window).",
    ]

    missing_lines = [
        "DOCUMENT HEADER",
        "Form: SOP-QUAL-204 Biologics Sample Intake Record",
        "Submitter: Lab Technician",
        "",
        "SAMPLE & STUDY IDENTIFICATION",
        "Study ID: BIO-7842-BIO-01",
        "Collection Date: 2026-12-08",
        "",
        "DEVIATION / OBSERVATION SUMMARY",
        "Samples transferred from dock to cold room. Seal status: TBD.",
        "",
        "REQUESTED ANALYTICAL TESTING & JUSTIFICATION",
        "Assay: TBD - waiting on supervisor confirmation.",
    ]

    malformed_lines = [
        "DOCUMENT HEADER",
        "Form: SOP-QUAL-204 Biologics Sample Intake Record",
        "Submitter: J. Miller, Associate Scientist",
        "",
        "SAMPLE & STUDY IDENTIFICATION",
        "Study ID: BIO-1009-OLD-01",
        "Lot Number: 9941-BAD",
        "Collection Date: 12/08/2026",
        "",
        "STORAGE & CHAIN OF CUSTODY",
        "Observed Logger Temperature: 52 degrees Fahrenheit",
        "Excursion Duration: a while",
        "Tamper-Evident Seal Status: Intact",
        "",
        "DEVIATION / OBSERVATION SUMMARY",
        "Freezer alarm sounded briefly on 2 vials from closed study BIO-1009-OLD-01.",
        "",
        "REQUESTED ANALYTICAL TESTING & JUSTIFICATION",
        "Run SEC-HPLC purity check (Routine turnaround).",
    ]

    poor_quality_lines = [
        "DOCUMENT HEADER",
        "Form: SOP-QUAL-204 Biologics Sample Intake Record",
        "Submitter: R. Patel, QC Analyst",
        "",
        "SAMPLE & STUDY IDENTIFICATION",
        "Study ID: BIO-7842-BIO-01",
        "Lot Number: LOT-2026-4410B",
        "Collection Date: 2026-12-08",
        "",
        "STORAGE & CHAIN OF CUSTODY",
        "Observed Logger Temperature: 4.0 C",
        "Excursion Duration: 0 minutes",
        "Tamper-Evident Seal Status: Intact",
        "",
        "DEVIATION / OBSERVATION SUMMARY",
        "The liquid inside the vials looked slightly strange on the bench earlier today so we set "
        "them aside just in case.",
        "",
        "REQUESTED ANALYTICAL TESTING & JUSTIFICATION",
        "Please run standard quality checks to make sure the batch is fine before we ship it.",
    ]

    specs = {
        "conformant": ("01_conformant_biologics_intake.pdf", conformant_lines),
        "missing_fields": ("02_missing_fields_intake.pdf", missing_lines),
        "malformed_study": ("03_malformed_ids_and_closed_study.pdf", malformed_lines),
        "poor_quality_vague": ("04_poor_quality_vague_intake.pdf", poor_quality_lines),
    }

    written: dict[str, Path] = {}
    for key, (fname, lines) in specs.items():
        dest = output_dir / fname
        dest.write_bytes(build_text_pdf("SOP-QUAL-204 SAMPLE INTAKE RECORD", lines))
        written[key] = dest
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate sample SOP-QUAL-204 intake PDFs.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("data/sample_pdfs"),
        help="Target directory for generated sample PDF files.",
    )
    args = parser.parse_args()
    paths = generate_sample_set(args.output_dir)
    for key, path in paths.items():
        print(f"{key}: {path}")


if __name__ == "__main__":
    main()
