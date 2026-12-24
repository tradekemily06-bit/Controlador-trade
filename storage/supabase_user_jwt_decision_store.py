from __future__ import annotations

import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from typing import Any

from security.oidc_auth import VerifiedIdentity
from storage.production_boundary import ProductionStore


class SupabaseUserJwtDecisionStore:
    """Request-scoped PostgREST store using the user's JWT so RLS remains active.

    Never use a service-role key here. Each instance is bound to one verified
    identity and rejects attempts to write or query another tenant.
    """

    def __init__(
        self,
        *,
        access_token: str,
        identity: VerifiedIdentity,
        supabase_url: str | None = None,
        anon_key: str | None = None,
        timeout: float = 8.0,
    ) -> None:
        base_url = (supabase_url or os.environ.get("SUPABASE_URL", "")).strip().rstrip("/")
        public_key = (anon_key or os.environ.get("SUPABASE_ANON_KEY", "")).strip()
        if not base_url.startswith("https://"):
            raise ValueError("SUPABASE_URL HTTPS is required")
        if not public_key:
            raise ValueError("SUPABASE_ANON_KEY is required")
        # Supabase legacy JWT keys expose their role in the payload. Refuse a
        # service-role secret even if it was accidentally placed in the anon slot.
        # New publishable keys (sb_publishable_...) are non-JWT and remain valid.
        if public_key.startswith("sb_secret_"):
            raise ValueError("SUPABASE_ANON_KEY must never contain a secret key")
        if public_key.count(".") == 2:
            import base64

            try:
                payload_part = public_key.split(".")[1]
                payload_part += "=" * (-len(payload_part) % 4)
                key_claims = json.loads(base64.urlsafe_b64decode(payload_part).decode("utf-8"))
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
                raise ValueError("SUPABASE_ANON_KEY is not a valid public key") from None
            if not isinstance(key_claims, dict) or key_claims.get("role") != "anon":
                raise ValueError("SUPABASE_ANON_KEY must be an anon/public key, never service_role")
        if not access_token or not access_token.strip():
            raise ValueError("verified user access token is required")
        if not isinstance(identity, VerifiedIdentity) or not identity.subject or not identity.tenant_id:
            raise ValueError("verified identity with tenant is required")
        if timeout <= 0 or timeout > 30:
            raise ValueError("timeout must be between 0 and 30 seconds")
        self.base_url = base_url
        self.anon_key = public_key
        self.access_token = access_token.strip()
        self.identity = identity
        self.timeout = timeout

    def _tenant(self, tenant_id: str) -> str:
        if not isinstance(tenant_id, str) or tenant_id.strip() != self.identity.tenant_id:
            raise PermissionError("request tenant does not match verified identity")
        return self.identity.tenant_id

    def _request(self, method: str, query: dict[str, str], body: dict[str, Any] | None = None, *, prefer: str | None = None):
        url = f"{self.base_url}/rest/v1/decision_records"
        if query:
            url = f"{url}?{urlencode(query)}"
        headers = {
            "apikey": self.anon_key,
            "Authorization": f"Bearer {self.access_token}",
            "Accept": "application/json",
        }
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if prefer:
            headers["Prefer"] = prefer
        request = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else None
        except HTTPError as exc:
            # Do not expose response bodies, which may contain provider details.
            raise RuntimeError(f"Supabase decision storage returned HTTP {exc.code}") from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise RuntimeError("Supabase decision storage is unavailable") from None

    def save(self, record: dict[str, Any], *, tenant_id: str) -> None:
        tenant = self._tenant(tenant_id)
        if not isinstance(record, dict) or not record.get("decision_id") or not record.get("created_at"):
            raise ValueError("decision record is incomplete")
        row = {
            "tenant_id": tenant,
            "decision_id": str(record["decision_id"]),
            "created_at": str(record["created_at"]),
            "payload": record,
        }
        self._request(
            "POST",
            {"on_conflict": "tenant_id,decision_id"},
            row,
            prefer="resolution=merge-duplicates,return=minimal",
        )

    def load(self, record_id: str, *, tenant_id: str) -> dict[str, Any] | None:
        tenant = self._tenant(tenant_id)
        if not isinstance(record_id, str) or not record_id.strip():
            raise ValueError("decision_id is required")
        rows = self._request("GET", {
            "select": "payload",
            "tenant_id": f"eq.{tenant}",
            "decision_id": f"eq.{record_id.strip()}",
            "limit": "1",
        })
        if not isinstance(rows, list) or not rows:
            return None
        payload = rows[0].get("payload")
        if not isinstance(payload, dict):
            raise RuntimeError("Supabase returned an invalid decision record")
        return payload

    def list(self, *, tenant_id: str, limit: int = 100) -> list[dict[str, Any]]:
        tenant = self._tenant(tenant_id)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        rows = self._request("GET", {
            "select": "payload",
            "tenant_id": f"eq.{tenant}",
            "order": "created_at.desc",
            "limit": str(limit),
        })
        if not isinstance(rows, list):
            raise RuntimeError("Supabase returned an invalid decision list")
        payloads = [row.get("payload") for row in rows]
        if any(not isinstance(item, dict) for item in payloads):
            raise RuntimeError("Supabase returned an invalid decision record")
        return payloads


def build_request_scoped_supabase_decision_store(
    environ: dict[str, Any],
    identity: VerifiedIdentity,
) -> SupabaseUserJwtDecisionStore:
    """Create a per-request store from the already verified bearer token."""
    authorization = str(environ.get("HTTP_AUTHORIZATION", "")).strip()
    if not authorization.startswith("Bearer "):
        raise PermissionError("verified bearer access token is required")
    return SupabaseUserJwtDecisionStore(
        access_token=authorization[7:].strip(),
        identity=identity,
    )
