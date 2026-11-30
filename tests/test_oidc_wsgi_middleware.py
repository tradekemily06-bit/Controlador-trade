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

    def roles_for(self, *, issuer, tenant_id, subject_id):
        if (issuer, tenant_id, subject_id) not in self.active:
            raise PermissionError("inactive membership")
        return ("member",)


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
        seen["roles"] = environ.get("controlador.roles")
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
    assert seen == {"subject": "user-1", "tenant": "tenant-a", "verified": True, "roles": ("member",)}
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


class RotatingFakeJWKS:
    """Deterministic JWKS resolver double; not a network/cache integration test."""

    def __init__(self, keys):
        self.keys = dict(keys)
        self.lookups = []

    def get_signing_key_from_jwt(self, token):
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        self.lookups.append(kid)
        if kid not in self.keys:
            raise jwt.exceptions.PyJWKClientError("unknown kid")
        return SimpleNamespace(key=self.keys[kid])


def test_oidc_key_rotation_accepts_new_kid_and_rejects_retired_key(keypair):
    old_private, old_public = keypair
    new_private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    new_public = new_private.public_key()
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})
    jwks = RotatingFakeJWKS({"key-old": old_public})
    downstream = lambda environ, start_response: (
        start_response("204 No Content", []), [b""]
    )[1]
    middleware = OIDCIdentityMiddleware(
        downstream,
        issuer=ISSUER,
        audience=AUDIENCE,
        jwks_url="https://identity.example.test/.well-known/jwks.json",
        jwks_client=jwks,
        membership_resolver=memberships,
    )
    old_token = jwt.encode(
        {
            "iss": ISSUER, "aud": AUDIENCE, "sub": "user-1",
            "tenant_id": "tenant-a",
            "iat": datetime.now(timezone.utc),
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        old_private,
        algorithm="RS256",
        headers={"kid": "key-old"},
    )
    new_token = jwt.encode(
        {
            "iss": ISSUER, "aud": AUDIENCE, "sub": "user-1",
            "tenant_id": "tenant-a",
            "iat": datetime.now(timezone.utc),
            "exp": datetime.now(timezone.utc) + timedelta(minutes=5),
        },
        new_private,
        algorithm="RS256",
        headers={"kid": "key-new"},
    )

    old_before_rotation, _, _ = invoke(middleware, old_token)
    jwks.keys = {"key-new": new_public}
    new_after_rotation, _, _ = invoke(middleware, new_token)
    old_after_retirement, _, _ = invoke(middleware, old_token)

    assert old_before_rotation["status"] == "204 No Content"
    assert new_after_rotation["status"] == "204 No Content"
    assert old_after_retirement["status"] == "401 Unauthorized"
    assert jwks.lookups == ["key-old", "key-new", "key-old"]


def test_oidc_runtime_rechecks_membership_after_tenant_suspension(keypair):
    private, public = keypair
    memberships = Memberships({(ISSUER, "tenant-a", "user-1")})
    middleware, _ = make_middleware(public, memberships)
    token = make_token(private)

    before_suspension, _, _ = invoke(middleware, token)
    memberships.active.clear()
    after_suspension, _, environ = invoke(middleware, token)

    assert before_suspension["status"] == "200 OK"
    assert after_suspension["status"] == "401 Unauthorized"
    assert "controlador.identity_verified" not in environ
    assert memberships.calls == [
        (ISSUER, "tenant-a", "user-1"),
        (ISSUER, "tenant-a", "user-1"),
    ]



def test_remote_role_policy_distinguishes_viewer_member_and_operator():
    from standalone_app import _role_authorized

    viewer = {"controlador.roles": ("viewer",)}
    member = {"controlador.roles": ("member",)}
    operator = {"controlador.roles": ("operator",)}
    assert _role_authorized(viewer, "trusted_identity", "GET", "/api/fiscal/summary")
    assert _role_authorized(viewer, "trusted_identity", "POST", "/api/analysis/run")
    assert not _role_authorized(viewer, "trusted_identity", "PUT", "/api/user/preferences")
    assert _role_authorized(member, "trusted_identity", "PUT", "/api/user/preferences")
    assert not _role_authorized(member, "trusted_identity", "POST", "/api/market-monitor/subscriptions")
    assert _role_authorized(operator, "trusted_identity", "POST", "/api/market-monitor/subscriptions")
    assert not _role_authorized(member, "trusted_identity", "POST", "/api/bridge/mt5/connections/")
    assert _role_authorized(operator, "trusted_identity", "POST", "/api/bridge/mt5/connections/")
    assert not _role_authorized({}, "trusted_identity", "GET", "/api/fiscal/summary")
