# SharePoint PDF Intake Conformance Gate (`Microsoft-Decision-1.1`)

Reference starter repository for evaluating Portable Document Format (PDF) documents uploaded to a Microsoft SharePoint Document Library against a Standard Operating Procedure (SOP) and gold-standard reference document using `Microsoft-Decision-1.1` in Microsoft Foundry (`POST <endpoint>/providers/microsoft/v1/systemone`), generating structured error and expansion instructions when a document is rejected, and appending a formatted `APPROVED` or `NOT APPROVED` verdict page back onto the SharePoint PDF.

---

## 1. Architecture Overview

```text
SharePoint Document Library (or Direct Hypertext Transfer Protocol (HTTP) Upload)
  |
  | READ: Microsoft Graph Delta Application Programming Interface (API)
  |       GET /v1.0/drives/{id}/root/delta + Webhook (/v1/webhooks/sharepoint)
  v
+-------------------------------------------------------------------------+
| SQLite Write-Ahead Logging (WAL) Queue + Parallel Worker Pool (c = 8)   |
| Loop Guard: skips files matching processed eTag or /IntakeVerdict    |
+------------------------------------+------------------------------------+
                                     |
                                     v
+-------------------------------------------------------------------------+
| Deterministic PDF Text Read (<20 ms, Zero Upstream Large Language Model)|
| - Verbatim PDF text via pypdf (or base64 page images in assets if scan) |
| - Fast structural check: required SOP sections, ID regex, placeholders  |
| - Optional Unity Catalog Structured Query Language (SQL) lookup         |
+------------------------------------+------------------------------------+
                                     |
                                     v
+-------------------------------------------------------------------------+
| Microsoft-Decision-1.1 (POST <foundry>/providers/microsoft/v1/systemone)|
| - state: {intake_document, reference_lookup, sop_criteria, gold_doc}    |
| - questions (evaluated in ONE parallel pass, ~123 ms, 0 output tokens): |
|     * follows_format   (noul -> p_fmt in [0,1])                         |
|     * sop_rule_<1..M>  (noul -> p_r in [0,1] per SOP requirement)       |
|     * data_usefulness  (score -> E[S] in [0,3] vs gold standard)        |
|     * disposition      (choice -> approved | missing_data |             |
|                                   malformed_data | poor_quality |       |
|                                   uncertain)                            |
+------------------------------------+------------------------------------+
                                     |
             +-----------------------+-----------------------+
             |                                               |
      [APPROVED]                                      [NOT_APPROVED]
             |                                               |
             v                                               v
+-------------------------------+       +----------------------------------------+
| Zero Generative LLM Calls     |       | Conditional Error & Expansion Builder  |
| - Emits AllClearSignal        |       | - Azure OpenAI /openai/v1/responses    |
| - Builds APPROVED Stamp Page  |       |   with strict=true JSON Schema         |
+---------------+---------------+       | - Automatic deterministic SOP fallback |
                |                       | - Builds NOT APPROVED + Fix List Page  |
                +-----------------------+--------------------+-------------------+
                                                             |
                                                             v
+-------------------------------------------------------------------------+
| SharePoint Writeback                                                    |
| - Appends Verdict + Error/Correction Appendix Page onto PDF bytes       |
| - PUT /v1.0/drives/{id}/items/{item_id}/content                         |
| - PATCH /v1.0/drives/{id}/items/{item_id}/listItem/fields               |
| - Records post-write eTag + /IntakeVerdict metadata (zero re-loops)  |
+-------------------------------------------------------------------------+
```

---

## 2. Structuring Requests (`state` + `questions`) for `Microsoft-Decision-1.1`

Unlike generative Large Language Models (LLMs) that take chat `messages` and stream prose tokens, `Microsoft-Decision-1.1` is a non-generative calibrated decision model (`123` milliseconds (`ms`) median latency, `$0.042` United States Dollars (USD) per `1,000,000` input tokens on `GlobalStandard`, `0` output tokens, `32,000`-token context window) [1, 2].

See `build_systemone_request` in `intake_gate/decision_gate.py`. Five engineering rules govern request design:

