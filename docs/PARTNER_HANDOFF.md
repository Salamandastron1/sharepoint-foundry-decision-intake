# Partner Engineering Handoff: SharePoint PDF Intake Conformance Gate

Repository: https://github.com/Salamandastron1/sharepoint-foundry-decision-intake

This document captures the architectural decisions, verified benchmark/pricing parameters, wire contracts, pitfalls, and Azure/SharePoint/Databricks setup steps needed to take the starter codebase into a live customer tenant.

---

## 1. Architecture Summary & Core Learnings

### Problem & Target Outcome
1. Ingest user-submitted Portable Document Format (PDF) intake documents from a Microsoft SharePoint Document Library (via incremental polling or push).
2. Evaluate whether each document follows a specified structural format and contains operationally useful data against a Standard Operating Procedure (SOP) and gold-standard exemplar.
3. If conformant (`APPROVED`): emit an `ALL_CLEAR` signal (`0` generative Large Language Model (LLM) calls) and append a `CONFORMANCE VERDICT: APPROVED` page onto the SharePoint PDF.
4. If non-conformant (`NOT_APPROVED` due to missing fields, malformed syntax/units, or vague/low-quality prose): generate itemized `errors[]` and `correction_and_expansion_requests[]` and append a `CONFORMANCE VERDICT: NOT APPROVED - CORRECTIONS REQUIRED` page onto the SharePoint PDF.

### Key Architectural Decisions & Scientific Rationale

| Decision | Choice Made | Empirical & Mathematical Basis |
| --- | --- | --- |
| **Primary Conformance Gate** | `Microsoft-Decision-1.1` (`POST <foundry>/providers/microsoft/v1/systemone`) | Non-generative Mixture-of-Experts model (post-trained Gemma 4 26B A4B) trained with Reinforcement Learning for Calibrated Decisions (RLCD): `123` milliseconds (`ms`) median latency, `$0.042` United States Dollars (USD) / `1,000,000` input tokens (`GlobalStandard`), `$0.046` USD (`DataZoneStandard` US), `0` output tokens, `32,000`-token context window, `1.3%` flip rate across prompt perturbations (`0%` on option reordering) [1, 2, 3]. |
| **Error & Expansion Authoring** | Conditional Azure OpenAI (`/openai/v1/responses`, `strict: true` JavaScript Object Notation (JSON) Schema) **only** on `NOT_APPROVED` items (+ deterministic SOP fallback) | `Microsoft-Decision-1.1` emits zero output tokens and cannot author free-text remediation prose [1]. Grammar-constrained decoding masks invalid schema tokens to $-\infty$, guaranteeing $P(\text{valid JSON}) = 1.0$ [4, 5], while clean submissions pay `$0` in generative LLM latency/cost. |
| **No Upstream LLM Before Decision Model** | Verbatim `pypdf` raw text extraction (`<15 ms`) + base64 Portable Network Graphics (PNG) `assets` for textless scans | By the Data Processing Inequality ($I(Y; f_{\text{LLM}}(X)) \le I(Y; X)$) [6], an upstream generative extractor cannot add ground-truth conformance signal and silently normalizes malformed dates/units or imputes missing values, masking defects before `Microsoft-Decision-1.1` evaluates them. |
| **Full SOP + Gold Standard Injection vs. Chunk RAG** | Pass $100\%$ of governing SOP rules + gold standard in `state` (`<= 24,000` tokens); use deterministic Open Data Protocol (OData) `filterAddOn` in Foundry IQ at enterprise scale | Naive top-$k$ Retrieval-Augmented Generation (RAG) with per-rule recall $r < 1$ across $M$ mandatory SOP clauses yields conjunctive recall $r^M$ ($0.95^{15} = 0.463$), causing silent false approvals [7]. |
| **SharePoint Writeback Loop Prevention** | Dual guard: SQLite/state post-`PUT` `eTag` ledger + embedded `/IntakeVerdict` PDF metadata dictionary key | Appending a page via `PUT /v1.0/drives/{id}/items/{item_id}/content` mutates the file and increments its SharePoint `eTag`, causing `GET .../root/delta` to re-emit the item on the next poll [8]. Dual guards guarantee `0` infinite re-evaluation loops even across cold restarts. |
| **Semantic Model Integration** | Inject 1-hop target subgraph (`800-2,500` tokens) from Azure Databricks Unity Catalog Metric Views / `INFORMATION_SCHEMA` or Microsoft Fabric IQ Ontology | Conditioning on formal column constraints, units, and metric dependencies reduces conditional entropy $H(Y \mid X, M) \le H(Y \mid X)$ [6] and enforces relational join/measure completeness $\pi_{\text{FK}}(\{r\}) \subseteq \pi_{\text{PK}}(D)$ [9, 10, 11]. |

