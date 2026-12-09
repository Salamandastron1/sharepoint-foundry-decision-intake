import json
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse

from intake_gate.auth import EntraOrKeyAuthProvider, StaticTokenProvider
from intake_gate.contracts import SopProfile
from intake_gate.databricks_ref import DatabricksReferenceClient
from intake_gate.decision_gate import DecisionGateClient
from intake_gate.queue_runner import IntakePipelineService
from intake_gate.remediation import RemediationClient
from intake_gate.sharepoint import GraphSharePointConnector, LocalSharePointMirror, WriteMode

DEFAULT_SOP_PATH = Path(__file__).resolve().parents[1] / "data" / "sop_qual_204.json"


def create_service_from_env() -> IntakePipelineService:
    sop_path = Path(os.getenv("SOP_PROFILE_PATH", str(DEFAULT_SOP_PATH)))
    sop = SopProfile.model_validate(json.loads(sop_path.read_text(encoding="utf-8")))

    foundry_auth = EntraOrKeyAuthProvider(
        scope="https://cognitiveservices.azure.com/.default",
        api_key=os.getenv("FOUNDRY_API_KEY", ""),
    )
    decision_client = DecisionGateClient(
        endpoint=os.getenv("FOUNDRY_ENDPOINT", ""),
        deployment=os.getenv("DECISION_DEPLOYMENT", "microsoft-decision-1-1"),
        auth=foundry_auth,
        approve_threshold=float(os.getenv("DECISION_APPROVE_THRESHOLD", "0.90")),
        usefulness_min_score=float(os.getenv("DECISION_USEFULNESS_MIN_SCORE", "2.0")),
    )

    openai_auth = EntraOrKeyAuthProvider(
        scope="https://cognitiveservices.azure.com/.default",
        api_key=os.getenv("OPENAI_API_KEY") or os.getenv("FOUNDRY_API_KEY", ""),
    )
    remediation_client = RemediationClient(
        endpoint=os.getenv("OPENAI_ENDPOINT", ""),
        deployment=os.getenv("OPENAI_REMEDIATION_DEPLOYMENT", ""),
        auth=openai_auth,
    )

    write_mode_raw = os.getenv("SHAREPOINT_WRITE_MODE", "in_place_append")
    write_mode: WriteMode = (
        "subfolder" if write_mode_raw == "subfolder" else "in_place_append"
    )
    sp_mode = os.getenv("SHAREPOINT_MODE", "local").lower()
    if sp_mode == "graph":
        graph_auth = EntraOrKeyAuthProvider(scope="https://graph.microsoft.com/.default")
        sharepoint = GraphSharePointConnector(
            drive_id=os.getenv("SHAREPOINT_DRIVE_ID", ""),
            auth=graph_auth,
            graph_base_url=os.getenv("GRAPH_BASE_URL", "https://graph.microsoft.com"),
            folder_path=os.getenv("SHAREPOINT_FOLDER_PATH", ""),
            write_mode=write_mode,
        )
    else:
        local_root = Path(os.getenv("SHAREPOINT_LOCAL_ROOT", "./runtime_data/sharepoint_library"))
        sharepoint = LocalSharePointMirror(root_dir=local_root, write_mode=write_mode)

    dbx_token = os.getenv("DATABRICKS_TOKEN", "").strip()
    dbx_auth = (
        StaticTokenProvider(dbx_token)
        if dbx_token
        else EntraOrKeyAuthProvider(scope="2ff814a6-3304-4ab8-85cb-cd0e6f879c1d/.default")
    )
    databricks_client = DatabricksReferenceClient(
        host=os.getenv("DATABRICKS_HOST", ""),
        warehouse_id=os.getenv("DATABRICKS_WAREHOUSE_ID", ""),
        auth=dbx_auth,
        catalog=os.getenv("DATABRICKS_CATALOG", "clinical_ops"),
        schema=os.getenv("DATABRICKS_SCHEMA", "intake_ref"),
        fallback_studies=sop.reference_studies,
    )

    return IntakePipelineService(
        db_path=Path(os.getenv("QUEUE_DB_PATH", "./runtime_data/intake_queue.db")),
        sop=sop,
        decision_client=decision_client,
        remediation_client=remediation_client,
        sharepoint=sharepoint,
        databricks_client=databricks_client,
        max_concurrent_jobs=int(os.getenv("MAX_CONCURRENT_JOBS", "8")),
        webhook_client_state=os.getenv("SHAREPOINT_WEBHOOK_CLIENT_STATE", ""),
    )


