"""Production OIDC JWT verifier using issuer discovery and rotating JWKS keys.

Configure CONTROLADOR_OIDC_ISSUER and CONTROLADOR_OIDC_AUDIENCE, then set
CONTROLADOR_OIDC_VERIFIER=security.oidc_jwks_verifier:verify_access_token.
JWKS hosts must match the issuer host unless explicitly allowlisted.
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from security.tenant_context import TenantContext


_ALLOWED_ALGORITHMS = ("RS256", "ES256")
_MAX_DOCUMENT_BYTES = 1_048_576
_DISCOVERY_TIMEOUT_SECONDS = 5
_JWKS_CACHE_SECONDS = 300


def _https_host(url: str) -> str:
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise RuntimeError("OIDC endpoint URL is invalid")
    parsed = urlsplit(url)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
    ):
        raise RuntimeError("OIDC discovery/JWKS endpoints must be HTTPS URLs without credentials")
    return parsed.hostname.lower()


def _allowed_hosts(issuer: str) -> set[str]:
    hosts = {_https_host(issuer)}
    configured = os.environ.get("CONTROLADOR_OIDC_ALLOWED_JWKS_HOSTS", "")
    for item in configured.split(","):
        host = item.strip().lower()
        if not host:
            continue
        if "/" in host or ":" in host or "@" in host or " " in host:
            raise RuntimeError("CONTROLADOR_OIDC_ALLOWED_JWKS_HOSTS contains an invalid host")
        hosts.add(host)
    return hosts


def _fetch_json(url: str, allowed_hosts: set[str]) -> dict[str, Any]:
    initial_host = _https_host(url)
    if initial_host not in allowed_hosts:
        raise RuntimeError("OIDC endpoint host is not allowlisted")
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "Controlador-Trade-OIDC/1.0",
        },
        method="GET",
    )
    with urlopen(request, timeout=_DISCOVERY_TIMEOUT_SECONDS) as response:
        final_host = _https_host(response.geturl())
        if final_host not in allowed_hosts:
            raise RuntimeError("OIDC endpoint redirected to a non-allowlisted host")
        payload = response.read(_MAX_DOCUMENT_BYTES + 1)
    if len(payload) > _MAX_DOCUMENT_BYTES:
        raise RuntimeError("OIDC discovery/JWKS document exceeds the size limit")
    try:
        decoded = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("OIDC discovery/JWKS document is not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise RuntimeError("OIDC discovery/JWKS document has an invalid shape")
    return decoded


class _AllowlistedPyJWKClient:
    """Lazy factory wrapper so the verifier controls JWKS fetch host and size."""

    def __new__(cls, jwks_uri: str, allowed_hosts: set[str]):
        try:
            from jwt import PyJWKClient
        except ImportError as exc:
            raise RuntimeError("PyJWT is required for production OIDC verification") from exc

        class Client(PyJWKClient):
            def fetch_data(self):
                document = _fetch_json(self.uri, allowed_hosts)
                if not isinstance(document.get("keys"), list) or not document["keys"]:
                    raise RuntimeError("OIDC JWKS document contains no signing keys")
                if len(document["keys"]) > 100:
                    raise RuntimeError("OIDC JWKS document contains too many keys")
                # Cache only successful fetches. A transient outage must not
                # clear the last known-good JWKS set.
                if self.jwk_set_cache is not None:
                    self.jwk_set_cache.put(document)
                return document

        return Client(
            jwks_uri,
            cache_keys=True,
            max_cached_keys=16,
            cache_jwk_set=True,
            lifespan=_JWKS_CACHE_SECONDS,
            timeout=_DISCOVERY_TIMEOUT_SECONDS,
        )


class OIDCJWTVerifier:
    def __init__(
        self,
        issuer: str,
        audience: str,
        *,
        discovery_fetcher=_fetch_json,
        jwks_client_factory=_AllowlistedPyJWKClient,
    ) -> None:
        self.issuer = issuer.strip() if isinstance(issuer, str) else ""
        self.audience = audience.strip() if isinstance(audience, str) else ""
        if not self.issuer or not self.audience:
            raise RuntimeError("CONTROLADOR_OIDC_ISSUER and AUDIENCE are required")
        self.allowed_hosts = _allowed_hosts(self.issuer)
        discovery_url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
        discovery = discovery_fetcher(discovery_url, self.allowed_hosts)
        if discovery.get("issuer") != self.issuer:
            raise RuntimeError("OIDC discovery issuer does not exactly match configured issuer")
        jwks_uri = discovery.get("jwks_uri")
        jwks_host = _https_host(jwks_uri)
        if jwks_host not in self.allowed_hosts:
            raise RuntimeError(
                "OIDC JWKS host differs from issuer; explicitly allowlist it if trusted"
            )
        self._jwks = jwks_client_factory(jwks_uri, self.allowed_hosts)

    def __call__(self, token: str) -> dict[str, Any]:
        try:
            import jwt
        except ImportError as exc:
            raise RuntimeError("PyJWT is required for production OIDC verification") from exc
        if not isinstance(token, str) or not token or len(token) > 16384:
            raise ValueError("invalid bearer token")
        header = jwt.get_unverified_header(token)
        algorithm = header.get("alg")
        if algorithm not in _ALLOWED_ALGORITHMS:
            raise ValueError("OIDC token algorithm is not allowed")
        if not isinstance(header.get("kid"), str) or not header["kid"]:
            raise ValueError("OIDC token key identifier is missing")
        signing_key = self._jwks.get_signing_key_from_jwt(token).key
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=list(_ALLOWED_ALGORITHMS),
            issuer=self.issuer,
            audience=self.audience,
            leeway=30,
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
        aud = claims.get("aud")
        if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != self.audience:
            raise ValueError("OIDC authorized party does not match configured audience")
        subject = claims.get("sub")
        tenant_id = claims.get("tenant_id")
        if not isinstance(subject, str) or not isinstance(tenant_id, str):
            raise ValueError("OIDC subject or tenant claim is missing")
        # Apply the same canonical constraints as the application's tenant boundary.
        context = TenantContext(tenant_id=tenant_id, subject_id=subject)
        if context.tenant_id != tenant_id or context.subject_id != subject:
            raise ValueError("OIDC tenant and subject claims must be canonical")
        return claims


_default_verifier: OIDCJWTVerifier | None = None
_default_config: tuple[str, str] | None = None
_default_lock = threading.RLock()


def verify_access_token(token: str) -> dict[str, Any]:
    """Environment-configured verifier callable for OIDCIdentityMiddleware."""
    global _default_verifier, _default_config
    issuer = os.environ.get("CONTROLADOR_OIDC_ISSUER", "").strip()
    audience = os.environ.get("CONTROLADOR_OIDC_AUDIENCE", "").strip()
    config = (issuer, audience)
    with _default_lock:
        if _default_verifier is None or _default_config != config:
            _default_verifier = OIDCJWTVerifier(issuer, audience)
            _default_config = config
        verifier = _default_verifier
    return verifier(token)
