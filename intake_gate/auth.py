import os
import subprocess
import threading
import time
from typing import Any, Protocol

import httpx


class AuthProvider(Protocol):
    def auth_headers(self) -> dict[str, str] | dict[str, Any]: ...


class StaticTokenProvider:
    """Bearer or api-key provider for tests and explicit token injection."""

    def __init__(self, token: str, header_mode: str = "bearer") -> None:
        self._token = token.strip()
        self._header_mode = header_mode

    def auth_headers(self) -> dict[str, str] | dict[str, Any]:
        if not self._token:
            return {"error": "Static credential token is empty", "code": "auth_unavailable"}
        if self._header_mode == "api-key":
            return {"api-key": self._token}
        return {"Authorization": f"Bearer {self._token}"}


class EntraOrKeyAuthProvider:
    """Acquire and cache Microsoft Entra ID tokens (or static API keys) for Foundry and Graph."""

    def __init__(
        self,
        scope: str,
        api_key: str | None = None,
        tenant_id: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> None:
        self._scope = scope
        self._api_key = (api_key or "").strip()
        self._tenant_id = (tenant_id or os.getenv("AZURE_TENANT_ID", "")).strip()
        self._client_id = (client_id or os.getenv("AZURE_CLIENT_ID", "")).strip()
        self._client_secret = (client_secret or os.getenv("AZURE_CLIENT_SECRET", "")).strip()
        self._lock = threading.Lock()
        self._cached_token: str | None = None
        self._expires_at: float = 0.0
        self._azure_credential: Any = None

    def auth_headers(self) -> dict[str, str] | dict[str, Any]:
        if self._api_key:
            return {"api-key": self._api_key}

        with self._lock:
            now = time.monotonic()
            if self._cached_token and now < self._expires_at - 120:
                return {"Authorization": f"Bearer {self._cached_token}"}

            token_res = self._acquire_token()
            if "error" in token_res:
                return token_res
            self._cached_token = token_res["token"]
            self._expires_at = now + float(token_res.get("expires_in", 3300))
            return {"Authorization": f"Bearer {self._cached_token}"}

    def _acquire_token(self) -> dict[str, Any]:
        if self._tenant_id and self._client_id and self._client_secret:
            token_url = f"https://login.microsoftonline.com/{self._tenant_id}/oauth2/v2.0/token"
            try:
                resp = httpx.post(
                    token_url,
                    data={
                        "grant_type": "client_credentials",
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                        "scope": self._scope,
                    },
                    timeout=10.0,
                )
            except httpx.HTTPError as exc:
                return {"error": f"Entra token request failed: {exc}", "code": "auth_unavailable"}
            if resp.status_code != 200:
                return {
                    "error": f"Entra OAuth2 returned HTTP {resp.status_code}",
                    "code": "auth_failed",
                    "status": resp.status_code,
                }
            payload = resp.json()
            return {
                "token": payload["access_token"],
                "expires_in": payload.get("expires_in", 3599),
            }

        try:
            azure_identity = __import__("azure.identity", fromlist=["DefaultAzureCredential"])
            if self._azure_credential is None:
                self._azure_credential = azure_identity.DefaultAzureCredential()
            tok = self._azure_credential.get_token(self._scope)
            ttl = max(300.0, float(tok.expires_on) - time.time())
            return {"token": tok.token, "expires_in": ttl}
        except ModuleNotFoundError:
            pass
        except Exception as exc:
            return {"error": f"DefaultAzureCredential failed: {exc}", "code": "auth_unavailable"}

        resource = self._scope.removesuffix("/.default")
        try:
            proc = subprocess.run(
                [
                    "az",
                    "account",
                    "get-access-token",
                    "--resource",
                    resource,
                    "--query",
                    "accessToken",
                    "--output",
                    "tsv",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return {"token": proc.stdout.strip(), "expires_in": 1800}
        except OSError:
            pass

        return {
            "error": "No API key, client credentials, DefaultAzureCredential, or Azure CLI login available",
            "code": "auth_unavailable",
        }