---

## 2. Reference Data: `Microsoft-Decision-1.1` Specifications & Primitives

### Deployment & Cost Parameters

| Parameter | Value | Source / Operational Note |
| --- | --- | --- |
| **Model Catalog ID** | `Microsoft-Decision-1.1` (version `1`, format `Microsoft`) | Generally available in Microsoft Foundry [1] |
| **REST Endpoint** | `POST <foundry-endpoint>/providers/microsoft/v1/systemone` | Request `model` = deployment name; response `model` = underlying model [1] |
| **Authentication** | `Authorization: Bearer <token>` (`https://cognitiveservices.azure.com/.default`) or `api-key` | Reuse `DefaultAzureCredential` + HTTP keep-alive connection pool [1] |
| **Preferred US Regions** | `westus`, `southcentralus`, `centralus` (`DataZoneStandard` or `GlobalStandard`) | Co-locate worker compute in the same region to avoid wide-area routing latency [1] |
| **Europe / APAC Regions** | `swedencentral`, `spaincentral`, `australiaeast` | `DataZoneStandard` keeps inference inside the regional data zone [1] |
| **Context Limit** | `32,000` input tokens (`0` output tokens) | Enforced pre-flight in `intake_gate/decision_gate.py` (`MAX_CONTEXT_TOKENS`) [2] |
| **Input Token Pricing** | `$0.042 / 1M` (`GlobalStandard`), `$0.046 / 1M` (US Data Zone), `$0.050 / 1M` (EU/APAC) | `20,000`-token SOP + PDF request costs `$0.00084` (`GlobalStandard`); output tokens are free [3] |
| **Median Latency** | `123 ms` (`Artificial Analysis Decision Index` score `68` / `78.8` internal mean) | Evaluates all questions in `questions` in one parallel forward pass [2, 3] |

### Composable Question Primitives Used in `intake_gate/decision_gate.py`

| Question Key in Code | Primitive | Input `criteria` Shape | Output Shape | Gate Condition for `APPROVED` |
| --- | --- | --- | --- | --- |
| `follows_format` | `noul` | `{"true": "...", "false": "..."}` | `{"type": "noul", "noul": p}` | $p \ge \tau_{\text{approve}}$ (default `0.90`) |
| `sop_204_r1..rM` (1 per SOP rule) | `noul` | `{"true": rule.true_criteria, "false": rule.false_criteria}` | `{"type": "noul", "noul": p_r}` | $\min_r p_r \ge \tau_{\text{approve}}$ |
| `data_usefulness` | `score` | Ordered 4-level list (`Level 0` .. `Level 3`) | `{"type": "score", "score": E[S], "probabilities": [p_0..p_3]}` | $E[S] = \sum_{i=0}^{3} i \cdot p_i \ge \tau_{\text{score}}$ (default `2.0`) |
| `disposition` | `choice` | `{"approved": ..., "missing_data": ..., "malformed_data": ..., "poor_quality": ..., "uncertain": ...}` | `{"type": "choice", "choice": key, "probabilities": {...}}` | `choice == "approved"` and deterministic precheck `passed == True` |

#### Threshold Calibration Formula
Given false-approval cost $c_{\text{FP}}$ (bad data entering All Clear) and false-rejection cost $c_{\text{FN}}$ (asking submitter to clarify), set the Bayes-optimal approval threshold (Chow, 1970) [12]:

$$\tau_{\text{approve}} = \frac{c_{\text{FP}}}{c_{\text{FP}} + c_{\text{FN}}}$$

Validate empirical calibration across $B$ probability bins on 30-50 labeled customer PDFs using Expected Calibration Error (ECE) (Guo et al., 2017) [13]:

$$\text{ECE} = \sum_{m=1}^{B} \frac{|B_m|}{N} \left| \text{acc}(B_m) - \text{conf}(B_m) \right|$$

---