- Structured JavaScript Object Notation (JSON) `state` instead of flat text concatenation
  - Place `intake_document` (verbatim PDF text + deterministic precheck findings), `reference_lookup` (ground-truth study/protocol rows), `sop_conformance_criteria`, and `gold_standard_reference` under separate JSON keys so the model cleanly separates submission content from normative rules.
- Zero generative LLM before `Microsoft-Decision-1.1`
  - By the Data Processing Inequality ($I(Y; f_{\text{LLM}}(X)) \le I(Y; X)$) [3], an upstream LLM cannot add conformance truth not already in the PDF or reference tables; generative extractors silently normalize bad dates/units or infer omitted values, masking defects before `Microsoft-Decision-1.1` sees them.
- Per-rule `noul` questions with explicit `true` and `false` criteria
  - All entries in `questions` run in one parallel forward pass with zero output tokens [1, 2].
  - Asking one `noul` question per SOP rule (`sop_204_r1_identifiers`, `sop_204_r2_cold_chain`, etc.) returns an independent calibrated probability $p_r \in [0, 1]$ per clause so failed rule IDs (`p_r < 0.90`) deterministically pinpoint which SOP sections failed.
- Ordered `score` rubric (`0..3`) anchored to the gold standard
  - Order `criteria` from lowest (`Level 0 - Unusable`) to highest (`Level 3 - Gold Standard`) [1].
  - The model returns level probabilities $[p_0, p_1, p_2, p_3]$ and expected value $E[S] = \sum_{i=0}^{3} i \cdot p_i$.
- Abstention option (`uncertain`) in `choice` and Bayes-optimal thresholds
  - Include `"uncertain"` alongside `"approved"`, `"missing_data"`, `"malformed_data"`, and `"poor_quality"` so ambiguous submissions split confidence instead of forcing a false approval [1].
  - Under Reinforcement Learning for Calibrated Decisions (RLCD), set $\tau_{\text{approve}} = \frac{c_{\text{FP}}}{c_{\text{FP}} + c_{\text{FN}}}$ [4], where $c_{\text{FP}}$ is the cost of approving defective data and $c_{\text{FN}}$ is the cost of requesting user clarification ($19:1 \implies \tau_{\text{approve}} = 0.95$).

### Example `/providers/microsoft/v1/systemone` Wire Request

```json
{
  "model": "microsoft-decision-1-1",
  "state": {
    "intake_document": {
      "filename": "04_poor_quality_vague_intake.pdf",
      "raw_text": "DOCUMENT HEADER ... The liquid inside the vials looked slightly strange ...",
      "deterministic_precheck": { "passed": true, "issues": [] }
    },
    "reference_lookup": {
      "source": "azure_databricks_unity_catalog",
      "study_record": { "study_id": "BIO-7842-BIO-01", "status": "ACTIVE" }
    },
    "sop_conformance_criteria": { "sop_id": "SOP-QUAL-204", "rules": [ "..." ] },
    "gold_standard_reference": "DOCUMENT HEADER\nForm: SOP-QUAL-204 ..."
  },
  "questions": {
    "follows_format": {
      "type": "noul",
      "instructions": "Does intake_document follow all structural sections, ID patterns, and unit rules?",
      "criteria": { "true": "...", "false": "..." }
    },
    "sop_204_r3_observation_specificity": {
      "type": "noul",
      "instructions": "Evaluate Section 4.3: concrete physical observations, UTC timeline, vial count, containment.",
      "criteria": { "true": "...", "false": "..." }
    },
    "data_usefulness": {
      "type": "score",
      "instructions": "Rate operational usefulness compared against gold_standard_reference.",
      "criteria": [
        "Level 0 - Unusable",
        "Level 1 - Deficient",
        "Level 2 - Acceptable",
        "Level 3 - Gold Standard"
      ]
    },
    "disposition": {
      "type": "choice",
      "instructions": "Select primary conformance disposition.",
      "criteria": {
        "approved": "...",
        "missing_data": "...",
        "malformed_data": "...",
        "poor_quality": "...",
        "uncertain": "..."
      }
    }
  }
}
```

