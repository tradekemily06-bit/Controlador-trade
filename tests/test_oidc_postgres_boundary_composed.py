from __future__ import annotations

import sys
from types import SimpleNamespace

from security.oidc_postgres_boundary import OIDCPostgresTenantBoundary
from standalone_app import _authorized


ISSUER = "https://identity.example/tenant"
AUDIENCE = "controlador-api"


class FakeJWKS:
    def get_signing_key_from_jwt(self, token):
        assert token == "signed.jwt"
        return SimpleNamespace(key="verified-public-key")


class FakeMembership:
    def __init__(self):
        self.calls = []

    def is_active(self, *, issuer, tenant_id, subject_id):
        self.calls.append((issuer, tenant_id, subject_id))
        return True


class FakeAssertionSigner:
    issuer = ISSUER
    audience = "controlador-postgres-rls"

    def issue(self, *, tenant_id, subject_id):
        assert (tenant_id, subject_id) == ("tenant-a", "alice")
        return "header.payload"


def test_postgres_oidc_boundary_supplies_verified_issuer_to_standalone_authorization(monkeypatch):
    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    claims = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "alice",
        "tenant_id": "tenant-a",
        "iat": 1_999_999_900,
        "exp": 2_000_000_000,
    }
    def decode(token, key, **kwargs):
        assert token == "signed.jwt"
        assert key == "verified-public-key"
        assert kwargs["algorithms"] == ["RS256", "ES256"]
        assert kwargs["audience"] == AUDIENCE
        assert kwargs["issuer"] == ISSUER
        assert kwargs["options"]["require"] == ["exp", "iat", "iss", "aud", "sub"]
        return claims

    fake_jwt = SimpleNamespace(decode=decode)
    monkeypatch.setitem(sys.modules, "jwt", fake_jwt)

    membership = FakeMembership()
    runtime = SimpleNamespace(tenant_membership_resolver=membership)

    def app(environ, start_response):
        authorized, reason = _authorized(environ, runtime)
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [f"{authorized}:{reason}".encode("utf-8")]

    boundary = OIDCPostgresTenantBoundary(
        app,
        issuer=ISSUER,
        audience=AUDIENCE,
        jwks_url="https://identity.example/jwks",
        membership_resolver=membership,
        assertion_signer=FakeAssertionSigner(),
        jwks_client=FakeJWKS(),
    )
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": "/api/user/preferences",
        "REMOTE_ADDR": "203.0.113.10",
        "HTTP_AUTHORIZATION": "Bearer signed.jwt",
    }
    response_status = []
    iterable = boundary(environ, lambda status, headers: response_status.append(status))
    body = b"".join(iterable)

    assert response_status == ["200 OK"]
    assert body == b"True:trusted_identity"
    assert environ["controlador.identity_verified"] is True
    assert environ["controlador.identity_issuer"] == ISSUER
    assert environ["controlador.tenant_id"] == "tenant-a"
    assert environ["REMOTE_USER"] == "alice"
    # The boundary verifies membership before the app, and the app's own
    # authorization guard independently confirms that membership is still active.
    assert membership.calls == [
        (ISSUER, "tenant-a", "alice"),
        (ISSUER, "tenant-a", "alice"),
    ]