## 3. Deliverables Matrix: Proven vs. Unverified

| Component | File(s) | Current Status | Verification Evidence |
| --- | --- | --- | --- |
| **Contracts & Strict JSON Schema** | `intake_gate/contracts.py`, `data/sop_qual_204.json` | Complete | Verified in `tests/test_contracts.py` |
| **Raw PDF Reader + Verdict Page Stamper** | `intake_gate/pdf_io.py`, `scripts/generate_sample_pdfs.py` | Complete | Verified in `tests/test_pdf_io.py` (corrupt/empty PDFs, metadata tags, 2-page append) |
| **`Microsoft-Decision-1.1` `/systemone` Client** | `intake_gate/decision_gate.py`, `intake_gate/auth.py` | Complete (stand-in verified; live tenant unverified) | Verified in `tests/test_decision_gate.py` (`200`, `400`, `401`, `403`, `404`, `429`, `500`, `32k` guard) |
| **Conditional Remediation Generator** | `intake_gate/remediation.py` | Complete (stand-in + fallback verified) | Verified `0` OpenAI calls on `APPROVED` and automatic deterministic fallback on `500` in `tests/test_remediation_and_sharepoint.py` |
| **SharePoint Graph `/delta` + Local Mirror** | `intake_gate/sharepoint.py` | Complete (stand-in + local mirror verified; live tenant unverified) | Verified delta cursor, `PUT` content writeback, `PATCH` list fields, and `0` duplicate re-polls |
| **Databricks Unity Catalog SQL Client** | `intake_gate/databricks_ref.py` | Complete (stand-in + fixture verified; live warehouse unverified) | Verified parameterized `POST /api/2.0/sql/statements` + HTTP error codes |
| **SQLite WAL Parallel Queue + FastAPI** | `intake_gate/queue_runner.py`, `intake_gate/api.py`, `scripts/run_demo.py` | Complete | `45 passed` in `pytest` + live TCP `uvicorn` run (`scripts/run_demo.py`) |

---

## 4. Constraints, Risks & Mitigations

- **Constraint 1: Stateless Model Endpoint vs. Durable Orchestration**
  - `/providers/microsoft/v1/systemone` does not queue or retry dropped SharePoint events. Keep `intake-gate` deployed on Azure Container Apps (backed by Azure Service Bus in multi-replica production) or trigger it from Azure Logic Apps Standard.
- **Constraint 2: SharePoint File Locking & Co-Authoring Conflicts (`409` / `423`)**
  - If a human has a PDF open in SharePoint when `PUT .../content` writes the appended verdict page, Graph can return `423 Locked`. Mitigation: set `SHAREPOINT_WRITE_MODE=subfolder` so stamped PDFs write cleanly to `Approved/` and `NotApproved/` subfolders without mutating the source file in place, or retry `423` with backoff.
- **Constraint 3: Scanned Image-Only PDFs**
  - `intake_gate/pdf_io.py` extracts embedded page images when `char_count == 0`, or pair with Azure Content Understanding / Databricks `ai_parse_document` upstream for dense multi-page scanned tables [14, 15].
- **Constraint 4: Regulated / Clinical Decision Boundary**
  - Per Microsoft Foundry Responsible AI guidance, `Microsoft-Decision-1.1` must not act as sole automated decision-maker on patient-level clinical outcomes without human review [1]. Route `"uncertain"` dispositions and low-margin decisions ($\Delta p < 0.15$) to a human steward queue.

---

## 5. Step-by-Step Live Provisioning Runbook (Next Actions)

### Step 1: Provision `Microsoft-Decision-1.1` in Microsoft Foundry
Create the Foundry resource in `westus`, `southcentralus`, or `centralus` and deploy `Microsoft-Decision-1.1` plus a lightweight remediation model (`gpt-5.4-mini`) [1]:

```bash
az cognitiveservices account deployment create \
  --name <FOUNDRY_ACCOUNT_NAME> \
  --resource-group <RESOURCE_GROUP> \
  --deployment-name microsoft-decision-1-1 \
  --model-name "Microsoft-Decision-1.1" \
  --model-format Microsoft \
  --model-version "1" \
  --sku-name DataZoneStandard \
  --sku-capacity 1
```

Assign **Cognitive Services User** on the Foundry resource to the service's Managed Identity (or developer Entra principal for testing).

