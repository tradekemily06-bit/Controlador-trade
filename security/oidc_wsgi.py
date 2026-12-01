from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from typing import Any

from security.tenant_context import TenantContext
from security.postgres_tenant_assertion import PostgresTenantAssertionSigner, TenantAssertionError
from security.postgres_tenant_context import postgres_tenant_assertion_scope


_ALLOWED_ALGORITHMS = ("RS256", "ES256")
_MAX_TOKEN_BYTES = 16_384


class OIDCConfigurationError(RuntimeError):
    pass


class OIDCIdentityMiddleware:
    """Verify OIDC JWT access tokens and inject trusted WSGI identity claims.

    Only validated signature, issuer, audience and temporal claims can produce
    a TenantContext. HTTP_X_* identity headers are never read.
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
        tenant_assertion_signer: PostgresTenantAssertionSigner | None = None,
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
        if tenant_assertion_signer is not None and tenant_assertion_signer.issuer != issuer:
            raise OIDCConfigurationError('PostgreSQL tenant assertion issuer must match verified OIDC issuer')
        self.tenant_assertion_signer = tenant_assertion_signer
        self.membership_resolver = membership_resolver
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
        issuer = os.getenv('CONTROLADOR_OIDC_ISSUER', '').strip()
        key_id = os.getenv('CONTROLADOR_POSTGRES_RLS_KEY_ID', '').strip()
        key_hex = os.getenv('CONTROLADOR_POSTGRES_RLS_KEY_HEX', '').strip()
        signer = None
        if key_id or key_hex:
            if not key_id or not key_hex:
                raise OIDCConfigurationError('PostgreSQL RLS key id and secret must be configured together')
            try:
                secret = bytes.fromhex(key_hex)
                signer = PostgresTenantAssertionSigner(
                    key_id=key_id, secret=secret,
                    audience='controlador-postgres-rls', issuer=issuer, ttl_seconds=60,
                )
            except (ValueError, TenantAssertionError) as exc:
                raise OIDCConfigurationError('PostgreSQL RLS signer configuration is invalid') from exc
        return cls(
            app,
            issuer=issuer,
            audience=os.getenv("CONTROLADOR_OIDC_AUDIENCE", "").strip(),
            jwks_url=os.getenv("CONTROLADOR_OIDC_JWKS_URL", "").strip(),
            tenant_claim=os.getenv("CONTROLADOR_OIDC_TENANT_CLAIM", "tenant_id").strip(),
            membership_resolver=membership_resolver,
            tenant_assertion_signer=signer,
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
        # Browser preflight carries no application data and is handled by the API.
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
        # These WSGI keys are written only after cryptographic validation.
        environ["REMOTE_USER"] = context.subject_id
        environ["controlador.tenant_id"] = context.tenant_id
        environ["controlador.identity_verified"] = True
        if self.tenant_assertion_signer is None:
            return self.app(environ, start_response)
        try:
            assertion = self.tenant_assertion_signer.issue(
                tenant_id=context.tenant_id, subject_id=context.subject_id
            )
            # The assertion stays in a request/task-local ContextVar and is never
            # copied into HTTP headers, response bodies, logs, or browser state.
            with postgres_tenant_assertion_scope(assertion):
                return self.app(environ, start_response)
        except Exception:
            body = json.dumps({
                'error': 'não foi possível estabelecer o escopo seguro do banco',
                'execution_authorized': False,
            }).encode('utf-8')
            start_response('503 Service Unavailable', [
                ('Content-Type', 'application/json; charset=utf-8'),
                ('Content-Length', str(len(body))),
                ('Cache-Control', 'no-store'),
            ])
            return [body]
