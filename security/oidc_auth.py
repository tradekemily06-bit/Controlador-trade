from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class VerifiedIdentity:
    subject: str
    tenant_id: str
    claims: dict[str, Any]


@lru_cache(maxsize=8)
def _jwks_client(jwks_url: str):
    try:
        import jwt
    except ImportError as exc:
        raise RuntimeError("JWT verification dependency is not installed") from exc
    return jwt.PyJWKClient(jwks_url, cache_jwk_set=True, lifespan=300, timeout=5)


def verify_bearer_identity(environ: dict[str, Any]) -> tuple[VerifiedIdentity | None, str]:
    """Verify a Supabase token; for the single-user model, subject is the tenant."""
    issuer = os.environ.get("CONTROLADOR_OIDC_ISSUER", "").strip().rstrip("/")
    audience = os.environ.get("CONTROLADOR_OIDC_AUDIENCE", "").strip()
    jwks_url = os.environ.get("CONTROLADOR_OIDC_JWKS_URL", "").strip()
    if not issuer or not audience or not jwks_url:
        return None, "remote OIDC issuer, audience, and JWKS URL are not configured"
    if urlparse(issuer).scheme != "https" or urlparse(jwks_url).scheme != "https":
        return None, "remote OIDC issuer and JWKS URL must use HTTPS"

    authorization = str(environ.get("HTTP_AUTHORIZATION", "")).strip()
    if not authorization.startswith("Bearer "):
        return None, "bearer access token required"
    token = authorization[7:].strip()
    if not token:
        return None, "bearer access token required"

    try:
        import jwt

        header = jwt.get_unverified_header(token)
        algorithm = header.get("alg")
        if algorithm not in {"ES256", "RS256"}:
            return None, "JWT signing algorithm is not allowed"
        signing_key = _jwks_client(jwks_url).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["ES256", "RS256"],
            audience=audience,
            issuer=issuer,
            options={"require": ["exp", "iat", "sub"]},
            leeway=30,
        )
    except ImportError:
        return None, "JWT verification dependency is not installed"
    except Exception:
        return None, "bearer access token is invalid or could not be verified"

    subject = claims.get("sub")
    if claims.get("role") != "authenticated":
        return None, "verified token does not have the authenticated user role"
    if not isinstance(subject, str) or not subject.strip():
        return None, "verified token is missing subject"

    # Existing Lovable data is partitioned by user_id = auth.uid().
    # A verified Supabase sub is therefore the canonical per-account tenant key.
    # Never allow user_metadata or app_metadata to override this identity mapping.
    canonical_subject = subject.strip()
    return VerifiedIdentity(
        subject=canonical_subject,
        tenant_id=canonical_subject,
        claims=claims,
    ), "verified"
