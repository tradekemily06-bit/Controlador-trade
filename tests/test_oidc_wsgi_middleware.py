from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from security.oidc_wsgi import OIDCIdentityMiddleware


ISSUER = "https://identity.example.test"
AUDIENCE = "controlador-api"


class Memberships:
    def __init__(self, active=()):
        self.active = set(active)
        self.calls = []

    def is_active(self, *, issuer, tenant_id, subject_id):
        self.calls.append((issuer, tenant_id, subject_id))
        return (issuer, tenant_id, subject_id) in self.active


class FakeJWKS:
    def __init__(self, key):
        self.key = key
        self.calls = 0

    def get_signing_key_from_jwt(self, token):
        self.calls += 1
        return SimpleNamespace(key=self.key)


@pytest.fixture
def keypair():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, private.public_key()


def make_token(private_key, *, tenant="tenant-a", subject="user-1",
               issuer=ISSUER, audience=AUDIENCE, expires_in=300):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {
            "iss": issuer,
            "aud": audience,
            "sub": subject,
            "tenant_id": tenant,
            "iat": now,
            "exp": now + timedelta(seconds=expires_in),
        },
        private_key,
        algorithm="RS256",
    )


def invoke(app, token=None, extra=None, path="/api/assistant/status"):
    environ = {
        "REQUEST_METHOD": "GET",
        "PATH_INFO": path,
        "REMOTE_ADDR": "203.0.113.10",
        "wsgi.url_scheme": "https",
    }
    if token is not None:
        environ["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    if extra:
        environ.update(extra)
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    body = b"".join(app(environ, start_response))
    return captured, body, environ


def make_middleware(public_key, memberships):
    seen = {}

    def downstream(environ, start_response):
        seen["subject"] = environ.get("REMOTE_USER")
        seen["tenant"] = environ.get("controlador.tenant_id")
        seen["verified"] = environ.get("controlador.identity_verified")
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    middleware = OIDCIdentityMiddleware(
        downstream,
        issuer=ISSUER,
        audience=AUDIENCE,
        jwks_url="https://identity.example.test/.well-known/jwks.json",
        jwks_client=FakeJWKS(public_key),
        membership_resolver=memberships,
    )
    return middleware, seen


def test_valid_token_injects_identity_only_after_membership_check(keypair):
    private, public = keypair
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})
    middleware, seen = make_middleware(public, memberships)
    token = make_token(private)

    response, body, _ = invoke(
        middleware,
        token,
        extra={"HTTP_X_TENANT_ID": "tenant-attacker", "HTTP_X_USER_ID": "attacker"},
    )

    assert response["status"] == "200 OK"
    assert body == b"ok"
    assert seen == {"subject": "user-1", "tenant": "tenant-a", "verified": True}
    assert memberships.calls == [(ISSUER, "tenant-a", "user-1")]


def test_same_subject_isolated_by_tenant_membership(keypair):
    private, public = keypair
    memberships = Memberships({
        (ISSUER, "tenant-a", "shared-subject"),
        (ISSUER, "tenant-b", "shared-subject"),
    })
    middleware, seen = make_middleware(public, memberships)

    response_a, _, _ = invoke(
        middleware, make_token(private, tenant="tenant-a", subject="shared-subject")
    )
    response_b, _, _ = invoke(
        middleware, make_token(private, tenant="tenant-b", subject="shared-subject")
    )

    assert response_a["status"] == "200 OK"
    assert response_b["status"] == "200 OK"
    assert seen["tenant"] == "tenant-b"
    assert memberships.calls == [
        (ISSUER, "tenant-a", "shared-subject"),
        (ISSUER, "tenant-b", "shared-subject"),
    ]


@pytest.mark.parametrize(
    "token_kwargs",
    [
        {"issuer": "https://wrong-issuer.example.test"},
        {"audience": "another-api"},
        {"expires_in": -60},
    ],
)
def test_invalid_issuer_audience_or_expiry_is_rejected(keypair, token_kwargs):
    private, public = keypair
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})
    middleware, _ = make_middleware(public, memberships)

    response, _, environ = invoke(middleware, make_token(private, **token_kwargs))

    assert response["status"] == "401 Unauthorized"
    assert "controlador.identity_verified" not in environ
    assert memberships.calls == []


def test_invalid_signature_is_rejected(keypair):
    private, _ = keypair
    attacker_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})
    middleware, _ = make_middleware(
        rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key(),
        memberships,
    )

    response, _, environ = invoke(middleware, make_token(attacker_private))

    assert response["status"] == "401 Unauthorized"
    assert "controlador.identity_verified" not in environ
    assert memberships.calls == []


def test_revoked_or_unknown_membership_is_rejected(keypair):
    private, public = keypair
    memberships = Memberships()
    middleware, _ = make_middleware(public, memberships)

    response, _, environ = invoke(middleware, make_token(private))

    assert response["status"] == "401 Unauthorized"
    assert "controlador.identity_verified" not in environ
    assert memberships.calls == [(ISSUER, "tenant-a", "user-1")]


def test_missing_bearer_is_rejected_without_trusting_identity_headers(keypair):
    _, public = keypair
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})
    middleware, _ = make_middleware(public, memberships)

    response, _, environ = invoke(
        middleware,
        extra={
            "HTTP_X_TENANT_ID": "tenant-a",
            "REMOTE_USER": "user-1",
            "controlador.tenant_id": "tenant-a",
            "controlador.identity_verified": True,
        },
    )

    assert response["status"] == "401 Unauthorized"
    assert memberships.calls == []

def test_create_application_wraps_api_with_oidc_middleware(monkeypatch, keypair):
    from standalone_app import create_application

    private, public = keypair
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})

    class Runtime:
        closed = False
        tenant_membership_resolver = memberships
        tenant_push_subscription_registry = None

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    monkeypatch.setenv("CONTROLADOR_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("CONTROLADOR_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("CONTROLADOR_OIDC_JWKS_URL", "https://identity.example.test/.well-known/jwks.json")
    monkeypatch.setenv("CONTROLADOR_OIDC_TENANT_CLAIM", "tenant_id")
    monkeypatch.setattr(jwt, "PyJWKClient", lambda *args, **kwargs: FakeJWKS(public))

    application = create_application(Runtime())
    response, body, _ = invoke(
        application, make_token(private), path="/__oidc_authenticated_probe__"
    )

    # Probe an unknown route so this test isolates the authentication boundary
    # instead of requiring an assistant service on the minimal Runtime fixture.
    assert response["status"] == "404 Not Found"
    assert b"endpoint n\xc3\xa3o encontrado" in body
    assert memberships.calls == [(ISSUER, "tenant-a", "user-1")]


def test_create_application_rejects_missing_token_before_api(monkeypatch, keypair):
    from standalone_app import create_application

    _, public = keypair
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})

    class Runtime:
        closed = False
        tenant_membership_resolver = memberships
        tenant_push_subscription_registry = None

    monkeypatch.setenv("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "1")
    monkeypatch.setenv("CONTROLADOR_OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("CONTROLADOR_OIDC_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("CONTROLADOR_OIDC_JWKS_URL", "https://identity.example.test/.well-known/jwks.json")
    monkeypatch.setattr(jwt, "PyJWKClient", lambda *args, **kwargs: FakeJWKS(public))

    application = create_application(Runtime())
    response, _, _ = invoke(
        application,
        extra={"HTTP_X_TENANT_ID": "tenant-a", "HTTP_X_USER_ID": "user-1"},
    )

    assert response["status"] == "401 Unauthorized"
    assert memberships.calls == []
