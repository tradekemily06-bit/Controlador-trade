from __future__ import annotations

import pytest

jwt = pytest.importorskip("jwt")
from cryptography.hazmat.primitives.asymmetric import rsa

from security.oidc_jwks_verifier import OIDCJWTVerifier


ISSUER = "https://identity.example.com/"
AUDIENCE = "controlador-api"


class FakeSigningKey:
    def __init__(self, key):
        self.key = key


class FakeJwksClient:
    def __init__(self, key):
        self.key = key
        self.calls = 0

    def get_signing_key_from_jwt(self, token):
        self.calls += 1
        return FakeSigningKey(self.key)


@pytest.fixture
def signing_keys():
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return private, private.public_key()


@pytest.fixture
def verifier(signing_keys):
    private, public = signing_keys
    clients = []

    def discovery(url, allowed_hosts):
        assert url == "https://identity.example.com/.well-known/openid-configuration"
        assert "identity.example.com" in allowed_hosts
        return {
            "issuer": ISSUER,
            "jwks_uri": "https://identity.example.com/.well-known/jwks.json",
        }

    def client_factory(uri, allowed_hosts):
        assert uri == "https://identity.example.com/.well-known/jwks.json"
        assert "identity.example.com" in allowed_hosts
        client = FakeJwksClient(public)
        clients.append(client)
        return client

    return OIDCJWTVerifier(
        ISSUER,
        AUDIENCE,
        discovery_fetcher=discovery,
        jwks_client_factory=client_factory,
    ), private, clients


def _token(private_key, **overrides):
    claims = {
        "iss": ISSUER,
        "aud": [AUDIENCE, "other-client"],
        "azp": AUDIENCE,
        "sub": "user-123",
        "tenant_id": "tenant-456",
        "iat": 1_700_000_000,
        "nbf": 1_700_000_000,
        "exp": 2_000_000_000,
    }
    claims.update(overrides)
    return jwt.encode(claims, private_key, algorithm="RS256", headers={"kid": "key-1"})


def test_verifies_signature_issuer_audience_time_and_tenant_claims(verifier):
    instance, private_key, clients = verifier
    claims = instance(_token(private_key))
    assert claims["sub"] == "user-123"
    assert claims["tenant_id"] == "tenant-456"
    assert clients[0].calls == 1


def test_rejects_non_allowlisted_algorithm_before_key_lookup(verifier):
    instance, _, clients = verifier
    token = jwt.encode(
        {
            "iss": ISSUER, "aud": AUDIENCE, "sub": "user-123",
            "tenant_id": "tenant-456", "iat": 1_700_000_000, "exp": 2_000_000_000,
        },
        "not-a-real-key",
        algorithm="HS256",
        headers={"kid": "key-1"},
    )
    with pytest.raises(ValueError, match="algorithm is not allowed"):
        instance(token)
    assert clients[0].calls == 0


def test_rejects_wrong_issuer_and_expired_tokens(verifier):
    instance, private_key, _ = verifier
    with pytest.raises(jwt.exceptions.InvalidIssuerError):
        instance(_token(private_key, iss="https://attacker.example/"))
    with pytest.raises(jwt.exceptions.ExpiredSignatureError):
        instance(_token(private_key, exp=1_700_000_000))


def test_requires_authorized_party_for_multiple_audiences(verifier):
    instance, private_key, _ = verifier
    with pytest.raises(ValueError, match="authorized party"):
        instance(_token(private_key, azp=None))


def test_rejects_invalid_tenant_claim(verifier):
    instance, private_key, _ = verifier
    with pytest.raises(ValueError):
        instance(_token(private_key, tenant_id=" tenant-456 "))


def test_discovery_rejects_untrusted_jwks_host(signing_keys):
    _, public = signing_keys

    def discovery(_url, _hosts):
        return {
            "issuer": ISSUER,
            "jwks_uri": "https://attacker.example/jwks.json",
        }

    with pytest.raises(RuntimeError, match="JWKS host differs"):
        OIDCJWTVerifier(
            ISSUER,
            AUDIENCE,
            discovery_fetcher=discovery,
            jwks_client_factory=lambda _uri, _hosts: FakeJwksClient(public),
        )


def test_discovery_issuer_must_match_exactly(signing_keys):
    _, public = signing_keys

    def discovery(_url, _hosts):
        return {
            "issuer": "https://identity.example.com/attacker",
            "jwks_uri": "https://identity.example.com/jwks.json",
        }

    with pytest.raises(RuntimeError, match="issuer does not exactly match"):
        OIDCJWTVerifier(
            ISSUER,
            AUDIENCE,
            discovery_fetcher=discovery,
            jwks_client_factory=lambda _uri, _hosts: FakeJwksClient(public),
        )
