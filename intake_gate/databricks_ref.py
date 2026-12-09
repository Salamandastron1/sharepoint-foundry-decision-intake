from typing import Any

import httpx

from intake_gate.auth import AuthProvider


class DatabricksReferenceClient:
    """Query Azure Databricks Unity Catalog via SQL Statement Execution API (/api/2.0/sql/statements)."""

    def __init__(
        self,
        host: str = "",
        warehouse_id: str = "",
        auth: AuthProvider | None = None,
        catalog: str = "clinical_ops",
        schema: str = "intake_ref",
        fallback_studies: dict[str, dict[str, Any]] | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._host = host.strip().rstrip("/")
        self._warehouse_id = warehouse_id.strip()
        self._auth = auth
        self._catalog = catalog
        self._schema = schema
        self._fallback = fallback_studies or {}
        self._http = httpx.Client(timeout=timeout)

    def close(self) -> None:
        self._http.close()

    def lookup_study(self, study_id: str | None) -> dict[str, Any]:
        if not study_id:
            return {"source": "none", "queried_study_id": None, "study_record": None}

        if not self._host or not self._warehouse_id or self._auth is None:
            record = self._fallback.get(study_id)
            return {
                "source": "local_reference_fixture",
                "queried_study_id": study_id,
                "found": record is not None,
                "study_record": record,
            }

        hdrs = self._auth.auth_headers()
        if "error" in hdrs:
            return {"error": hdrs["error"], "code": "databricks_auth_unavailable", "status": 0}

        sql_stmt = (
            f"SELECT study_id, compound, modality, concentration, target_storage_c, status "
            f"FROM {self._catalog}.{self._schema}.master_studies "
            f"WHERE study_id = :study_id LIMIT 1"
        )
        body = {
            "warehouse_id": self._warehouse_id,
            "catalog": self._catalog,
            "schema": self._schema,
            "statement": sql_stmt,
            "wait_timeout": "15s",
            "parameters": [{"name": "study_id", "value": study_id, "type": "STRING"}],
        }

        try:
            resp = self._http.post(
                f"{self._host}/api/2.0/sql/statements",
                headers={**hdrs, "Content-Type": "application/json"},
                json=body,
            )
        except httpx.HTTPError as exc:
            return {
                "error": f"Databricks SQL Warehouse unreachable: {exc}",
                "code": "databricks_unavailable",
                "status": 0,
            }

        if resp.status_code == 429:
            return {
                "error": "Databricks SQL Warehouse rate limit exceeded",
                "code": "databricks_throttled",
                "status": 429,
                "retry_after": resp.headers.get("Retry-After"),
            }
        if resp.status_code in {401, 403}:
            return {
                "error": "Databricks SQL Warehouse rejected credentials or Unity Catalog ACLs",
                "code": "databricks_auth_failed",
                "status": resp.status_code,
            }
        if resp.status_code == 400:
            return {
                "error": "Databricks SQL Statement Execution rejected query parameters",
                "code": "databricks_bad_request",
                "status": 400,
            }
        if resp.status_code == 404:
            return {
                "error": "Databricks SQL Warehouse endpoint not found",
                "code": "databricks_not_found",
                "status": 404,
            }
        if resp.status_code >= 500 or resp.status_code != 200:
            return {
                "error": f"Databricks SQL Warehouse returned HTTP {resp.status_code}",
                "code": "databricks_unavailable",
                "status": resp.status_code,
            }

        payload = resp.json()
        cols = [
            col["name"]
            for col in ((payload.get("manifest") or {}).get("schema") or {}).get("columns", [])
        ]
        rows = (payload.get("result") or {}).get("data_array") or []
        if not rows or not cols:
            return {
                "source": "azure_databricks_unity_catalog",
                "queried_study_id": study_id,
                "found": False,
                "study_record": None,
            }
        record = dict(zip(cols, rows[0], strict=False))
        return {
            "source": "azure_databricks_unity_catalog",
            "queried_study_id": study_id,
            "found": True,
            "study_record": record,
        }