---

## 3. Design FAQ: Direct Unstructured PDF Upload and Managed Retries

### Do we need PDF parsing, or can we upload raw PDFs directly as unstructured data?

Whether raw `.pdf` bytes can be uploaded without client-side PDF extraction depends on which Foundry endpoint receives the file and whether the output must be appended onto the PDF binary:

| Target Endpoint / Layer | Accepts Raw `.pdf` Bytes Directly? | How It Works | Engineering Trade-Off |
| --- | --- | --- | --- |
| `Microsoft-Decision-1.1` (`/providers/microsoft/v1/systemone`) | No (`state` takes text/JSON; `assets` takes Portable Network Graphics (PNG) or Joint Photographic Experts Group (JPEG) images) [1] | Lightweight `pypdf` text read (`<15 ms`) or page-to-PNG rendering for image scans | Fastest (`123 ms`), lowest cost (`$0.042/1,000,000` input tokens, `$0` output), calibrated `noul`/`score`/`choice` probabilities |
| Azure OpenAI Responses API (`/openai/v1/responses`) | Yes (`input_file` via Files API `file_id` or base64 PDF) [5] | Server-side PDF text + page image extraction inside Azure OpenAI | Zero read-side PDF code, at `15x-30x` higher latency, `50x+` higher token cost, and uncalibrated confidence |
| Foundry IQ / Azure Content Understanding / Databricks `ai_parse_document` | Yes (native `.pdf` binary and SharePoint connectors) [6, 7, 8] | Managed Optical Character Recognition (OCR) + layout Markdown extraction | Ideal upstream pre-processor for complex scanned multi-column PDFs before calling `Microsoft-Decision-1.1` |
| SharePoint PDF Verdict Stamping (Writeback) | Requires PDF page merge (`pypdf.PdfWriter`) | Appends the `APPROVED` / `NOT APPROVED` review page onto original PDF bytes | Only skipped if verdicts are written strictly to SharePoint list columns (`ApprovalStatus`, `ValidationSummary`) rather than inside the PDF |

### Does Foundry handle retries on pushed data, or do we need a service?

- Transient HTTP retries are built into Foundry client Software Development Kits (SDKs)
  - `typesafe-sdk` (`TypeSafeClient`), `openai`, and `intake_gate/decision_gate.py` automatically retry transient `429 Too Many Requests` (honoring `Retry-After`) and `5xx` errors while the caller is active [1].
- Durable SharePoint triggers, crash recovery, and writeback live outside the stateless model endpoint
  - `/providers/microsoft/v1/systemone` is a synchronous inference endpoint, not a durable queue. Two production hosting patterns cover durable retries:
    - Managed Zero-Queue Workflow (Azure Logic Apps Standard / Power Automate): SharePoint `When a file is created or modified` trigger -> `Get file content` -> HTTP action calling Foundry (with native Logic Apps exponential retry policy and step checkpointing) -> SharePoint `Update file properties` [9]. Zero queue database to operate when updating SharePoint metadata columns.
    - Containerized Worker Service (This Repo -> Azure Container Apps + Azure Service Bus): Needed when running parallel batch throughput, physical PDF verdict-page stamping (`pypdf`), and stateful `eTag` loop prevention.

---

## 4. SharePoint <-> Microsoft Foundry Read/Write Connectors

Implemented in `intake_gate/sharepoint.py` (`GraphSharePointConnector` and `LocalSharePointMirror`):

- Least-privilege Microsoft Entra ID Role-Based Access Control (RBAC) (`Sites.Selected`)
  - Consent `Sites.Selected` on the Entra application registration instead of tenant-wide `Sites.ReadWrite.All`, then grant `write` access to the single target SharePoint site via `POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions` [10].
- Incremental SharePoint read (`GET /v1.0/drives/{drive_id}/root/delta`)
  - Follows `@odata.nextLink` pages and persists `@odata.deltaLink` in SQLite so each poll reads only newly added or modified `.pdf` items [11].
  - `POST /v1/webhooks/sharepoint` echoes `?validationToken=` as `text/plain` during Graph webhook registration and verifies `clientState` before waking the delta poller [12].
