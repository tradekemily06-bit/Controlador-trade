from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterable
from typing import Any

from security.tenant_context import TenantContext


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
        ) or not callable(getattr(membership_resolver, "roles_for", None)):
            raise OIDCConfigurationError("provisioned tenant membership and role resolver is required")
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
        return cls(
            app,
            issuer=os.getenv("CONTROLADOR_OIDC_ISSUER", "").strip(),
            audience=os.getenv("CONTROLADOR_OIDC_AUDIENCE", "").strip(),
            jwks_url=os.getenv("CONTROLADOR_OIDC_JWKS_URL", "").strip(),
            tenant_claim=os.getenv("CONTROLADOR_OIDC_TENANT_CLAIM", "tenant_id").strip(),
            membership_resolver=membership_resolver,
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
        roles = None
        if context is not None:
            try:
                roles = self.membership_resolver.roles_for(
                    issuer=self.issuer,
                    tenant_id=context.tenant_id,
                    subject_id=context.subject_id,
                )
                allowed_roles = {"admin", "member", "viewer", "operator"}
                if (
                    not isinstance(roles, (tuple, list))
                    or not roles
                    or any(not isinstance(role, str) or role not in allowed_roles for role in roles)
                ):
                    context = None
                else:
                    roles = tuple(sorted(set(roles)))
            except Exception:
                context = None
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
        environ["controlador.roles"] = roles
        return self.app(environ, start_response)
