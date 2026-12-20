from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import urlsplit


_ALLOWED_ALGORITHMS = ("RS256", "ES256")
_MAX_TOKEN_BYTES = 16_384
_POSTGRES_AUDIENCE = "controlador-postgres-rls"


def _is_self_authenticated_route(method: str, path: str) -> bool:
    """Allow only exact routes whose own handler verifies a separate capability."""
    if method == "GET" and path in {
        "/api/health/live",
        "/api/oauth/ctrader/callback",
    }:
        return True
    if method != "POST":
        return False
    if path == "/api/bridge/mt5/candles":
        return True

    webhook_prefix = "/api/webhooks/tradingview/"
    if path.startswith(webhook_prefix):
        connection_id = path[len(webhook_prefix):]
        return bool(connection_id) and "/" not in connection_id

    relay_prefix = "/api/bridge/mt5/connections/"
    relay_suffix = "/candles"
    if path.startswith(relay_prefix) and path.endswith(relay_suffix):
        connection_id = path[len(relay_prefix):-len(relay_suffix)]
        return bool(connection_id) and "/" not in connection_id
    return False


class OIDCPostgresBoundaryConfigurationError(RuntimeError):
    pass


class _ContextBoundIterable:
    def __init__(self, iterable: Iterable[bytes], assertion: str) -> None:
        self._iterable = iterable
        self._assertion = assertion
        self._closed = False

    def __iter__(self):
        from security.postgres_tenant_context import postgres_tenant_assertion_scope

        try:
            with postgres_tenant_assertion_scope(self._assertion):
                yield from self._iterable
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        close = getattr(self._iterable, "close", None)
        if callable(close):
            close()