- SharePoint writeback with dual loop-prevention guards
  - Appending the verdict page in place (`PUT /v1.0/drives/{drive_id}/items/{item_id}/content`) increments the file's `eTag`, causing SharePoint `/delta` to emit that item on the next poll.
  - Dual guards prevent infinite re-processing:
    - Post-write `eTag` ledger: records the new `eTag` returned by `PUT .../content` in `processed_sharepoint_items` so the next delta poll skips the item without downloading bytes.
    - Embedded PDF metadata tag: writes `/IntakeVerdict` (`APPROVED` or `NOT_APPROVED`) and `/IntakeJobId` into the PDF dictionary (`intake_gate/pdf_io.py`) so even a cold start with an empty database skips already-stamped documents.

---

## 5. Ideal End-State Architecture: Azure Databricks Unity Catalog + Foundry IQ

- Streaming SharePoint ingest into Unity Catalog
  - Use Azure Databricks Lakeflow's native SharePoint connector (`STREAM read_files("https://<tenant>.sharepoint.com/...", format => "binaryFile", databricks.connection => "sp_conn", pathGlobFilter => "*.pdf")` + `ai_parse_document`) into a Bronze Delta table [8].
- Live Unity Catalog ground-truth verification (`intake_gate/databricks_ref.py`)
  - Query master study/protocol/lot tables via the Databricks SQL Statement Execution API (`POST https://<workspace>/api/2.0/sql/statements` with parameterized `:study_id` bindings) [13] and pass the returned row in `Microsoft-Decision-1.1` `state.reference_lookup`.
- Enterprise SOP and gold-standard retrieval via Foundry IQ
  - Mirror Unity Catalog Delta tables zero-Extract-Transform-Load (ETL) into Microsoft Fabric OneLake [14] and query SharePoint + OneLake knowledge sources through Foundry IQ (`POST {search}/knowledgebases('{kb}')/retrieve?api-version=2026-10-01` with `alwaysQuerySource: true`, Open Data Protocol (OData) `filterAddOn`, and `x-ms-query-source-authorization` Access Control List (ACL) trimming) [6].

---

## 6. Quickstart

```bash
# 1. Create a Python 3.13 virtual environment and install dependencies
uv venv --python 3.13 .venv
uv pip install --python .venv -e . pytest ruff

# 2. Run linter and full test suite (45 table-driven and end-to-end tests)
.venv/bin/ruff check .        # Windows: .\.venv\Scripts\ruff.exe check .
.venv/bin/pytest              # Windows: .\.venv\Scripts\pytest.exe

# 3. Run the self-contained end-to-end TCP demo (starts Uvicorn, polls 4 PDFs, appends verdicts)
.venv/bin/python scripts/run_demo.py

# 4. Or run against live Microsoft Foundry + SharePoint after configuring .env
.venv/bin/uvicorn intake_gate.api:create_app --factory --port 8080
curl -X POST "http://127.0.0.1:8080/v1/poll/run?wait=true"
curl "http://127.0.0.1:8080/v1/signals/all-clear"
curl "http://127.0.0.1:8080/v1/signals/not-approved"
```

### HTTP API Surface

| Method & Path | Purpose |
| --- | --- |
| `GET /healthz` | Readiness and active SOP identifier/version |
| `POST /v1/intakes?wait=false` | Upload a single PDF (`202 Accepted` queued job, or `200 OK` inline with `?wait=true`) |
| `POST /v1/intakes/batch` | Upload multiple PDFs for parallel evaluation across the worker pool |
| `POST /v1/poll/run?wait=false` | Poll SharePoint (`graph` or `local` mode), evaluate new PDFs, and write back stamped PDFs |
| `POST /v1/webhooks/sharepoint` | Microsoft Graph webhook validation handshake (`?validationToken=`) + delta poll trigger |
| `GET /v1/jobs/{job_id}` | Job status, calibrated `Microsoft-Decision-1.1` probabilities, and signal JSON |
| `GET /v1/jobs/{job_id}/pdf` | Download the PDF with the appended `APPROVED` or `NOT APPROVED` + corrections page |
| `GET /v1/batches/{batch_id}` | Parallel batch completion and approved/rejected counts |
| `GET /v1/signals/all-clear` | Approved intakes routed to All Clear |
| `GET /v1/signals/not-approved` | Non-approved intakes with itemized `errors[]` and `correction_and_expansion_requests[]` |

