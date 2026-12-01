from __future__ import annotations

import base64
import binascii
import json
import os
from collections.abc import Callable, Iterable
from typing import Any

from security.tenant_context import TenantContext
from security.postgres_tenant_assertion import PostgresTenantAssertionSigner
from security.postgres_tenant_context import postgres_tenant_assertion_scope


_ALLOWED_ALGORITHMS = ("RS256", "ES256")
_MAX_TOKEN_BYTES = 16_384
_POSTGRES_RLS_AUDIENCE = "controlador-postgres-rls"


class OIDCConfigurationError(RuntimeError):
    pass


class _ContextBoundIterable:
    """Keep the request ContextVar active until the WSGI response is consumed."""

    def __init__(self, iterable: Iterable[bytes], scope: Any) -> None:
        self._iterable = iterable
        self._scope = scope
        self._closed = False

    def __iter__(self):
        try:
            yield from self._iterable
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._iterable, "close", None)
            if callable(close):
                close()
        finally:
            self._scope.__exit__(None, None, None)


class OIDCIdentityMiddleware:
    """Verify OIDC and bind a short-lived signed PostgreSQL tenant assertion.

    The identity directory is resolved before the tenant-data assertion exists.
    Keep its connection factory separate from the restricted tenant-data factory.
    """

    def __init__(
        self,
        app: Callable,
        *,
        issuer: str,
        audience: str,
        jwks_url: str,
        tenant_claim: str = "tenant_id",
        jwks_client: Any | None = None,
        membership_resolver: Any | None = None,
        postgres_assertion_signer: PostgresTenantAssertionSigner | None = None,
    ) -> None:
        for value, field in (
            (issuer, "issuer"), (audience, "audience"),
            (jwks_url, "jwks_url"), (tenant_claim, "tenant_claim"),
        ):
            if not isinstance(value, str) or not value.strip():
                raise OIDCConfigurationError(f"OIDC {field} is required")
        if not jwks_url.startswith("https://"):
            raise OIDCConfigurationError("OIDC JWKS URL must use HTTPS")
        if not issuer.startswith("https://"):
            raise OIDCConfigurationError("OIDC issuer must use HTTPS")
        if membership_resolver is None or not callable(
            getattr(membership_resolver, "is_active", None)
        ):
            raise OIDCConfigurationError("provisioned tenant membership resolver is required")
        if getattr(membership_resolver, "separate_identity_role_configured", True) is not True:
            raise OIDCConfigurationError(
                "PostgreSQL OIDC membership lookup requires a separate read-only identity connection"
            )
        if postgres_assertion_signer is not None:
            if not isinstance(postgres_assertion_signer, PostgresTenantAssertionSigner):
                raise OIDCConfigurationError("PostgreSQL tenant assertion signer is invalid")
            if postgres_assertion_signer.issuer != issuer:
                raise OIDCConfigurationError("PostgreSQL assertion issuer must match verified OIDC issuer")
            if postgres_assertion_signer.audience != _POSTGRES_RLS_AUDIENCE:
                raise OIDCConfigurationError("PostgreSQL assertion audience is invalid")
        self.membership_resolver = membership_resolver
        self.postgres_assertion_signer = postgres_assertion_signer
        self.app = app
        self.issuer = issuer
        self.audience = audience
        self.tenant_claim = tenant_claim
        if jwks_client is None:
            try:
                import jwt
            except ImportError as exc:
                raise OIDCConfigurationError("PyJWT dependency is unavailable") from exc
            jwks_client = jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=300, timeout=5)
        self.jwks_client = jwks_client

    @classmethod
    def from_environment(cls, app: Callable, *, membership_resolver: Any) -> "OIDCIdentityMiddleware":
        issuer = os.getenv("CONTROLADOR_OIDC_ISSUER", "").strip()
        signer = None
        rls_required = os.getenv("CONTROLADOR_POSTGRES_RLS_REQUIRED", "").strip().lower() in {
            "1", "true", "yes",
        }
        if rls_required:
            key_id = os.getenv("CONTROLADOR_POSTGRES_RLS_KEY_ID", "").strip()
            encoded_secret = os.getenv("CONTROLADOR_POSTGRES_RLS_SIGNING_KEY_B64", "").strip()
            if not key_id or not encoded_secret:
                raise OIDCConfigurationError(
                    "PostgreSQL RLS is required but its signing key is not provisioned"
                )
            try:
                secret = base64.b64decode(encoded_secret, validate=True)
                signer = PostgresTenantAssertionSigner(
                    key_id=key_id,
                    secret=secret,
                    audience=_POSTGRES_RLS_AUDIENCE,
                    issuer=issuer,
                    ttl_seconds=300,
                )
            except (ValueError, binascii.Error) as exc:
                raise OIDCConfigurationError("PostgreSQL RLS signing key configuration is invalid") from exc
        return cls(
            app,
            issuer=issuer,
            audience=os.getenv("CONTROLADOR_OIDC_AUDIENCE", "").strip(),
            jwks_url=os.getenv("CONTROLADOR_OIDC_JWKS_URL", "").strip(),
            tenant_claim=os.getenv("CONTROLADOR_OIDC_TENANT_CLAIM", "tenant_id").strip(),
            membership_resolver=membership_resolver,
            postgres_assertion_signer=signer,
        )

    def _verified_context(self, authorization: Any) -> TenantContext | None:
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
        except Exception:
            return None
        subject = claims.get("sub")
        tenant = claims.get(self.tenant_claim)
        if not isinstance(subject, str) or not isinstance(tenant, str):
            return None
        try:
            context = TenantContext(tenant_id=tenant, subject_id=subject)
            if self.membership_resolver.is_active(
                issuer=self.issuer,
                tenant_id=context.tenant_id,
                subject_id=context.subject_id,
            ) is not True:
                return None
            return context
        except Exception:
            return None

    def __call__(self, environ: dict[str, Any], start_response: Callable) -> Iterable[bytes]:
        if environ.get("REQUEST_METHOD") == "OPTIONS":
            return self.app(environ, start_response)
        context = self._verified_context(environ.get("HTTP_AUTHORIZATION"))
        if context is None:
            body = json.dumps({
                "error": "OIDC access token inválido ou ausente",
                "execution_authorized": False,
            }).encode("utf-8")
            start_response("401 Unauthorized", [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
                ("WWW-Authenticate", "Bearer"),
            ])
            return [body]
        environ["REMOTE_USER"] = context.subject_id
        environ["controlador.tenant_id"] = context.tenant_id
        environ["controlador.identity_verified"] = True
        if self.postgres_assertion_signer is None:
            return self.app(environ, start_response)
        assertion = self.postgres_assertion_signer.issue(
            tenant_id=context.tenant_id, subject_id=context.subject_id
        )
        scope = postgres_tenant_assertion_scope(assertion)
        scope.__enter__()
        try:
            response = self.app(environ, start_response)
        except BaseException as exc:
            scope.__exit__(type(exc), exc, exc.__traceback__)
            raise
        return _ContextBoundIterable(response, scope)
