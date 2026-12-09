# Intake Gate Specification (`spec.md`)

`intake-gate` reads Portable Document Format (PDF) intake documents from a Microsoft SharePoint Document Library (or direct Hypertext Transfer Protocol (HTTP) upload), evaluates structural format conformance and semantic data usefulness against a Standard Operating Procedure (SOP) and gold-standard reference document using `Microsoft-Decision-1.1` in Microsoft Foundry, generates actionable error and expansion instructions when a document is not approved, and writes the verdict back onto the SharePoint document without infinite re-ingestion loops.

1. **Direct raw PDF ingestion without an upstream Large Language Model (LLM).**
   A PDF submission is parsed deterministically (`intake_gate/pdf_io.py`) into verbatim page text, page count, character count, and detected study/protocol identifiers. No generative LLM transforms or normalizes the text prior to `Microsoft-Decision-1.1` evaluation, preserving raw formatting defects. When a PDF contains zero extractable characters (an image-only scan), pages are rendered to Portable Network Graphics (PNG) images and passed via `Microsoft-Decision-1.1` `assets`.

2. **Structured `Microsoft-Decision-1.1` request construction (`/providers/microsoft/v1/systemone`).**
   Each evaluation sends one `POST <foundry_endpoint>/providers/microsoft/v1/systemone` request containing `model` (deployment name), structured JavaScript Object Notation (JSON) `state` (`intake_document`, `sop_conformance_criteria`, `gold_standard_reference`, and optional `reference_lookup` facts from Azure Databricks Unity Catalog), optional `assets` (`image:<name>`), and a typed `questions` map combining:
   - `follows_format` (`noul` with explicit `true` and `false` criteria)
   - One `noul` question per mandatory SOP rule (`rule_<id>`)
   - `data_usefulness` (`score` with four ordered rubric levels from `0` unusable to `3` gold-standard conformance)
   - `disposition` (`choice` over `approved`, `missing_data`, `malformed_data`, `poor_quality`, and `uncertain`)
   Requests exceeding `Microsoft-Decision-1.1`'s `32,000`-token context budget fail fast with structured error code `decision_context_exceeded` before calling the network.

3. **Calibrated decision output verification and gating algebra.**
   Every asked question in `answers` must match its requested primitive (`noul`, `score`, `choice`) with probabilities in `[0.0, 1.0]`; invalid shapes return structured error `decision_response_invalid`. A submission is marked `APPROVED` if and only if deterministic pre-checks report zero hard violations, `follows_format >= tau_approve`, every SOP rule `noul` probability `>= tau_approve`, `data_usefulness` expected score `E[S] >= tau_score`, and `disposition.choice == "approved"`. Otherwise the submission is marked `NOT_APPROVED` with all triggered defect categories (`missing_data`, `malformed_data`, `poor_quality`) and failed SOP rule keys sorted by ascending probability.

4. **Conditional remediation authoring (`0` LLM calls on `APPROVED`).**
   Approved documents bypass generative remediation completely and emit an `AllClearSignal`. Non-approved documents invoke the remediation builder (`intake_gate/remediation.py`), which calls Azure OpenAI Responses Application Programming Interface (API) (`POST /openai/v1/responses`) with Grammar-Constrained Structured Outputs (`text.format.type = "json_schema"`, `strict = true`) to generate field-level `errors[]` and concrete `correction_and_expansion_requests[]` grounded in the failed SOP rules and gold-standard exemplar. When no OpenAI endpoint is configured or the LLM call fails, deterministic SOP rule remediation templates produce a valid `NotApprovedSignal` so user feedback is never lost.

5. **Appended verdict page on the SharePoint PDF.**
   Every evaluated PDF receives an appended summary page (`CONFORMANCE VERDICT: APPROVED` or `CONFORMANCE VERDICT: NOT APPROVED - CORRECTIONS REQUIRED`) containing the evaluation timestamp, job identifier, calibrated `Microsoft-Decision-1.1` scores, and - when `NOT_APPROVED` - the itemized errors and required corrections/expansions. The output PDF embeds custom metadata key `IntakeVerdict` (`APPROVED` or `NOT_APPROVED`) and `IntakeJobId`.

6. **SharePoint Graph read/write and infinite-loop prevention.**
   In `graph` mode (`intake_gate/sharepoint.py`), the connector reads incremental changes via `GET /v1.0/drives/{drive_id}/root/delta` (persisting `@odata.deltaLink`), downloads `.pdf` content via `GET /v1.0/drives/{drive_id}/items/{item_id}/content`, writes the stamped PDF back via `PUT .../content` (or into `Approved/` and `NotApproved/` subfolders when `write_mode="subfolder"`), and patches SharePoint list item columns (`ApprovalStatus`, `UsefulnessScore`, `ValidationJobId`, `ValidationSummary`) via `PATCH .../listItem/fields`. Recording the post-write `eTag` returned by `PUT .../content` AND checking embedded `IntakeVerdict` PDF metadata guarantees a subsequent delta poll skips already-stamped documents (`0` duplicate evaluations). `local` mode implements the identical contract against a local directory.

7. **SharePoint webhook handshake and push triggers.**
   `POST /v1/webhooks/sharepoint?validationToken=<token>` echoes `<token>` as `text/plain` (`200 OK`) for Microsoft Graph subscription creation and validates `clientState` on change notifications before scheduling a delta poll.

8. **Optional Azure Databricks Unity Catalog reference verification.**
   When configured (`intake_gate/databricks_ref.py`), detected identifiers (such as `study_id` or `batch_id`) are queried via parameterized SQL against `POST https://<databricks_host>/api/2.0/sql/statements` (or the local reference fixture) and included in `state.reference_lookup` so `Microsoft-Decision-1.1` catches cross-system inconsistencies (for example, inactive studies or out-of-range protocol dosages).

9. **Durable parallel job queue and rate-limit recovery.**
   Single (`POST /v1/intakes`) and batch (`POST /v1/intakes/batch`) submissions persist in SQLite Write-Ahead Logging (WAL) storage and execute concurrently across a bounded worker pool (`MAX_CONCURRENT_JOBS`). Upstream `429 Too Many Requests` responses honor `Retry-After` backoff; terminal upstream failures (`400`, `401`, `403`, `404`, `500`) return structured error dictionaries (`{"error": ..., "code": ..., "status": ...}`) and mark the job `failed` without crashing workers.

10. **Downstream All Clear and Not Approved signal endpoints.**
    `GET /v1/signals/all-clear` returns approved intake signals ready for downstream consumption, and `GET /v1/signals/not-approved` returns rejected signals alongside their itemized error and data-expansion requests.
