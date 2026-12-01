from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Any


_KEY_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_TENANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,254}$")


class TenantAssertionError(ValueError):
    """A tenant assertion could not be safely issued."""


@dataclass(frozen=True)
class PostgresTenantAssertionSigner:
    """Issue short-lived DB assertions only from a trusted server identity context."""

    key_id: str
    secret: bytes
    audience: str
    issuer: str
    ttl_seconds: int = 60

    def __post_init__(self) -> None:
        if not isinstance(self.key_id, str) or not _KEY_ID.fullmatch(self.key_id):
            raise TenantAssertionError("invalid tenant assertion key id")
        if not isinstance(self.secret, bytes) or len(self.secret) < 32:
            raise TenantAssertionError("tenant assertion key must contain at least 32 bytes")
        for value, field in ((self.audience, "audience"), (self.issuer, "issuer")):
            if not isinstance(value, str) or not value or len(value) > 512:
                raise TenantAssertionError(f"invalid tenant assertion {field}")
        if self.audience != "controlador-postgres-rls":
            raise TenantAssertionError("unsupported PostgreSQL RLS assertion audience")
        if isinstance(self.ttl_seconds, bool) or not isinstance(self.ttl_seconds, int):
            raise TenantAssertionError("tenant assertion TTL must be an integer")
        if not 1 <= self.ttl_seconds <= 300:
            raise TenantAssertionError("tenant assertion TTL must be between 1 and 300 seconds")

    @staticmethod
    def _b64url(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")

    def issue(self, *, tenant_id: str, subject_id: str, now: int | None = None) -> str:
        if not isinstance(tenant_id, str) or not _TENANT.fullmatch(tenant_id):
            raise TenantAssertionError("invalid tenant id")
        if not isinstance(subject_id, str) or not subject_id or len(subject_id) > 256:
            raise TenantAssertionError("invalid subject id")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in subject_id):
            raise TenantAssertionError("invalid subject id")
        issued_at = int(time.time()) if now is None else now
        if isinstance(issued_at, bool) or not isinstance(issued_at, int) or issued_at < 0:
            raise TenantAssertionError("invalid assertion issue time")
        claims: dict[str, Any] = {
            "aud": self.audience,
            "exp": issued_at + self.ttl_seconds,
            "iat": issued_at,
            "iss": self.issuer,
            "kid": self.key_id,
            "sub": subject_id,
            "tenant_id": tenant_id,
        }
        payload = self._b64url(
            json.dumps(claims, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        )
        signature = hmac.new(self.secret, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{signature}"


def set_postgres_tenant_assertion(cursor: Any, assertion: str) -> None:
    if not isinstance(assertion, str) or len(assertion) > 8192 or assertion.count(".") != 1:
        raise TenantAssertionError("malformed tenant assertion")
    cursor.execute("SELECT set_config('app.tenant_assertion', %s, true)", (assertion,))

def postgres_tenant_assertion_signer_from_environment(
    *, issuer: str
) -> PostgresTenantAssertionSigner:
    """Load the PostgreSQL assertion signer from server-side environment secrets."""
    import os

    key_id = os.getenv("CONTROLADOR_POSTGRES_RLS_KEY_ID", "").strip()
    key_hex = os.getenv("CONTROLADOR_POSTGRES_RLS_KEY_HEX", "").strip()
    if not key_id or not key_hex:
        raise TenantAssertionError("PostgreSQL RLS signing key id and secret are required")
    try:
        secret = bytes.fromhex(key_hex)
    except ValueError as exc:
        raise TenantAssertionError("PostgreSQL RLS signing secret must be hexadecimal") from exc
    return PostgresTenantAssertionSigner(
        key_id=key_id,
        secret=secret,
        audience="controlador-postgres-rls",
        issuer=issuer,
        ttl_seconds=60,
    )
