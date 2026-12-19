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
