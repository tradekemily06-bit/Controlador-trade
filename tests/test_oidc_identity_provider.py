from __future__ import annotations

from types import SimpleNamespace

import pytest

from saas.contracts import SaaSRole
from saas.identity import IdentityRequiredError
from saas.oidc import OIDCIdentityProvider


class FakeJWTError(Exception):
    pass


class FakeJWT:
    PyJWTError = FakeJWTError

    def __init__(self, claims):
        self.claims = claims
        self.calls = []

    def decode(self, token, key, **kwargs):
        self.calls.append((token, key, kwargs))
        return self.claims


class FakeJWKS:
    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key="verified-public-key")


def claims(**overrides):
    value = {
        "iss": "https://identity.example.test",
        "aud": "controlador-api",
        "sub": "user-1",
        "jti": "token-1",
        "iat": 100,
        "exp": 200,
        "tenant_id": "tenant-1",
        "role": "MEMBER",
    }
    value.update(overrides)
    return value


def provider(jwt, *, member=True, revoked=False, token="Bearer signed.jwt"):
    memberships = []
    revocations = []

    def membership(subject, tenant, role):
        memberships.append((subject, tenant, role))
        return member

    def revocation(issuer, jti):
        revocations.append((issuer, jti))
        return revoked

    result = OIDCIdentityProvider(
        issuer="https://identity.example.test",
        audience="controlador-api",
        jwks_uri="https://identity.example.test/.well-known/jwks.json",
        token_provider=lambda: token,
        membership_resolver=membership,
        revocation_checker=revocation,
        jwt_module=jwt,
        jwks_client=FakeJWKS(),
    )
    return result, memberships, revocations


def test_valid_token_resolves_only_after_membership_and_revocation_checks():
    jwt = FakeJWT(claims())
    oidc, memberships, revocations = provider(jwt)

    identity = oidc.resolve_identity()

    assert identity.subject_id == "user-1"
    assert identity.tenant_id == "tenant-1"
    assert identity.role is SaaSRole.MEMBER
    assert memberships == [("user-1", "tenant-1", SaaSRole.MEMBER)]
    assert revocations == [("https://identity.example.test", "token-1")]
    assert jwt.calls[0][2]["algorithms"] == ["RS256"]
    assert jwt.calls[0][2]["audience"] == "controlador-api"
    assert jwt.calls[0][2]["options"]["require"] == ["exp", "iat", "iss", "aud", "sub", "jti"]


def test_missing_token_returns_no_identity():
    oidc, _, _ = provider(FakeJWT(claims()), token=None)
    assert oidc.resolve_identity() is None


def test_invalid_signature_or_claims_fail_closed():
    class InvalidJWT(FakeJWT):
        def decode(self, *args, **kwargs):
            raise FakeJWTError("bad signature")

    oidc, _, _ = provider(InvalidJWT(claims()))
    with pytest.raises(IdentityRequiredError, match="invalid or expired"):
        oidc.resolve_identity()


def test_inactive_membership_is_rejected():
    oidc, _, _ = provider(FakeJWT(claims()), member=False)
    with pytest.raises(IdentityRequiredError, match="active member"):
        oidc.resolve_identity()


def test_revoked_token_is_rejected():
    oidc, _, _ = provider(FakeJWT(claims()), revoked=True)
    with pytest.raises(IdentityRequiredError, match="revoked"):
        oidc.resolve_identity()


@pytest.mark.parametrize("bad", ["http://identity.example.test", "https://user:pass@identity.example.test", "/relative"])
def test_issuer_and_jwks_must_be_absolute_https_urls(bad):
    with pytest.raises(ValueError):
        OIDCIdentityProvider(
            issuer=bad,
            audience="api",
            jwks_uri="https://identity.example.test/jwks",
            token_provider=lambda: None,
            membership_resolver=lambda *_: True,
            revocation_checker=lambda *_: False,
            jwt_module=FakeJWT(claims()),
            jwks_client=FakeJWKS(),
        )


def test_unapproved_algorithm_is_rejected():
    with pytest.raises(ValueError, match="algorithms"):
        OIDCIdentityProvider(
            issuer="https://identity.example.test",
            audience="api",
            jwks_uri="https://identity.example.test/jwks",
            token_provider=lambda: None,
            membership_resolver=lambda *_: True,
            revocation_checker=lambda *_: False,
            algorithms=("none",),
            jwt_module=FakeJWT(claims()),
            jwks_client=FakeJWKS(),
        )


def test_revocation_service_outage_fails_closed():
    jwt = FakeJWT(claims())
    oidc = OIDCIdentityProvider(
        issuer="https://identity.example.test/",
        audience="controlador-api",
        jwks_uri="https://identity.example.test/.well-known/jwks.json",
        token_provider=lambda: "signed.jwt",
        membership_resolver=lambda *_: True,
        revocation_checker=lambda *_: (_ for _ in ()).throw(ConnectionError("offline")),
        jwt_module=jwt,
        jwks_client=FakeJWKS(),
    )
    assert jwt.claims["iss"] == "https://identity.example.test"
    with pytest.raises(IdentityRequiredError, match="service is unavailable"):
        oidc.resolve_identity()
