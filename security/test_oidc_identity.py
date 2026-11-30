from __future__ import annotations

import time
import unittest
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from saas.contracts import SaaSRole
from security.oidc_identity import (
    OIDCAuthenticationError,
    OIDCConfiguration,
    OIDCJWTVerifier,
    OIDCWSGIMiddleware,
    OIDCIdentityScopeMiddleware,
)


class FakeSigningKey:
    def __init__(self, key):
        self.key = key


class FakeJWKClient:
    def __init__(self, key):
        self.key = key

    def get_signing_key_from_jwt(self, token):
        return FakeSigningKey(self.key)


class OIDCIdentityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public_key = cls.private_key.public_key()

    def setUp(self):
        self.config = OIDCConfiguration(
            issuer="https://identity.example.test/",
            audience="controlador-api",
            jwks_url="https://identity.example.test/.well-known/jwks.json",
        )
        self.verifier = OIDCJWTVerifier(
            self.config, jwks_client=FakeJWKClient(self.public_key)
        )

    def token(self, **overrides):
        claims = {
            "iss": "https://identity.example.test/",
            "aud": "controlador-api",
            "sub": "user-17",
            "tenant_id": "tenant-3",
            "role": "MEMBER",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
        }
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="RS256")

    def test_verifies_signature_and_returns_minimal_tenant_identity(self):
        self.assertEqual(
            self.verifier.verify(self.token()),
            {"subject_id": "user-17", "tenant_id": "tenant-3", "role": SaaSRole.MEMBER.value},
        )

    def test_rejects_wrong_issuer_and_audience(self):
        for claims in ({"iss": "https://attacker.test"}, {"aud": "other-api"}):
            with self.subTest(claims=claims), self.assertRaises(OIDCAuthenticationError):
                self.verifier.verify(self.token(**claims))

    def test_rejects_expired_tokens_and_missing_tenant(self):
        with self.assertRaises(OIDCAuthenticationError):
            self.verifier.verify(self.token(exp=int(time.time()) - 60))
        with self.assertRaises(OIDCAuthenticationError):
            self.verifier.verify(self.token(tenant_id=" "))

    def test_rejects_unknown_roles_and_non_rs256_algorithm(self):
        with self.assertRaises(OIDCAuthenticationError):
            self.verifier.verify(self.token(role="SUPERUSER"))
        hs_token = jwt.encode(
            {"sub": "u", "tenant_id": "t", "role": "MEMBER"},
            "not-a-real-key-that-is-at-least-32-bytes-long",
            algorithm="HS256",
        )
        with self.assertRaises(OIDCAuthenticationError):
            self.verifier.verify(hs_token)

    def test_rejects_invalid_configuration(self):
        with self.assertRaises(ValueError):
            OIDCConfiguration("http://issuer.test", "api", "https://issuer.test/jwks")
        with self.assertRaises(ValueError):
            OIDCConfiguration("https://issuer.test", "api", "http://issuer.test/jwks")


    def test_single_tenant_scope_guard_rejects_other_subject_tenant_and_role(self):
        called = []
        def app(environ, start_response):
            called.append(True)
            start_response("200 OK", [])
            return [b"ok"]

        guard = OIDCIdentityScopeMiddleware(
            app, tenant_id="tenant-3", subject_id="user-17", required_role="OWNER"
        )
        def invoke(environ):
            statuses = []
            result = guard(environ, lambda status, headers: statuses.append(status))
            return statuses[0], result

        base = {
            "controlador.identity_verified": True,
            "controlador.tenant_id": "tenant-3",
            "controlador.role": "OWNER",
            "REMOTE_USER": "user-17",
        }
        self.assertEqual(invoke(base)[0], "200 OK")
        self.assertEqual(invoke({**base, "REMOTE_USER": "other-user"})[0], "403 Forbidden")
        self.assertEqual(invoke({**base, "controlador.tenant_id": "other-tenant"})[0], "403 Forbidden")
        self.assertEqual(invoke({**base, "controlador.role": "MEMBER"})[0], "403 Forbidden")
        self.assertEqual(invoke({"REMOTE_USER": "user-17"})[0], "401 Unauthorized")
        self.assertEqual(called, [True])

    def test_wsgi_middleware_overwrites_untrusted_identity_and_requires_bearer(self):
        captured = {}
        def app(environ, start_response):
            captured.update(environ)
            start_response("200 OK", [("Content-Type", "text/plain")])
            return [b"ok"]

        middleware = OIDCWSGIMiddleware(app, self.verifier)
        statuses = []
        def start_response(status, headers):
            statuses.append(status)

        missing = {"REMOTE_USER": "spoofed", "controlador.tenant_id": "spoofed"}
        self.assertEqual(middleware(missing, start_response), [b'{"error":"unauthorized"}'])
        self.assertEqual(statuses[-1], "401 Unauthorized")

        environ = {
            "HTTP_AUTHORIZATION": "Bearer " + self.token(),
            "REMOTE_USER": "spoofed",
            "controlador.tenant_id": "spoofed",
            "controlador.identity_verified": True,
        }
        self.assertEqual(middleware(environ, start_response), [b"ok"])
        self.assertEqual(captured["REMOTE_USER"], "user-17")
        self.assertEqual(captured["controlador.tenant_id"], "tenant-3")
        self.assertIs(captured["controlador.identity_verified"], True)


if __name__ == "__main__":
    unittest.main()