def create_app(service: IntakePipelineService | None = None) -> FastAPI:
    svc = service or create_service_from_env()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        if service is None:
            svc.close()

    app = FastAPI(
        title="SharePoint PDF Intake Conformance Gate",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", "sop_id": svc.sop.sop_id, "sop_version": svc.sop.version}

    @app.post("/v1/intakes")
    async def submit_intake(
        file: UploadFile = File(...),  # noqa: B008
        wait: bool = Query(default=False),
    ) -> JSONResponse:
        raw_bytes = await file.read()
        result = svc.submit_pdf(
            filename=file.filename or "upload.pdf",
            pdf_bytes=raw_bytes,
            wait_for_completion=wait,
        )
        if "error" in result and "job_id" not in result:
            return JSONResponse(status_code=400, content=result)
        code = 200 if wait else 202
        return JSONResponse(status_code=code, content=result)

    @app.post("/v1/intakes/batch")
    async def submit_batch(
        files: list[UploadFile] = File(...),  # noqa: B008
        wait: bool = Query(default=False),
    ) -> JSONResponse:
        items: list[tuple[str, bytes]] = []
        for idx, f in enumerate(files):
            items.append((f.filename or f"upload_{idx + 1}.pdf", await f.read()))
        result = svc.submit_batch(items, wait_for_completion=wait)
        if "error" in result:
            return JSONResponse(status_code=400, content=result)
        return JSONResponse(status_code=200 if wait else 202, content=result)

    @app.post("/v1/poll/run")
    def run_sharepoint_poll(wait: bool = Query(default=False)) -> JSONResponse:
        result = svc.poll_sharepoint(wait_for_completion=wait)
        if "error" in result:
            status = int(result.get("status") or 502)
            return JSONResponse(status_code=status if status >= 400 else 502, content=result)
        return JSONResponse(status_code=200, content=result)

    @app.post("/v1/webhooks/sharepoint", response_model=None)
    async def sharepoint_webhook(
        request: Request,
        validation_token: str | None = Query(default=None, alias="validationToken"),
    ) -> Response:
        if validation_token is not None:
            return PlainTextResponse(content=validation_token, status_code=200)

        try:
            payload = await request.json()
        except ValueError:
            return JSONResponse(
                status_code=400,
                content={"error": "Invalid JSON notification payload", "code": "webhook_invalid"},
            )

        expected_secret = svc.webhook_client_state
        if expected_secret:
            notifications = payload.get("value") if isinstance(payload, dict) else []
            if not isinstance(notifications, list) or not notifications:
                return JSONResponse(
                    status_code=400,
                    content={"error": "Empty notification array", "code": "webhook_invalid"},
                )
            for note in notifications:
                if not isinstance(note, dict) or note.get("clientState") != expected_secret:
                    return JSONResponse(
                        status_code=403,
                        content={"error": "Webhook clientState mismatch", "code": "webhook_forbidden"},
                    )

        poll_res = svc.poll_sharepoint(wait_for_completion=False)
        return JSONResponse(status_code=202, content={"accepted": True, "poll": poll_res})

    @app.get("/v1/jobs/{job_id}")
    def get_job(job_id: str) -> JSONResponse:
        job = svc.get_job(job_id)
        if job is None:
            return JSONResponse(
                status_code=404,
                content={"error": f"Job '{job_id}' not found", "code": "job_not_found"},
            )
        return JSONResponse(status_code=200, content=job)

    @app.get("/v1/jobs/{job_id}/pdf", response_model=None)
    def download_stamped_pdf(job_id: str) -> Response:
        found = svc.get_stamped_pdf(job_id)
        if found is None:
            return JSONResponse(
                status_code=404,
                content={"error": f"Stamped PDF for job '{job_id}' is not ready", "code": "pdf_not_ready"},
            )
        fname, pdf_bytes = found
        safe_name = fname.replace('"', "")
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="reviewed_{safe_name}"'},
        )

    @app.get("/v1/batches/{batch_id}")
    def get_batch(batch_id: str) -> JSONResponse:
        batch = svc.get_batch(batch_id)
        if batch is None:
            return JSONResponse(
                status_code=404,
                content={"error": f"Batch '{batch_id}' not found", "code": "batch_not_found"},
            )
        return JSONResponse(status_code=200, content=batch)

    @app.get("/v1/signals/all-clear")
    def list_all_clear(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return {"items": svc.list_signals("ALL_CLEAR", limit=limit)}

    @app.get("/v1/signals/not-approved")
    def list_not_approved(limit: int = Query(default=100, ge=1, le=500)) -> dict[str, Any]:
        return {"items": svc.list_signals("NOT_APPROVED", limit=limit)}

    return app
