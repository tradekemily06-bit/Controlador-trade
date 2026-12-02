from __future__ import annotations

from types import SimpleNamespace

import pytest

from security.oidc_wsgi_middleware import (
    OIDCIdentityMiddleware,
    build_oidc_identity_middleware_from_environment,
)


class _JWKS:
    def get_signing_key_from_jwt(self, token):
        assert token == "signed.jwt.token"
        return SimpleNamespace(key="verified-public-key")


class _JWT:
    def __init__(self, claims=None, error=None):
        self.claims = claims or {}
        self.error = error
        self.calls = []

    def decode(self, token, key, **kwargs):
        self.calls.append((token, key, kwargs))
        if self.error is not None:
            raise self.error
        return self.claims


def _app(environ, start_response):
    start_response("200 OK", [])
    return [b"ok"]


def test_verified_oidc_claims_are_injected_and_client_identity_values_replaced():
    jwt = _JWT({
        "iss": "https://identity.example/tenant",
        "aud": "controlador-api",
        "sub": "alice",
        "tenant_id": "tenant-a",
        "exp": 2000000000,
    })
    middleware = OIDCIdentityMiddleware(
        _app,
        issuer="https://identity.example/tenant",
        audience="controlador-api",
        jwks_client=_JWKS(),
        jwt_module=jwt,
    )
    environ = {
        "HTTP_AUTHORIZATION": "Bearer signed.jwt.token",
        "controlador.identity_verified": True,
        "controlador.identity_issuer": "https://attacker.example",
        "controlador.tenant_id": "tenant-attacker",
        "REMOTE_USER": "attacker",
    }
    response = []
    result = middleware(environ, lambda status, headers: response.append(status))

    assert result == [b"ok"]
    assert response == ["200 OK"]
    assert environ["controlador.identity_verified"] is True
    assert environ["controlador.identity_issuer"] == "https://identity.example/tenant"
    assert environ["controlador.tenant_id"] == "tenant-a"
    assert environ["REMOTE_USER"] == "alice"
    assert jwt.calls[0][2]["algorithms"] == ["RS256", "ES256"]
    assert jwt.calls[0][2]["audience"] == "controlador-api"
    assert jwt.calls[0][2]["issuer"] == "https://identity.example/tenant"
    assert jwt.calls[0][2]["options"]["require"] == ["exp", "iss", "sub", "aud"]


def test_invalid_signature_or_claims_clear_all_identity_context():
    jwt = _JWT(error=ValueError("sensitive verifier failure"))
    middleware = OIDCIdentityMiddleware(
        _app,
        issuer="https://identity.example",
        audience="controlador-api",
        jwks_client=_JWKS(),
        jwt_module=jwt,
    )
    environ = {
        "HTTP_AUTHORIZATION": "Bearer signed.jwt.token",
        "controlador.identity_verified": True,
        "controlador.identity_issuer": "https://identity.example",
        "controlador.tenant_id": "tenant-a",
        "REMOTE_USER": "alice",
    }
    middleware(environ, lambda status, headers: None)
    assert "controlador.identity_verified" not in environ
    assert "controlador.identity_issuer" not in environ
    assert "controlador.tenant_id" not in environ
    assert "REMOTE_USER" not in environ


def test_missing_token_clears_prepopulated_identity_values():
    middleware = OIDCIdentityMiddleware(
        _app,
        issuer="https://identity.example",
        audience="controlador-api",
        jwks_client=_JWKS(),
        jwt_module=_JWT(),
    )
    environ = {
        "controlador.identity_verified": True,
        "controlador.identity_issuer": "https://identity.example",
        "controlador.tenant_id": "tenant-a",
        "REMOTE_USER": "alice",
    }
    middleware(environ, lambda status, headers: None)
    assert not any(key.startswith("controlador.identity_") for key in environ)
    assert "controlador.tenant_id" not in environ
    assert "REMOTE_USER" not in environ


def test_tenant_claim_must_be_a_valid_nonempty_string():
    jwt = _JWT({
        "iss": "https://identity.example",
        "aud": "controlador-api",
        "sub": "alice",
        "tenant_id": ["tenant-a"],
        "exp": 2000000000,
    })
    middleware = OIDCIdentityMiddleware(
        _app,
        issuer="https://identity.example",
        audience="controlador-api",
        jwks_client=_JWKS(),
        jwt_module=jwt,
    )
    environ = {"HTTP_AUTHORIZATION": "Bearer signed.jwt.token"}
    middleware(environ, lambda status, headers: None)
    assert "controlador.identity_verified" not in environ


def test_oidc_issuer_rejects_malformed_port():
    with pytest.raises(ValueError, match="HTTPS"):
        OIDCIdentityMiddleware(
            _app,
            issuer="https://identity.example:invalid",
            audience="controlador-api",
            jwks_client=_JWKS(),
            jwt_module=_JWT(),
        )


def test_remote_environment_requires_explicit_oidc_configuration(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    monkeypatch.delenv("CONTROLADOR_OIDC_ISSUER", raising=False)
    monkeypatch.delenv("CONTROLADOR_OIDC_AUDIENCE", raising=False)
    monkeypatch.delenv("CONTROLADOR_OIDC_JWKS_URL", raising=False)
    with pytest.raises(RuntimeError, match="CONTROLADOR_OIDC_ISSUER"):
        build_oidc_identity_middleware_from_environment(_app)


def test_jwks_url_must_be_https(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    monkeypatch.setenv("CONTROLADOR_OIDC_ISSUER", "https://identity.example")
    monkeypatch.setenv("CONTROLADOR_OIDC_AUDIENCE", "controlador-api")
    monkeypatch.setenv("CONTROLADOR_OIDC_JWKS_URL", "http://identity.example/jwks")
    with pytest.raises(RuntimeError, match="must be HTTPS"):
        build_oidc_identity_middleware_from_environment(_app)


def test_local_mode_does_not_wrap_or_require_oidc(monkeypatch):
    monkeypatch.delenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", raising=False)
    assert build_oidc_identity_middleware_from_environment(_app) is _app