---

## 7. Sources (Modern Language Association (MLA) Format)

1. Microsoft Learn. "Deploy and Use Microsoft-Decision-1.1 in Microsoft Foundry." Microsoft Foundry Documentation, Microsoft, 8 Dec. 2026, https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision.
2. JorgeGX. "Designing Systems with Microsoft Decision 1.1 in Microsoft Foundry." Microsoft Tech Community - Azure AI Foundry Blog, Microsoft, 26 Nov. 2026, https://techcommunity.microsoft.com/blog/azure-ai-foundry-blog/designing-systems-with-microsoft-decision-1-1-in-microsoft-foundry/4570228.
3. Cover, Thomas M., and Joy A. Thomas. "Elements of Information Theory." 2nd ed., Wiley-Interscience, 2005, sec. 2.8, https://doi.org/10.1002/047174882X.
4. Chow, C. K. "On Optimum Recognition Error and Reject Tradeoff." IEEE Transactions on Information Theory, vol. 16, no. 1, Jan. 1970, pp. 41-46, https://ieeexplore.ieee.org/abstract/document/1054406.
5. Microsoft Learn. "How to Use Structured Outputs with Azure OpenAI in Microsoft Foundry Models." Microsoft Foundry Documentation, Microsoft, 24 Aug. 2026, https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/structured-outputs.
6. Microsoft Learn. "What Is Foundry IQ?" Microsoft Foundry Documentation, Microsoft, 17 Nov. 2026, https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/what-is-foundry-iq.
7. Microsoft Learn. "What Is Azure Content Understanding in Foundry Tools?" Microsoft Foundry Documentation, Microsoft, 29 Oct. 2026, https://learn.microsoft.com/en-us/azure/ai-services/content-understanding/overview.
8. Microsoft Learn. "Ingest Files from SharePoint - Azure Databricks." Azure Databricks Documentation, Microsoft, 12 Nov. 2026, https://learn.microsoft.com/en-us/azure/databricks/ingestion/sharepoint.
9. Microsoft Learn. "Automate Microsoft Foundry Agents with Workflows - Azure Logic Apps." Microsoft Learn, Microsoft, 14 Aug. 2026, https://learn.microsoft.com/en-us/azure/logic-apps/automate-foundry-agents-with-workflows.
10. Microsoft Learn. "Overview of Selected Permissions in OneDrive and SharePoint." Microsoft Graph Documentation, Microsoft, 7 Nov. 2024, https://learn.microsoft.com/en-us/graph/permissions-selected-overview.
11. Microsoft Learn. "driveItem: delta - Microsoft Graph v1.0." Microsoft Graph REST API Reference, Microsoft, 5 July 2023, https://learn.microsoft.com/en-us/graph/api/driveitem-delta?view=graph-rest-1.0.
12. Microsoft Learn. "Respond to File and Container Changes with Webhooks." SharePoint Embedded Documentation, Microsoft, 15 July 2026, https://learn.microsoft.com/en-us/sharepoint/dev/embedded/build/respond-to-changes-webhooks.
13. Microsoft Learn. "Statement Execution API: Run SQL on Warehouses - Azure Databricks." Azure Databricks Documentation, Microsoft, 8 Dec. 2026, https://learn.microsoft.com/en-us/azure/databricks/dev-tools/sql-execution-tutorial.
14. Microsoft Learn. "Publish a Unity Catalog Catalog to Microsoft Fabric - Azure Databricks." Azure Databricks Documentation, Microsoft, 9 Oct. 2026, https://learn.microsoft.com/en-us/azure/databricks/partners/bi/fabric-publish.
