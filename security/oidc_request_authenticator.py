"""Fail-closed OIDC bearer verification for the standalone WSGI API.

Tenant authorization is resolved from the operator-provisioned membership
store after cryptographic token verification. Client-supplied tenant headers
and unverified claims are never used as identity.
"""
from __future__ import annotations

import os
from typing import Any, Mapping


class OIDCConfigurationError(RuntimeError):
    pass


class OIDCRequestAuthenticator:
    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str,
        tenant_claim: str = "tenant_id",
        leeway_seconds: int = 30,
        jwks_client: Any = None,
    ) -> None:
        if not isinstance(issuer, str) or not issuer.startswith("https://"):
            raise OIDCConfigurationError("OIDC issuer must be HTTPS")
        if not isinstance(audience, str) or not audience.strip():
            raise OIDCConfigurationError("OIDC audience is required")
        if not isinstance(jwks_url, str) or not jwks_url.startswith("https://"):
            raise OIDCConfigurationError("OIDC JWKS URL must be HTTPS")
        if not isinstance(tenant_claim, str) or not tenant_claim.replace("_", "").isalnum():
            raise OIDCConfigurationError("OIDC tenant claim name is invalid")
        if isinstance(leeway_seconds, bool) or not isinstance(leeway_seconds, int) or not 0 <= leeway_seconds <= 120:
            raise OIDCConfigurationError("OIDC clock leeway must be between 0 and 120 seconds")
        self.issuer = issuer
        self.audience = audience
        self.jwks_url = jwks_url
        self.tenant_claim = tenant_claim
        self.leeway_seconds = leeway_seconds
        self._jwks_client = jwks_client

    @classmethod
    def from_environment(cls) -> "OIDCRequestAuthenticator":
        issuer = os.getenv("CONTROLADOR_OIDC_ISSUER", "").strip()
        audience = os.getenv("CONTROLADOR_OIDC_AUDIENCE", "").strip()
        jwks_url = os.getenv("CONTROLADOR_OIDC_JWKS_URL", "").strip()
        tenant_claim = os.getenv("CONTROLADOR_OIDC_TENANT_CLAIM", "tenant_id").strip()
        if not issuer or not audience or not jwks_url:
            raise OIDCConfigurationError(
                "CONTROLADOR_OIDC_ISSUER, CONTROLADOR_OIDC_AUDIENCE e CONTROLADOR_OIDC_JWKS_URL são obrigatórios"
            )
        return cls(issuer=issuer, audience=audience, jwks_url=jwks_url, tenant_claim=tenant_claim)

    def _client(self):
        if self._jwks_client is None:
            try:
                from jwt import PyJWKClient
            except ImportError as exc:
                raise OIDCConfigurationError("PyJWT com suporte crypto é obrigatório para OIDC") from exc
            self._jwks_client = PyJWKClient(
                self.jwks_url,
                cache_jwk_set=True,
                lifespan=300,
                cache_keys=True,
                max_cached_keys=16,
                timeout=5,
            )
        return self._jwks_client

    @staticmethod
    def _bearer(environ: Mapping[str, Any]) -> str:
        authorization = environ.get("HTTP_AUTHORIZATION")
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            raise PermissionError("bearer OIDC obrigatório")
        token = authorization[7:].strip()
        if not token or len(token) > 16384 or any(ch.isspace() for ch in token):
            raise PermissionError("token OIDC inválido")
        return token

    def authenticate(self, environ: dict[str, Any], membership_resolver: Any) -> tuple[str, str]:
        if membership_resolver is None or not callable(getattr(membership_resolver, "is_active", None)):
            raise PermissionError("diretório de associação multiusuário indisponível")
        token = self._bearer(environ)
        try:
            import jwt
            signing_key = self._client().get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={
                    "require": ["exp", "iat", "sub", "iss", "aud"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except Exception as exc:
            raise PermissionError("token OIDC inválido ou não verificável") from exc

        subject = claims.get("sub")
        tenant_id = claims.get(self.tenant_claim)
        if not isinstance(subject, str) or not subject.strip() or len(subject) > 256:
            raise PermissionError("subject OIDC inválido")
        if not isinstance(tenant_id, str) or not tenant_id.strip() or len(tenant_id) > 256:
            raise PermissionError("tenant OIDC inválido")
        try:
            active = membership_resolver.is_active(
                issuer=self.issuer,
                tenant_id=tenant_id,
                subject_id=subject,
            )
        except Exception as exc:
            raise PermissionError("não foi possível verificar a associação do usuário") from exc
        if active is not True:
            raise PermissionError("usuário não possui associação ativa nesse tenant")

        # Private WSGI attributes are written only after JWT and membership checks.
        environ["REMOTE_USER"] = subject
        environ["controlador.tenant_id"] = tenant_id
        environ["controlador.identity_verified"] = True
        environ["controlador.identity_issuer"] = self.issuer
        return tenant_id, subject
