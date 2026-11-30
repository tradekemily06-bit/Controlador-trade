from __future__ import annotations

import importlib
import math
import os
import time
from collections.abc import Callable, Mapping
from typing import Any

from security.tenant_context import TenantContext


class OIDCIdentityMiddleware:
    """WSGI boundary for a built-in or host-provided, cryptographically verified OIDC token.

    The injected verifier must validate the JWT signature against trusted issuer
    keys (including key rotation), enforce an explicit algorithm allowlist, and
    reject malformed tokens. This middleware independently enforces issuer,
    audience, expiry, not-before, subject and the application's tenant claim.
    It never trusts identity headers supplied by the HTTP client.
    """

    def __init__(
        self,
        app: Callable[..., Any],
        *,
        token_verifier: Callable[[str], Mapping[str, Any]] | None,
        issuer: str | None,
        audience: str | None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app = app
        self.token_verifier = token_verifier
        self.issuer = issuer.strip() if isinstance(issuer, str) else ""
        self.audience = audience.strip() if isinstance(audience, str) else ""
        self.clock = clock

    @staticmethod
    def _json(start_response: Callable[..., Any], status: str, message: str) -> list[bytes]:
        body = ('{"error":"' + message + '"}').encode("utf-8")
        start_response(status, [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
        ])
        return [body]

    @staticmethod
    def _is_loopback(environ: Mapping[str, Any]) -> bool:
        return str(environ.get("REMOTE_ADDR") or "").strip() in {"127.0.0.1", "::1"}

    def _claims_to_context(self, claims: Any) -> tuple[TenantContext, str] | None:
        if not isinstance(claims, Mapping):
            return None
        if claims.get("iss") != self.issuer:
            return None
        aud = claims.get("aud")
        if not (
            aud == self.audience
            or isinstance(aud, (list, tuple)) and self.audience in aud
        ):
            return None
        subject = claims.get("sub")
        tenant_id = claims.get("tenant_id")
        expires_at = claims.get("exp")
        not_before = claims.get("nbf")
        if (
            not isinstance(subject, str) or not subject.strip() or subject != subject.strip()
            or not isinstance(tenant_id, str) or not tenant_id.strip() or tenant_id != tenant_id.strip()
            or isinstance(expires_at, bool) or not isinstance(expires_at, (int, float))
            or not math.isfinite(float(expires_at)) or float(expires_at) <= self.clock()
        ):
            return None
        if not_before is not None and (
            isinstance(not_before, bool)
            or not isinstance(not_before, (int, float))
            or not math.isfinite(float(not_before))
            or float(not_before) > self.clock()
        ):
            return None
        try:
            context = TenantContext(tenant_id=tenant_id, subject_id=subject)
        except ValueError:
            return None
        return context, context.subject_id

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> Any:
        required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower() in {
            "1", "true", "yes"
        }
        if not required or self._is_loopback(environ):
            return self.app(environ, start_response)

        if self.token_verifier is None or not self.issuer or not self.audience:
            return self._json(
                start_response, "503 Service Unavailable",
                "OIDC identity verification is not configured",
            )

        authorization = environ.get("HTTP_AUTHORIZATION")
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            return self._json(start_response, "401 Unauthorized", "Bearer token required")
        token = authorization[7:].strip()
        if not token or len(token) > 16384 or any(ord(char) < 32 for char in token):
            return self._json(start_response, "401 Unauthorized", "Invalid bearer token")

        try:
            claims = self.token_verifier(token)
        except Exception:
            # Do not leak verifier details or token material to the client.
            return self._json(start_response, "401 Unauthorized", "Invalid or expired identity token")

        identity = self._claims_to_context(claims)
        if identity is None:
            return self._json(start_response, "401 Unauthorized", "Identity claims are invalid")

        context, subject = identity
        environ["controlador.authenticated"] = True
        environ["controlador.tenant_context"] = context
        environ["controlador.identity_issuer"] = self.issuer
        environ["controlador.identity_subject"] = subject
        return self.app(environ, start_response)


def load_oidc_verifier_from_environment() -> Callable[[str], Mapping[str, Any]] | None:
    """Load a trusted verifier callable from server configuration.

    CONTROLADOR_OIDC_VERIFIER may override the built-in JWKS verifier with a
    dotted Python callable path. The default uses
    security.oidc_jwks_verifier:verify_access_token. This is server configuration,
    never a request parameter.
    """
    target = os.environ.get(
        "CONTROLADOR_OIDC_VERIFIER",
        "security.oidc_jwks_verifier:verify_access_token",
    ).strip()
    if ":" in target:
        module_name, attribute = target.split(":", 1)
    else:
        module_name, separator, attribute = target.rpartition(".")
        if not separator:
            raise RuntimeError("CONTROLADOR_OIDC_VERIFIER must be a dotted callable path")
    if not module_name or not attribute or any(
        not part.isidentifier() for part in module_name.split(".")
    ) or not attribute.isidentifier():
        raise RuntimeError("CONTROLADOR_OIDC_VERIFIER path is invalid")
    module = importlib.import_module(module_name)
    verifier = getattr(module, attribute, None)
    if not callable(verifier):
        raise RuntimeError("CONTROLADOR_OIDC_VERIFIER does not resolve to a callable")
    return verifier


def build_oidc_identity_middleware(app: Callable[..., Any]) -> OIDCIdentityMiddleware:
    required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower() in {
        "1", "true", "yes"
    }
    return OIDCIdentityMiddleware(
        app,
        token_verifier=load_oidc_verifier_from_environment() if required else None,
        issuer=os.environ.get("CONTROLADOR_OIDC_ISSUER"),
        audience=os.environ.get("CONTROLADOR_OIDC_AUDIENCE"),
    )
