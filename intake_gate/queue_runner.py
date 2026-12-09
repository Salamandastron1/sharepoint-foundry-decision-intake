import json
import sqlite3
import threading
import uuid
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from intake_gate.contracts import (
    AllClearSignal,
    NotApprovedSignal,
    PdfPayload,
    SopProfile,
    utc_now_iso,
)
from intake_gate.databricks_ref import DatabricksReferenceClient
from intake_gate.decision_gate import DecisionGateClient
from intake_gate.pdf_io import (
    append_verdict_page,
    extract_pdf_payload,
    run_deterministic_precheck,
)
from intake_gate.remediation import RemediationClient
from intake_gate.sharepoint import SharePointConnector


class IntakePipelineService:
    """Durable SQLite WAL job runner orchestrating SharePoint sync, Decision-1.1, and PDF writeback."""

    def __init__(
        self,
        db_path: Path,
        sop: SopProfile,
        decision_client: DecisionGateClient,
        remediation_client: RemediationClient,
        sharepoint: SharePointConnector,
        databricks_client: DatabricksReferenceClient,
        max_concurrent_jobs: int = 8,
        webhook_client_state: str = "",
    ) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._sop = sop
        self._decision = decision_client
        self._remediation = remediation_client
        self._sharepoint = sharepoint
        self._databricks = databricks_client
        self._webhook_client_state = webhook_client_state
        self._db_lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=max(1, max_concurrent_jobs))
        self._futures: dict[str, Future[None]] = {}
        self._init_db()

    @property
    def sop(self) -> SopProfile:
        return self._sop

    @property
    def webhook_client_state(self) -> str:
        return self._webhook_client_state

    def close(self) -> None:
        self._pool.shutdown(wait=True, cancel_futures=False)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._db_lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    batch_id TEXT,
                    filename TEXT NOT NULL,
                    sharepoint_item_id TEXT,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    signal_type TEXT,
                    signal_json TEXT,
                    error_json TEXT,
                    raw_pdf BLOB NOT NULL,
                    stamped_pdf BLOB
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_batch ON jobs(batch_id);
                CREATE INDEX IF NOT EXISTS idx_jobs_signal_type ON jobs(signal_type);

                CREATE TABLE IF NOT EXISTS processed_sharepoint_items (
                    item_id TEXT PRIMARY KEY,
                    etag TEXT NOT NULL,
                    job_id TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )

    def _is_etag_processed(self, item_id: str, etag: str) -> bool:
        if not etag:
            return False
        with self._db_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT etag FROM processed_sharepoint_items WHERE item_id = ?",
                (item_id,),
            ).fetchone()
            return bool(row and row["etag"] == etag)

    def _record_processed_item(self, item_id: str, etag: str, job_id: str, verdict: str) -> None:
        now = utc_now_iso()
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO processed_sharepoint_items (item_id, etag, job_id, verdict, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(item_id) DO UPDATE SET
                    etag = excluded.etag,
                    job_id = excluded.job_id,
                    verdict = excluded.verdict,
                    updated_at = excluded.updated_at
                """,
                (item_id, etag, job_id, verdict, now),
            )

    def _get_sync_value(self, key: str) -> str | None:
        with self._db_lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM sync_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else None

    def _set_sync_value(self, key: str, value: str) -> None:
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def submit_pdf(
        self,
        filename: str,
        pdf_bytes: bytes,
        sharepoint_item_id: str | None = None,
        batch_id: str | None = None,
        wait_for_completion: bool = False,
    ) -> dict[str, Any]:
        extracted = extract_pdf_payload(pdf_bytes, filename=filename)
        if isinstance(extracted, dict):
            return extracted

        job_id = f"job_{uuid.uuid4().hex[:12]}"
        now = utc_now_iso()
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, batch_id, filename, sharepoint_item_id,
                    status, created_at, updated_at, raw_pdf
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)
                """,
                (job_id, batch_id, filename, sharepoint_item_id, now, now, pdf_bytes),
            )

        fut = self._pool.submit(
            self._execute_job, job_id, extracted, pdf_bytes, sharepoint_item_id
        )
        self._futures[job_id] = fut

        if wait_for_completion:
            fut.result()
            return self.get_job(job_id) or {"error": "Job disappeared", "code": "job_not_found"}

        return {"job_id": job_id, "batch_id": batch_id, "status": "queued", "filename": filename}

    def submit_batch(
        self,
        files: list[tuple[str, bytes]],
        wait_for_completion: bool = False,
    ) -> dict[str, Any]:
        if not files:
            return {"error": "Batch upload contained zero files", "code": "batch_empty"}

        batch_id = f"batch_{uuid.uuid4().hex[:10]}"
        job_ids: list[str] = []
        errors: list[dict[str, Any]] = []

        for fname, raw_bytes in files:
            res = self.submit_pdf(
                filename=fname,
                pdf_bytes=raw_bytes,
                batch_id=batch_id,
                wait_for_completion=False,
            )
            if "error" in res:
                errors.append({"filename": fname, **res})
            else:
                job_ids.append(res["job_id"])

        if wait_for_completion and job_ids:
            futs = [self._futures[jid] for jid in job_ids if jid in self._futures]
            wait(futs)

        return {
            "batch_id": batch_id,
            "enqueued_count": len(job_ids),
            "job_ids": job_ids,
            "rejected_uploads": errors,
        }

    def poll_sharepoint(self, wait_for_completion: bool = False) -> dict[str, Any]:
        delta_link = self._get_sync_value("sharepoint_delta_link")
        poll_res = self._sharepoint.poll_delta(delta_link=delta_link)
        if "error" in poll_res:
            return poll_res

        job_ids: list[str] = []
        skipped = 0
        for candidate in poll_res["items"]:
            if self._is_etag_processed(candidate.item_id, candidate.etag):
                skipped += 1
                continue

            raw_bytes = self._sharepoint.download_pdf(candidate.item_id)
            if isinstance(raw_bytes, dict):
                continue

            parsed = extract_pdf_payload(raw_bytes, filename=candidate.name)
            if isinstance(parsed, dict):
                continue

            if parsed.existing_verdict_tag in {"APPROVED", "NOT_APPROVED"}:
                self._record_processed_item(
                    candidate.item_id,
                    candidate.etag,
                    parsed.existing_job_id or "pre_stamped",
                    parsed.existing_verdict_tag,
                )
                skipped += 1
                continue

            submitted = self.submit_pdf(
                filename=candidate.name,
                pdf_bytes=raw_bytes,
                sharepoint_item_id=candidate.item_id,
                wait_for_completion=False,
            )
            if "job_id" in submitted:
                job_ids.append(submitted["job_id"])

        self._set_sync_value("sharepoint_delta_link", poll_res["delta_link"])

        if wait_for_completion and job_ids:
            futs = [self._futures[jid] for jid in job_ids if jid in self._futures]
            wait(futs)

        return {
            "enqueued_count": len(job_ids),
            "skipped_already_processed": skipped,
            "job_ids": job_ids,
            "delta_link": poll_res["delta_link"],
        }

    def _execute_job(
        self,
        job_id: str,
        payload: PdfPayload,
        raw_pdf: bytes,
        sharepoint_item_id: str | None,
    ) -> None:
        self._update_job_status(job_id, "running")
        precheck = run_deterministic_precheck(payload, self._sop)

        ref_lookup = self._databricks.lookup_study(payload.detected_fields.get("study_id"))
        if "error" in ref_lookup:
            ref_lookup = {"source": "lookup_error", "lookup_error": ref_lookup}

        evaluation = self._decision.evaluate(
            payload=payload,
            precheck=precheck,
            sop=self._sop,
            reference_lookup=ref_lookup,
        )
        if isinstance(evaluation, dict):
            self._fail_job(job_id, evaluation)
            return

        if evaluation.approved:
            signal: AllClearSignal | NotApprovedSignal = AllClearSignal(
                job_id=job_id,
                sop_id=self._sop.sop_id,
                filename=payload.filename,
                sharepoint_item_id=sharepoint_item_id,
                detected_fields=payload.detected_fields,
                follows_format_prob=evaluation.follows_format_prob,
                min_rule_prob=evaluation.min_rule_prob,
                usefulness_score=evaluation.usefulness_score,
                usefulness_scale_max=evaluation.usefulness_scale_max,
            )
            final_status = "approved"
        else:
            remediation = self._remediation.generate(
                payload=payload,
                precheck=precheck,
                evaluation=evaluation,
                sop=self._sop,
                reference_lookup=ref_lookup,
            )
            signal = NotApprovedSignal(
                job_id=job_id,
                sop_id=self._sop.sop_id,
                filename=payload.filename,
                sharepoint_item_id=sharepoint_item_id,
                triggered_defects=evaluation.triggered_defects,
                follows_format_prob=evaluation.follows_format_prob,
                min_rule_prob=evaluation.min_rule_prob,
                usefulness_score=evaluation.usefulness_score,
                usefulness_scale_max=evaluation.usefulness_scale_max,
                remediation=remediation,
            )
            final_status = "not_approved"

        stamped = append_verdict_page(raw_pdf, signal)
        if isinstance(stamped, dict):
            self._fail_job(job_id, stamped)
            return

        if sharepoint_item_id is not None:
            wb = self._sharepoint.write_reviewed_pdf(
                item_id=sharepoint_item_id,
                filename=payload.filename,
                stamped_pdf=stamped,
                signal=signal,
            )
            if "error" in wb:
                self._fail_job(job_id, wb)
                return
            signal.sharepoint_etag = wb.get("etag")
            verdict_label = "APPROVED" if evaluation.approved else "NOT_APPROVED"
            if wb.get("etag"):
                self._record_processed_item(wb["item_id"], wb["etag"], job_id, verdict_label)
                if wb.get("source_item_id") and wb["source_item_id"] != wb["item_id"]:
                    self._record_processed_item(
                        wb["source_item_id"], wb["etag"], job_id, verdict_label
                    )

        now = utc_now_iso()
        with self._db_lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs
                SET status = ?, updated_at = ?, signal_type = ?, signal_json = ?, stamped_pdf = ?
                WHERE job_id = ?
                """,
                (
                    final_status,
                    now,
                    signal.signal_type,
                    signal.model_dump_json(),
                    stamped,
                    job_id,
                ),
            )

    def _update_job_status(self, job_id: str, status: str) -> None:
        with self._db_lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                (status, utc_now_iso(), job_id),
            )

    def _fail_job(self, job_id: str, error_obj: dict[str, Any]) -> None:
        with self._db_lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'failed', updated_at = ?, error_json = ? WHERE job_id = ?",
                (utc_now_iso(), json.dumps(error_obj), job_id),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._db_lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT job_id, batch_id, filename, sharepoint_item_id, status,
                       created_at, updated_at, signal_type, signal_json, error_json
                FROM jobs WHERE job_id = ?
                """,
                (job_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "job_id": row["job_id"],
            "batch_id": row["batch_id"],
            "filename": row["filename"],
            "sharepoint_item_id": row["sharepoint_item_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "signal_type": row["signal_type"],
            "signal": json.loads(row["signal_json"]) if row["signal_json"] else None,
            "error": json.loads(row["error_json"]) if row["error_json"] else None,
        }

    def get_stamped_pdf(self, job_id: str) -> tuple[str, bytes] | None:
        with self._db_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT filename, stamped_pdf FROM jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
        if row is None or row["stamped_pdf"] is None:
            return None
        return str(row["filename"]), bytes(row["stamped_pdf"])

    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._db_lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT job_id, filename, status, signal_type, created_at, updated_at
                FROM jobs WHERE batch_id = ? ORDER BY created_at ASC
                """,
                (batch_id,),
            ).fetchall()
        if not rows:
            return None
        jobs = [dict(r) for r in rows]
        terminal = {"approved", "not_approved", "failed"}
        return {
            "batch_id": batch_id,
            "total_jobs": len(jobs),
            "completed_jobs": sum(1 for j in jobs if j["status"] in terminal),
            "approved_jobs": sum(1 for j in jobs if j["status"] == "approved"),
            "not_approved_jobs": sum(1 for j in jobs if j["status"] == "not_approved"),
            "failed_jobs": sum(1 for j in jobs if j["status"] == "failed"),
            "jobs": jobs,
        }

    def list_signals(self, signal_type: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._db_lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT signal_json FROM jobs
                WHERE signal_type = ? AND signal_json IS NOT NULL
                ORDER BY updated_at DESC LIMIT ?
                """,
                (signal_type, limit),
            ).fetchall()
        return [json.loads(r["signal_json"]) for r in rows]
