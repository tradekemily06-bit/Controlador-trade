from __future__ import annotations

"""Strict OIDC JWT verification boundary for remote standalone deployments.

This middleware is intentionally opt-in and does not change the current local
single-user runtime. It trusts only a bearer token whose RS256 signature is
verified against the configured HTTPS JWKS endpoint and whose issuer,
audience, time claims, subject, tenant and role are validated.
"""

from dataclasses import dataclass
import json
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import jwt
from jwt import PyJWKClient

from saas.contracts import SaaSRole


class OIDCAuthenticationError(ValueError):
    """Raised when a bearer token cannot establish a trusted identity."""


@dataclass(frozen=True)
class OIDCConfiguration:
    issuer: str
    audience: str
    jwks_url: str
    tenant_claim: str = "tenant_id"
    role_claim: str = "role"
    leeway_seconds: int = 30
    max_token_bytes: int = 16_384

    def __post_init__(self) -> None:
        if not all(isinstance(value, str) for value in (
            self.issuer, self.audience, self.jwks_url, self.tenant_claim, self.role_claim
        )):
            raise ValueError("OIDC configuration values must be strings")
        issuer = self.issuer.strip()
        audience = self.audience.strip()
        jwks_url = self.jwks_url.strip()
        tenant_claim = self.tenant_claim.strip()
        role_claim = self.role_claim.strip()
        if not issuer or not audience or not tenant_claim or not role_claim:
            raise ValueError("OIDC issuer, audience and claim names are required")
        issuer_url = urlparse(issuer)
        jwks_parsed = urlparse(jwks_url)
        for parsed, label in ((issuer_url, "issuer"), (jwks_parsed, "JWKS URL")):
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError(f"OIDC {label} must be an HTTPS URL")
        if issuer_url.fragment or jwks_parsed.fragment:
            raise ValueError("OIDC issuer and JWKS URL must not contain fragments")
        if (not isinstance(self.leeway_seconds, int) or isinstance(self.leeway_seconds, bool)
                or not 0 <= self.leeway_seconds <= 120):
            raise ValueError("OIDC leeway must be an integer from 0 to 120 seconds")
        if (not isinstance(self.max_token_bytes, int) or isinstance(self.max_token_bytes, bool)
                or not 1024 <= self.max_token_bytes <= 65_536):
            raise ValueError("OIDC token size limit must be from 1024 to 65536 bytes")
        object.__setattr__(self, "issuer", issuer)
        object.__setattr__(self, "audience", audience)
        object.__setattr__(self, "jwks_url", jwks_url)
        object.__setattr__(self, "tenant_claim", tenant_claim)
        object.__setattr__(self, "role_claim", role_claim)


