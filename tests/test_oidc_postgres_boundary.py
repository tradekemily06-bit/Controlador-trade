import sys
from types import SimpleNamespace

import pytest

from security.oidc_postgres_boundary import (
    OIDCPostgresBoundaryConfigurationError,
    OIDCPostgresTenantBoundary,
)


class _MembershipResolver:
    def is_active(self, **kwargs):
        return True


class _AssertionSigner:
    issuer = "https://identity.example.test/tenant"
    audience = "controlador-postgres-rls"

    def issue(self, **kwargs):
        return "signed-assertion"


class _JwksClient:
    def get_signing_key_from_jwt(self, token):
        raise AssertionError("authentication is not part of constructor validation")


@pytest.mark.parametrize(
    ("issuer", "jwks_url"),
    [
        ("http://identity.example.test", "https://identity.example.test/jwks"),
        ("https://user:secret@identity.example.test", "https://identity.example.test/jwks"),
        ("https://identity.example.test?tenant=unsafe", "https://identity.example.test/jwks"),
        ("https://identity.example.test#fragment", "https://identity.example.test/jwks"),
        ("https://identity.example.test:99999", "https://identity.example.test/jwks"),
        ("https://identity.example.test", "http://identity.example.test/jwks"),
        ("https://identity.example.test", "https://user:secret@identity.example.test/jwks"),
        ("https://identity.example.test", "https://identity.example.test/jwks?token=unsafe"),
        ("https://identity.example.test", "https://identity.example.test/jwks#fragment"),
        ("https://identity.example.test", "https://identity.example.test:99999/jwks"),
    ],
)
def test_boundary_rejects_insecure_or_ambiguous_issuer_and_jwks_urls(issuer, jwks_url):
    signer = _AssertionSigner()
    signer.issuer = issuer

    with pytest.raises(OIDCPostgresBoundaryConfigurationError):
        OIDCPostgresTenantBoundary(
            lambda environ, start_response: [],
            issuer=issuer,
            audience="controlador-api",
            jwks_url=jwks_url,
            membership_resolver=_MembershipResolver(),
            assertion_signer=signer,
            jwks_client=_JwksClient(),
        )


def test_boundary_accepts_https_issuer_and_jwks_urls_with_paths():
    issuer = "https://identity.example.test/tenant"
    signer = _AssertionSigner()
    signer.issuer = issuer

    boundary = OIDCPostgresTenantBoundary(
        lambda environ, start_response: [],
        issuer=issuer,
        audience="controlador-api",
        jwks_url="https://identity.example.test/keys/jwks.json",
        membership_resolver=_MembershipResolver(),
        assertion_signer=signer,
        jwks_client=_JwksClient(),
    )

    assert boundary.issuer == issuer
    assert boundary.audience == "controlador-api"



def test_boundary_injects_verified_issuer_and_clears_preseeded_identity(monkeypatch):
    issuer = "https://identity.example.test/tenant"
    signer = _AssertionSigner()
    signer.issuer = issuer
    captured = {}

    def app(environ, start_response):
        captured.update({
            key: environ.get(key)
            for key in (
                "REMOTE_USER",
                "controlador.tenant_id",
                "controlador.identity_verified",
                "controlador.identity_issuer",
            )
        })
        start_response("200 OK", [])
        return [b"ok"]

    monkeypatch.setitem(
        sys.modules,
        "jwt",
        SimpleNamespace(
            decode=lambda token, key, **kwargs: {
                "sub": "subject-1",
                "tenant_id": "tenant-1",
                "iss": issuer,
                "aud": "controlador-api",
            }
        ),
    )
    boundary = OIDCPostgresTenantBoundary(
        app,
        issuer=issuer,
        audience="controlador-api",
        jwks_url="https://identity.example.test/jwks",
        membership_resolver=_MembershipResolver(),
        assertion_signer=signer,
        jwks_client=SimpleNamespace(
            get_signing_key_from_jwt=lambda token: SimpleNamespace(key="verified-key")
        ),
    )
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/api/private",
        "HTTP_AUTHORIZATION": "Bearer signed-token",
        "REMOTE_USER": "attacker-subject",
        "controlador.tenant_id": "attacker-tenant",
        "controlador.identity_verified": True,
        "controlador.identity_issuer": "https://attacker.example",
    }

    response = boundary(environ, lambda status, headers: None)

    assert list(response) == [b"ok"]
    assert captured == {
        "REMOTE_USER": "subject-1",
        "controlador.tenant_id": "tenant-1",
        "controlador.identity_verified": True,
        "controlador.identity_issuer": issuer,
    }


def test_self_authenticated_routes_do_not_inherit_preseeded_trusted_identity():
    captured = {}

    def app(environ, start_response):
        captured.update(environ)
        start_response("200 OK", [])
        return [b"ok"]

    boundary = OIDCPostgresTenantBoundary(
        app,
        issuer=_AssertionSigner.issuer,
        audience="controlador-api",
        jwks_url="https://identity.example.test/jwks",
        membership_resolver=_MembershipResolver(),
        assertion_signer=_AssertionSigner(),
        jwks_client=_JwksClient(),
    )
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/api/health/live",
        "REMOTE_USER": "attacker-subject",
        "controlador.tenant_id": "attacker-tenant",
        "controlador.identity_verified": True,
        "controlador.identity_issuer": "https://attacker.example",
    }

    response = boundary(environ, lambda status, headers: None)

    assert response == [b"ok"]
    assert "REMOTE_USER" not in captured
    assert "controlador.tenant_id" not in captured
    assert "controlador.identity_verified" not in captured
    assert "controlador.identity_issuer" not in captured