### Step 2: Configure Least-Privilege SharePoint Access (`Sites.Selected`)
1. Register an Entra application and grant Microsoft Graph application permission `Sites.Selected` (admin consent) - avoid tenant-wide `Sites.ReadWrite.All` [16].
2. Grant `write` role on the single target SharePoint site collection (run once by a site admin):

```http
POST https://graph.microsoft.com/v1.0/sites/{site-id}/permissions
Content-Type: application/json

{
  "roles": ["write"],
  "grantedToIdentities": [
    {
      "application": {
        "id": "<INTAKE_GATE_APP_CLIENT_ID>",
        "displayName": "intake-gate-worker"
      }
    }
  ]
}
```

3. Add four optional metadata columns on the target SharePoint Document Library so users can sort/filter without opening every PDF:
   - `ApprovalStatus` (Single line of text / Choice: `Approved`, `Not Approved`)
   - `UsefulnessScore` (Number)
   - `ValidationJobId` (Single line of text)
   - `ValidationSummary` (Multiple lines of text)
4. Retrieve `SHAREPOINT_DRIVE_ID` via `GET https://graph.microsoft.com/v1.0/sites/{site-id}/drives`.

### Step 3: Replace Synthetic SOP Profile & Calibrate Thresholds
1. Replace `data/sop_qual_204.json` with the real SOP clauses (`rules[]`), field regexes (`field_patterns`), and anonymized `gold_standard_reference`.
2. Copy `.env.example` to `.env`, set `SHAREPOINT_MODE=graph`, `FOUNDRY_ENDPOINT`, `DECISION_DEPLOYMENT`, and `SHAREPOINT_DRIVE_ID`.
3. Run 30-50 historical intakes (known good, missing fields, malformed units, vague prose) and tune `DECISION_APPROVE_THRESHOLD` and `DECISION_USEFULNESS_MIN_SCORE`.

### Step 4: Phase 2 - Wire Azure Databricks Unity Catalog & Semantic Model
1. Set `DATABRICKS_HOST`, `DATABRICKS_WAREHOUSE_ID`, `DATABRICKS_CATALOG`, and `DATABRICKS_SCHEMA` in `.env` (`intake_gate/databricks_ref.py` already executes parameterized SQL against `POST /api/2.0/sql/statements`) [17].
2. Export the 1-hop target intake schema + Unity Catalog Metric View definitions (`INFORMATION_SCHEMA.COLUMNS` comments + measure input requirements) into `state` so `Microsoft-Decision-1.1` validates foreign keys and KPI completeness [10].
3. When moving ingestion fully inside Databricks, stream SharePoint PDFs directly into Unity Catalog via Lakeflow (`STREAM read_files(..., databricks.connection => 'sp_conn', pathGlobFilter => '*.pdf')` + `ai_parse_document`) [15] and mirror reference/SOP tables to Microsoft Fabric OneLake + **Foundry IQ** (`2026-10-01` `/retrieve`) [11, 18].

---

## 6. Success Metrics for Pilot Sign-Off

| Metric | Target | How to Measure |
| --- | --- | --- |
| **False-Approval Escape Rate** | `< 1.0%` at $\tau_{\text{approve}} \ge 0.90$ | Audit against human QA adjudications on a 50-document holdout set |
| **Gate Latency (Approved Path)** | `< 500 ms` P50 (`~123 ms` model + network/PDF stamp) | Recorded `latency_ms` in `DecisionEvaluation` |
| **Generative LLM Bypass Rate** | `100%` of `APPROVED` documents | Zero `/openai/v1/responses` calls when `approved == True` |
| **Duplicate Re-Poll Rate** | `0%` after SharePoint PDF writeback | `skipped_already_processed` counter on subsequent `/v1/poll/run` |
| **Expected Calibration Error (ECE)** | `< 0.05` across 5 probability bins | Compare predicted `noul`/`choice` probabilities against holdout accuracy [13] |

---

## 7. Sources (MLA Format)

