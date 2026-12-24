import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from security.oidc_auth import verify_bearer_identity


class OidcJwtVerificationTests(unittest.TestCase):
    def setUp(self):
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_key = self.private_key.public_key()
        self.issuer = "https://example.supabase.co/auth/v1"
        self.audience = "authenticated"
        self.jwks_url = self.issuer + "/.well-known/jwks.json"
        self.env = {
            "CONTROLADOR_OIDC_ISSUER": self.issuer,
            "CONTROLADOR_OIDC_AUDIENCE": self.audience,
            "CONTROLADOR_OIDC_JWKS_URL": self.jwks_url,
        }
        self.old = {key: os.environ.get(key) for key in self.env}
        os.environ.update(self.env)
        self.jwks = SimpleNamespace(
            get_signing_key_from_jwt=lambda token: SimpleNamespace(key=self.public_key)
        )

    def tearDown(self):
        for key, value in self.old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    def token(self, **overrides):
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": "user-123",
            "role": "authenticated",
            "iat": now,
            "exp": now + 300,
        }
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": "unit-test"})

    def verify(self, token):
        environ = {"HTTP_AUTHORIZATION": "Bearer " + token}
        with patch("security.oidc_auth._jwks_client", return_value=self.jwks):
            return verify_bearer_identity(environ)

    def test_valid_supabase_access_token_uses_verified_subject_as_tenant(self):
        identity, reason = self.verify(self.token())
        self.assertEqual(reason, "verified")
        self.assertEqual(identity.subject, "user-123")
        self.assertEqual(identity.tenant_id, "user-123")

    def test_app_metadata_cannot_override_canonical_tenant(self):
        identity, reason = self.verify(
            self.token(app_metadata={"tenant_id": "attacker-selected-tenant"})
        )
        self.assertEqual(reason, "verified")
        self.assertEqual(identity.tenant_id, "user-123")

    def test_user_metadata_cannot_override_canonical_tenant(self):
        identity, reason = self.verify(
            self.token(user_metadata={"tenant_id": "attacker-selected-tenant"})
        )
        self.assertEqual(reason, "verified")
        self.assertEqual(identity.tenant_id, "user-123")

    def test_wrong_issuer_is_rejected(self):
        identity, _ = self.verify(self.token(iss="https://attacker.example/"))
        self.assertIsNone(identity)

    def test_wrong_audience_is_rejected(self):
        identity, _ = self.verify(self.token(aud="other-service"))
        self.assertIsNone(identity)

    def test_expired_token_is_rejected(self):
        now = int(time.time())
        identity, _ = self.verify(self.token(exp=now - 60, iat=now - 600))
        self.assertIsNone(identity)

    def test_missing_subject_is_rejected(self):
        identity, reason = self.verify(self.token(sub=""))
        self.assertIsNone(identity)
        self.assertIn("subject", reason)

    def test_service_role_token_is_rejected(self):
        identity, reason = self.verify(self.token(role="service_role"))
        self.assertIsNone(identity)
        self.assertIn("authenticated user role", reason)

    def test_hs256_algorithm_is_rejected_before_jwks_lookup(self):
        now = int(time.time())
        token = jwt.encode(
            {
                "iss": self.issuer,
                "aud": self.audience,
                "sub": "user-123",
                "role": "authenticated",
                "iat": now,
                "exp": now + 300,
            },
            "test-secret",
            algorithm="HS256",
        )
        identity, reason = self.verify(token)
        self.assertIsNone(identity)
        self.assertIn("algorithm", reason)

    def test_wrong_signature_is_rejected(self):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = int(time.time())
        token = jwt.encode(
            {
                "iss": self.issuer,
                "aud": self.audience,
                "sub": "user-123",
                "role": "authenticated",
                "iat": now,
                "exp": now + 300,
            },
            other_key,
            algorithm="RS256",
            headers={"kid": "unit-test"},
        )
        identity, _ = self.verify(token)
        self.assertIsNone(identity)


if __name__ == "__main__":
    unittest.main()
