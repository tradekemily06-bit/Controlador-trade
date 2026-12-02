"""Provider-neutral OIDC JWT verification at the WSGI trust boundary."""
from __future__ import annotations

import os
from typing import Any, Callable
from urllib.parse import urlsplit

from security.tenant_context import build_trusted_tenant_context


class OIDCIdentityMiddleware:
    """Verify bearer JWTs and inject only validated identity claims into WSGI.

    Tenant membership remains a separate PostgreSQL authorization check in
    standalone_app._authorized. This middleware authenticates a subject; it
    does not provision tenants or grant membership.
    """

    def __init__(
        self,
        app: Callable[..., Any],
        *,
        issuer: str,
        audience: str,
        jwks_client: Any,
        tenant_claim: str = "tenant_id",
        leeway_seconds: int = 30,
        jwt_module: Any | None = None,
    ) -> None:
        if not callable(app):
            raise ValueError("WSGI app is required")
        if not isinstance(issuer, str) or not issuer or issuer != issuer.strip():
            raise ValueError("OIDC issuer is required")
        try:
            parsed_issuer = urlsplit(issuer)
            issuer_port = parsed_issuer.port
        except ValueError:
            raise ValueError(
                "OIDC issuer must be an HTTPS origin/URL without malformed authority"
            ) from None
        if (
            parsed_issuer.scheme != "https"
            or not parsed_issuer.hostname
            or (issuer_port is not None and not 1 <= issuer_port <= 65535)
            or parsed_issuer.username is not None
            or parsed_issuer.password is not None
            or parsed_issuer.query
            or parsed_issuer.fragment
        ):
            raise ValueError("OIDC issuer must be an HTTPS origin/URL without credentials, query or fragment")
        if not isinstance(audience, str) or not audience.strip() or audience != audience.strip():
            raise ValueError("OIDC audience is required")
        if not callable(getattr(jwks_client, "get_signing_key_from_jwt", None)):
            raise ValueError("OIDC JWKS client is required")
        if not isinstance(tenant_claim, str) or not tenant_claim.strip() or tenant_claim != tenant_claim.strip():
            raise ValueError("tenant_claim must be a non-empty claim name")
        if isinstance(leeway_seconds, bool) or not isinstance(leeway_seconds, int) or not 0 <= leeway_seconds <= 300:
            raise ValueError("leeway_seconds must be between 0 and 300")
        if jwt_module is None:
            try:
                import jwt as jwt_module
            except ImportError as exc:
                raise RuntimeError("PyJWT[crypto] is required for OIDC authentication") from exc
        self.app = app
        self.issuer = issuer
        self.audience = audience
        self.jwks_client = jwks_client
        self.tenant_claim = tenant_claim
        self.leeway_seconds = leeway_seconds
        self.jwt = jwt_module

    @staticmethod
    def _clear_identity(environ) -> None:
        for key in (
            "controlador.identity_verified",
            "controlador.identity_issuer",
            "controlador.tenant_id",
            "REMOTE_USER",
        ):
            environ.pop(key, None)

    def __call__(self, environ, start_response):
        # Never trust identity-shaped values supplied by a client-facing WSGI
        # server or an earlier untrusted middleware.
        self._clear_identity(environ)
        authorization = environ.get("HTTP_AUTHORIZATION")
        if isinstance(authorization, str) and authorization.startswith("Bearer "):
            token = authorization[7:].strip()
            if token and len(token) <= 16384:
                try:
                    signing_key = self.jwks_client.get_signing_key_from_jwt(token).key
                    claims = self.jwt.decode(
                        token,
                        signing_key,
                        algorithms=["RS256", "ES256"],
                        audience=self.audience,
                        issuer=self.issuer,
                        leeway=self.leeway_seconds,
                        options={"require": ["exp", "iss", "sub", "aud"]},
                    )
                    subject = claims.get("sub") if isinstance(claims, dict) else None
                    tenant = claims.get(self.tenant_claim) if isinstance(claims, dict) else None
                    issuer = claims.get("iss") if isinstance(claims, dict) else None
                    context = build_trusted_tenant_context(
                        authenticated=True,
                        tenant_id=tenant,
                        subject_id=subject,
                    )
                    if context is not None and issuer == self.issuer:
                        environ["controlador.identity_verified"] = True
                        environ["controlador.identity_issuer"] = issuer
                        environ["controlador.tenant_id"] = context.tenant_id
                        environ["REMOTE_USER"] = context.subject_id
                except Exception:
                    # Fail closed without leaking token, key, or provider details.
                    self._clear_identity(environ)
        return self.app(environ, start_response)


def build_oidc_identity_middleware_from_environment(app):
    """Build the OIDC boundary only when remote access is explicitly enabled."""
    remote_required = os.getenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower() in {
        "1", "true", "yes",
    }
    if not remote_required:
        return app

    issuer = os.getenv("CONTROLADOR_OIDC_ISSUER", "").strip()
    audience = os.getenv("CONTROLADOR_OIDC_AUDIENCE", "").strip()
    jwks_url = os.getenv("CONTROLADOR_OIDC_JWKS_URL", "").strip()
    tenant_claim = os.getenv("CONTROLADOR_OIDC_TENANT_CLAIM", "tenant_id").strip()
    if not issuer or not audience or not jwks_url:
        raise RuntimeError(
            "remote access requires CONTROLADOR_OIDC_ISSUER, "
            "CONTROLADOR_OIDC_AUDIENCE and CONTROLADOR_OIDC_JWKS_URL"
        )
    parsed_jwks = urlsplit(jwks_url)
    try:
        port = parsed_jwks.port
    except ValueError:
        raise RuntimeError("OIDC JWKS URL has an invalid port") from None
    if (
        parsed_jwks.scheme != "https"
        or not parsed_jwks.hostname
        or (port is not None and not 1 <= port <= 65535)
        or parsed_jwks.username is not None
        or parsed_jwks.password is not None
        or parsed_jwks.query
        or parsed_jwks.fragment
    ):
        raise RuntimeError("OIDC JWKS URL must be HTTPS without credentials, query or fragment")
    try:
        import jwt
        from jwt import PyJWKClient
    except ImportError as exc:
        raise RuntimeError("PyJWT[crypto] is required for remote OIDC access") from exc
    jwks_client = PyJWKClient(jwks_url, cache_keys=True, lifespan=300)
    return OIDCIdentityMiddleware(
        app,
        issuer=issuer,
        audience=audience,
        jwks_client=jwks_client,
        tenant_claim=tenant_claim,
        jwt_module=jwt,
    )