class OIDCJWTVerifier:
    """Verifies RS256 OIDC access/ID tokens and extracts a minimal tenant identity."""

    def __init__(self, configuration: OIDCConfiguration, *, jwks_client: Any | None = None) -> None:
        self.configuration = configuration
        self._jwks_client = jwks_client or PyJWKClient(
            configuration.jwks_url,
            cache_jwk_set=True,
            cache_keys=True,
            lifespan=300,
            timeout=5,
        )

    @staticmethod
    def _required_string(claims: dict[str, Any], name: str, *, maximum: int = 256) -> str:
        value = claims.get(name)
        if not isinstance(value, str):
            raise OIDCAuthenticationError(f"required claim {name} is missing or invalid")
        value = value.strip()
        if not value or len(value) > maximum or any(ord(char) < 32 for char in value):
            raise OIDCAuthenticationError(f"required claim {name} is missing or invalid")
        return value

    def verify(self, token: str) -> dict[str, str]:
        if not isinstance(token, str) or not token or len(token.encode("utf-8")) > self.configuration.max_token_bytes:
            raise OIDCAuthenticationError("bearer token is missing or exceeds the size limit")
        try:
            signing_key = self._jwks_client.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=["RS256"],
                audience=self.configuration.audience,
                issuer=self.configuration.issuer,
                leeway=self.configuration.leeway_seconds,
                options={
                    "require": ["exp", "iat", "iss", "aud", "sub"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
            subject = self._required_string(claims, "sub")
            tenant = self._required_string(claims, self.configuration.tenant_claim)
            role_value = self._required_string(claims, self.configuration.role_claim, maximum=32).upper()
            role = SaaSRole(role_value)
        except OIDCAuthenticationError:
            raise
        except Exception as exc:
            # Do not expose parsing, key lookup or signature details to callers.
            raise OIDCAuthenticationError("bearer token verification failed") from exc
        return {"subject_id": subject, "tenant_id": tenant, "role": role.value}


class OIDCWSGIMiddleware:
    """Populate trusted WSGI identity only after cryptographic token verification.

    Any upstream/client-provided values under the private identity keys are
    discarded before verification. The middleware never trusts X-Tenant-ID,
    X-User-ID, REMOTE_USER or pre-existing identity flags from the request.
    """

    IDENTITY_VERIFIED = "controlador.identity_verified"
    TENANT_ID = "controlador.tenant_id"
    ROLE = "controlador.role"

    def __init__(self, app: Callable[..., Any], verifier: OIDCJWTVerifier) -> None:
        self.app = app
        self.verifier = verifier

    def __call__(self, environ: dict[str, Any], start_response: Callable[..., Any]) -> Iterable[bytes]:
        for key in (self.IDENTITY_VERIFIED, self.TENANT_ID, self.ROLE, "REMOTE_USER"):
            environ.pop(key, None)
        authorization = environ.get("HTTP_AUTHORIZATION", "")
        if not isinstance(authorization, str) or not authorization.startswith("Bearer "):
            return self._unauthorized(start_response)
        token = authorization[7:].strip()
        try:
            identity = self.verifier.verify(token)
        except OIDCAuthenticationError:
            return self._unauthorized(start_response)
        environ[self.IDENTITY_VERIFIED] = True
        environ[self.TENANT_ID] = identity["tenant_id"]
        environ[self.ROLE] = identity["role"]
        environ["REMOTE_USER"] = identity["subject_id"]
        return self.app(environ, start_response)

    @staticmethod
    def _unauthorized(start_response: Callable[..., Any]) -> list[bytes]:
        body = b'{"error":"unauthorized"}'
        start_response(
            "401 Unauthorized",
            [("Content-Type", "application/json"), ("Content-Length", str(len(body))),
             ("WWW-Authenticate", "Bearer")],
        )
        return [body]


class OIDCIdentityScopeMiddleware:
    """Bind a single-user legacy application to one verified OIDC principal.

    The current WSGI application owns process-global single-user repositories.
    This guard deliberately prevents it from being mistaken for a multi-tenant
    API: only one configured tenant, subject and role may reach those routes.
    """

    def __init__(
        self,
        app: Callable[..., Any],
        *,
        tenant_id: str,
        subject_id: str,
        required_role: str = "OWNER",
    ) -> None:
        if not callable(app):
            raise ValueError("WSGI app is required")
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("allowed tenant id is required")
        if not isinstance(subject_id, str) or not subject_id.strip():
            raise ValueError("allowed subject id is required")
        role = required_role.strip().upper() if isinstance(required_role, str) else ""
        if role not in {item.value for item in SaaSRole}:
            raise ValueError("required role is invalid")
        self.app = app
        self.tenant_id = tenant_id.strip()
        self.subject_id = subject_id.strip()
        self.required_role = role

    def __call__(
        self, environ: dict[str, Any], start_response: Callable[..., Any]
    ) -> Iterable[bytes]:
        if environ.get(OIDCWSGIMiddleware.IDENTITY_VERIFIED) is not True:
            return self._respond(start_response, "401 Unauthorized", "unauthorized")
        if (
            environ.get(OIDCWSGIMiddleware.TENANT_ID) != self.tenant_id
            or environ.get("REMOTE_USER") != self.subject_id
            or environ.get(OIDCWSGIMiddleware.ROLE) != self.required_role
        ):
            return self._respond(start_response, "403 Forbidden", "forbidden")
        return self.app(environ, start_response)

    @staticmethod
    def _respond(
        start_response: Callable[..., Any], status: str, error: str
    ) -> list[bytes]:
        body = json.dumps({"error": error}).encode("utf-8")
        start_response(
            status,
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(body))),
            ],
        )
        return [body]