1. Microsoft Learn. "Deploy and Use Microsoft-Decision-1.1 in Microsoft Foundry." Microsoft Foundry Documentation, Microsoft, 8 Dec. 2026, https://learn.microsoft.com/en-us/azure/foundry/foundry-models/how-to/use-foundry-models-microsoft-decision.
2. JorgeGX. "Designing Systems with Microsoft Decision 1.1 in Microsoft Foundry." Microsoft Tech Community - Azure AI Foundry Blog, Microsoft, 26 Nov. 2026, https://techcommunity.microsoft.com/blog/azure-ai-foundry-blog/designing-systems-with-microsoft-decision-1-1-in-microsoft-foundry/4570228.
3. Srivastava, Achint. "Microsoft-Decision-1.1 Is Now Generally Available for Fast, Low-Cost Decision Making." Microsoft Command Line, Microsoft Office of the CTO, 17 Nov. 2026, https://commandline.microsoft.com/microsoft-decision-model-ga/.
4. Microsoft Learn. "How to Use Structured Outputs with Azure OpenAI in Microsoft Foundry Models." Microsoft Foundry Documentation, Microsoft, 24 Aug. 2026, https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/structured-outputs.
5. Willard, Brandon T., and Remi Louf. "Efficient Guided Generation for Large Language Models." arXiv, 19 July 2023, https://arxiv.org/abs/2307.09702.
6. Cover, Thomas M., and Joy A. Thomas. "Elements of Information Theory." 2nd ed., Wiley-Interscience, 2005, sec. 2.6-2.8, https://doi.org/10.1002/047174882X.
7. Lewis, Patrick, et al. "Retrieval-Augmented Generation for Knowledge-Intensive NLP Tasks." Advances in Neural Information Processing Systems, vol. 33, Curran Associates, 2020, pp. 9459-9474, https://proceedings.neurips.cc/paper/2020/hash/6b493230205f780e1bc26945df7481e-Abstract.html.
8. Microsoft Learn. "driveItem: delta - Microsoft Graph v1.0." Microsoft Graph REST API Reference, Microsoft, 5 July 2023, https://learn.microsoft.com/en-us/graph/api/driveitem-delta?view=graph-rest-1.0.
9. Codd, E. F. "A Relational Model of Data for Large Shared Data Banks." Communications of the ACM, vol. 13, no. 6, June 1970, pp. 377-387, https://doi.org/10.1145/362384.362685.
10. Microsoft Learn. "Unity Catalog Metric Views - Azure Databricks." Azure Databricks Documentation, Microsoft, 25 Nov. 2026, https://learn.microsoft.com/en-us/azure/databricks/uc-semantics/metric-views/.
11. Microsoft Learn. "What Is Fabric IQ?" Microsoft Fabric Documentation, Microsoft, 19 Nov. 2026, https://learn.microsoft.com/en-us/fabric/iq/overview.
12. Chow, C. K. "On Optimum Recognition Error and Reject Tradeoff." IEEE Transactions on Information Theory, vol. 16, no. 1, Jan. 1970, pp. 41-46, https://ieeexplore.ieee.org/abstract/document/1054406.
13. Guo, Chuan, Geoff Pleiss, Yu Sun, and Kilian Q. Weinberger. "On Calibration of Modern Neural Networks." Proceedings of the 34th International Conference on Machine Learning, vol. 70, PMLR, 2017, pp. 1321-1330, https://proceedings.mlr.press/v70/guo17a.html.
14. Microsoft Learn. "What Is Azure Content Understanding in Foundry Tools?" Microsoft Foundry Documentation, Microsoft, 29 Oct. 2026, https://learn.microsoft.com/en-us/azure/ai-services/content-understanding/overview.
15. Microsoft Learn. "Ingest Files from SharePoint - Azure Databricks." Azure Databricks Documentation, Microsoft, 12 Nov. 2026, https://learn.microsoft.com/en-us/azure/databricks/ingestion/sharepoint.
16. Microsoft Learn. "Overview of Selected Permissions in OneDrive and SharePoint." Microsoft Graph Documentation, Microsoft, 7 Nov. 2024, https://learn.microsoft.com/en-us/graph/permissions-selected-overview.
17. Microsoft Learn. "Statement Execution API: Run SQL on Warehouses - Azure Databricks." Azure Databricks Documentation, Microsoft, 8 Dec. 2026, https://learn.microsoft.com/en-us/azure/databricks/dev-tools/sql-execution-tutorial.
18. Microsoft Learn. "What Is Foundry IQ?" Microsoft Foundry Documentation, Microsoft, 17 Nov. 2026, https://learn.microsoft.com/en-us/azure/foundry/agents/concepts/what-is-foundry-iq.