class OIDCPostgresTenantBoundary:
    """WSGI boundary: verify OIDC, active membership, then scope DB connections.

    The membership resolver must use a separate, unwrapped privileged factory.
    The wrapped application factory must be supplied to tenant-owned storage.
    Never expose the signed assertion in response headers, cookies or JSON.
    """

    def __init__(
        self,
        app: Callable,
        *,
        issuer: str,
        audience: str,
        jwks_url: str,
        membership_resolver: Any,
        assertion_signer: Any,
        tenant_claim: str = "tenant_id",
        jwks_client: Any | None = None,
    ) -> None:
        for value, field in (
            (issuer, "issuer"),
            (audience, "audience"),
            (jwks_url, "jwks_url"),
            (tenant_claim, "tenant_claim"),
        ):
            if (
                not isinstance(value, str)
                or not value
                or value != value.strip()
            ):
                raise OIDCPostgresBoundaryConfigurationError(f"OIDC {field} is required and must not contain surrounding whitespace")

        def _validate_https_url(value: str, field: str, *, allow_path: bool) -> None:
            try:
                parsed = urlsplit(value)
                port = parsed.port
            except ValueError:
                raise OIDCPostgresBoundaryConfigurationError(
                    f"OIDC {field} has a malformed URL authority"
                ) from None
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or (port is not None and not 1 <= port <= 65535)
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or (not allow_path and parsed.path not in ("", "/"))
            ):
                raise OIDCPostgresBoundaryConfigurationError(
                    f"OIDC {field} must be HTTPS without credentials, query or fragment"
                )

        _validate_https_url(issuer, "issuer", allow_path=True)
        _validate_https_url(jwks_url, "JWKS URL", allow_path=True)
        if not callable(getattr(membership_resolver, "is_active", None)):
            raise OIDCPostgresBoundaryConfigurationError("active tenant membership resolver is required")
        if not callable(getattr(assertion_signer, "issue", None)):
            raise OIDCPostgresBoundaryConfigurationError("PostgreSQL tenant assertion signer is required")
        if getattr(assertion_signer, "issuer", None) != issuer:
            raise OIDCPostgresBoundaryConfigurationError("assertion signer issuer must match OIDC issuer")
        if getattr(assertion_signer, "audience", None) != _POSTGRES_AUDIENCE:
            raise OIDCPostgresBoundaryConfigurationError("assertion signer audience is invalid")
        self.app = app
        self.issuer = issuer
        self.audience = audience
        self.tenant_claim = tenant_claim
        self.membership_resolver = membership_resolver
        self.assertion_signer = assertion_signer
        if jwks_client is None:
            try:
                import jwt
            except ImportError as exc:
                raise OIDCPostgresBoundaryConfigurationError("PyJWT dependency is unavailable") from exc
            jwks_client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=300, timeout=5)
        self.jwks_client = jwks_client

    @classmethod
    def from_environment(
        cls,
        app: Callable,
        *,
        membership_resolver: Any,
        assertion_signer: Any,
    ) -> "OIDCPostgresTenantBoundary":
        return cls(
            app,
            issuer=os.getenv("CONTROLADOR_OIDC_ISSUER", "").strip(),
            audience=os.getenv("CONTROLADOR_OIDC_AUDIENCE", "").strip(),
            jwks_url=os.getenv("CONTROLADOR_OIDC_JWKS_URL", "").strip(),
            tenant_claim=os.getenv("CONTROLADOR_OIDC_TENANT_CLAIM", "tenant_id").strip(),
            membership_resolver=membership_resolver,
            assertion_signer=assertion_signer,
        )

    def _authenticate(self, authorization: Any) -> tuple[str, str, str] | None:
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            return None
        token = authorization[7:].strip()
        if not token or len(token.encode("utf-8")) > _MAX_TOKEN_BYTES:
            return None
        try:
            import jwt

            signing_key = self.jwks_client.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=list(_ALLOWED_ALGORITHMS),
                audience=self.audience,
                issuer=self.issuer,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
                leeway=30,
            )
            subject = claims.get("sub")
            tenant = claims.get(self.tenant_claim)
            if not isinstance(subject, str) or not subject or not isinstance(tenant, str) or not tenant:
                return None
            if self.membership_resolver.is_active(
                issuer=self.issuer, tenant_id=tenant, subject_id=subject
            ) is not True:
                return None
            assertion = self.assertion_signer.issue(tenant_id=tenant, subject_id=subject)
            return tenant, subject, assertion
        except Exception:
            return None

    def __call__(self, environ: dict[str, Any], start_response: Callable) -> Iterable[bytes]:
        # Never trust identity values that may have been pre-seeded by an
        # upstream WSGI layer or test harness. This boundary is the sole issuer
        # of the trusted identity namespace, including on self-authenticated
        # route exceptions.
        for identity_key in (
            "REMOTE_USER",
            "controlador.tenant_id",
            "controlador.identity_verified",
            "controlador.identity_issuer",
        ):
            environ.pop(identity_key, None)

        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        path = str(environ.get("PATH_INFO", "/"))
        if method == "OPTIONS":
            return self.app(environ, start_response)
        # These exact routes have their own independent authentication inside
        # the application: minimal liveness, one-time OAuth state, TradingView
        # webhook secret, or MT5 relay token. Never broaden these path matches.
        if _is_self_authenticated_route(method, path):
            return self.app(environ, start_response)
        # The service-worker ACK is authenticated by its short-lived, owner-bound
        # receipt capability and exact HTTPS Origin inside TenantPushSubscriptionWSGI.
        # It intentionally has no foreground Bearer token. Keep this exception
        # restricted to the one POST route; every other request uses OIDC below.
        if method == "POST" and path == "/api/push/receipts/ack":
            return self.app(environ, start_response)
        identity = self._authenticate(environ.get("HTTP_AUTHORIZATION"))
        if identity is None:
            body = json.dumps(
                {"error": "OIDC access token inválido ou sem associação ativa", "execution_authorized": False}
            ).encode("utf-8")
            start_response(
                "401 Unauthorized",
                [
                    ("Content-Type", "application/json; charset=utf-8"),
                    ("Content-Length", str(len(body))),
                    ("Cache-Control", "no-store"),
                    ("WWW-Authenticate", "Bearer"),
                ],
            )
            return [body]

        tenant_id, subject_id, assertion = identity
        environ["REMOTE_USER"] = subject_id
        environ["controlador.tenant_id"] = tenant_id
        environ["controlador.identity_verified"] = True
        environ["controlador.identity_issuer"] = self.issuer

        # Cover eager DB work performed while the WSGI app is called.
        from security.postgres_tenant_context import postgres_tenant_assertion_scope

        try:
            with postgres_tenant_assertion_scope(assertion):
                iterable = self.app(environ, start_response)
        except Exception:
            raise
        # Cover lazy response generators; context is set/reset in their own iteration.
        return _ContextBoundIterable(iterable, assertion)
