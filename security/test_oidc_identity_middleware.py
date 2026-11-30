from __future__ import annotations

import io
import json
import os
import unittest

from security.oidc_identity_middleware import (
    OIDCIdentityMiddleware,
    load_oidc_verifier_from_environment,
)
from security.tenant_context import TenantContext


class OIDCIdentityMiddlewareTests(unittest.TestCase):
    def setUp(self):
        self.old_required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
        self.captured = {}

    def tearDown(self):
        if self.old_required is None:
            os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
        else:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = self.old_required

    def downstream(self, environ, start_response):
        self.captured["authenticated"] = environ.get("controlador.authenticated")
        self.captured["tenant_context"] = environ.get("controlador.tenant_context")
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"ok"]

    def request(self, middleware, *, remote="203.0.113.10", authorization=None, headers=None):
        status = {}
        def start_response(value, response_headers):
            status["status"] = value
            status["headers"] = dict(response_headers)
        environ = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/api/status",
            "REMOTE_ADDR": remote,
            "wsgi.input": io.BytesIO(b""),
        }
        if authorization is not None:
            environ["HTTP_AUTHORIZATION"] = authorization
        environ.update(headers or {})
        body = b"".join(middleware(environ, start_response))
        return status, body, environ

    def claims(self, **overrides):
        values = {
            "iss": "https://identity.example.com/",
            "aud": ["controlador-api", "other-client"],
            "sub": "user-123",
            "tenant_id": "tenant-456",
            "exp": 2_000_000_000,
            "nbf": 1_700_000_000,
        }
        values.update(overrides)
        return values

    def middleware(self, verifier=None, *, issuer="https://identity.example.com/", audience="controlador-api", clock=lambda: 1_800_000_000):
        return OIDCIdentityMiddleware(
            self.downstream,
            token_verifier=verifier,
            issuer=issuer,
            audience=audience,
            clock=clock,
        )

    def test_missing_verifier_fails_closed_for_remote_access(self):
        status, body, _ = self.request(self.middleware())
        self.assertEqual(status["status"], "503 Service Unavailable")
        self.assertIn(b"not configured", body)

    def test_requires_bearer_token(self):
        status, body, _ = self.request(self.middleware(verifier=lambda token: self.claims()))
        self.assertEqual(status["status"], "401 Unauthorized")
        self.assertIn(b"Bearer token required", body)

    def test_oversized_bearer_token_is_rejected_before_verifier(self):
        called = []
        status, body, _ = self.request(
            self.middleware(verifier=lambda token: (called.append(token) or self.claims())),
            authorization="Bearer " + ("x" * 16385),
        )
        self.assertEqual(status["status"], "401 Unauthorized")
        self.assertIn(b"Invalid bearer token", body)
        self.assertEqual(called, [])

    def test_verifier_rejection_does_not_leak_details(self):
        def reject(_token):
            raise RuntimeError("secret token material")
        status, body, _ = self.request(
            self.middleware(verifier=reject),
            authorization="Bearer invalid",
        )
        self.assertEqual(status["status"], "401 Unauthorized")
        self.assertNotIn(b"secret token material", body)

    def test_valid_verified_claims_install_canonical_tenant_context(self):
        seen = []
        status, body, _ = self.request(
            self.middleware(verifier=lambda token: (seen.append(token) or self.claims())),
            authorization="Bearer signed-token",
        )
        self.assertEqual(status["status"], "200 OK")
        self.assertEqual(body, b"ok")
        self.assertEqual(seen, ["signed-token"])
        self.assertTrue(self.captured["authenticated"])
        self.assertEqual(
            self.captured["tenant_context"],
            TenantContext("tenant-456", "user-123"),
        )

    def test_issuer_audience_subject_tenant_and_expiry_are_enforced(self):
        invalid_claims = (
            {"iss": "https://attacker.example/"},
            {"aud": "different-api"},
            {"sub": " "},
            {"sub": " user-123 "},
            {"tenant_id": ""},
            {"tenant_id": " tenant-456 "},
            {"exp": 1_700_000_000},
            {"nbf": 1_900_000_000},
            {"exp": True},
        )
        for changes in invalid_claims:
            with self.subTest(changes=changes):
                status, _, _ = self.request(
                    self.middleware(verifier=lambda token, changes=changes: self.claims(**changes)),
                    authorization="Bearer signed-token",
                )
                self.assertEqual(status["status"], "401 Unauthorized")

    def test_client_identity_headers_are_ignored(self):
        status, _, _ = self.request(
            self.middleware(verifier=lambda token: self.claims()),
            authorization="Bearer signed-token",
            headers={"HTTP_X_AUTHENTICATED_USER": "attacker@example.com"},
        )
        self.assertEqual(status["status"], "200 OK")
        self.assertEqual(self.captured["tenant_context"].subject_id, "user-123")

    def test_loopback_health_and_local_requests_do_not_require_oidc(self):
        status, body, _ = self.request(self.middleware(), remote="127.0.0.1")
        self.assertEqual(status["status"], "200 OK")
        self.assertEqual(body, b"ok")
        self.assertIsNone(self.captured["tenant_context"])

    def test_disabled_remote_requirement_does_not_force_oidc(self):
        os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "false"
        status, body, _ = self.request(self.middleware(), remote="203.0.113.10")
        self.assertEqual(status["status"], "200 OK")
        self.assertEqual(body, b"ok")

    def test_builtin_jwks_verifier_is_default_server_side_callable(self):
        os.environ.pop("CONTROLADOR_OIDC_VERIFIER", None)
        verifier = load_oidc_verifier_from_environment()
        self.assertTrue(callable(verifier))
        self.assertEqual(verifier.__module__, "security.oidc_jwks_verifier")
        self.assertEqual(verifier.__name__, "verify_access_token")


if __name__ == "__main__":
    unittest.main()
