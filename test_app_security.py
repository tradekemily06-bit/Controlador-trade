import io
import json
import os
import unittest

from app import application
from security_guard import MAX_BODY_BYTES


class AppSecurityTests(unittest.TestCase):
    def request(self, path, method="GET", payload=None, remote="test-client", headers=None):
        body = b"" if payload is None else json.dumps(payload).encode("utf-8")
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = dict(headers)

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "CONTENT_TYPE": "application/json" if payload is not None else "",
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_ADDR": remote,
            "wsgi.input": io.BytesIO(body),
        }
        for key, value in (headers or {}).items():
            environ[key] = value
        response = b"".join(application(environ, start_response))
        return captured["status"], captured["headers"], response

    def test_security_headers_and_request_id_are_returned(self):
        status, headers, _ = self.request("/api/health")
        self.assertEqual(status, "200 OK")
        self.assertTrue(headers["X-Request-ID"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])

    def test_oversized_json_is_rejected(self):
        payload = {"value": "x" * (MAX_BODY_BYTES + 1)}
        status, _, body = self.request("/api/analyze", method="POST", payload=payload)
        self.assertEqual(status, "400 Bad Request")
        self.assertIn(b"Entrada inv\xc3\xa1lida", body)


    def test_local_health_probe_is_not_throttled(self):
        from app import SECURITY
        old_limit = SECURITY.limit
        try:
            SECURITY.limit = 1
            for _ in range(5):
                status, _, _ = self.request("/api/health", remote="127.0.0.1")
                self.assertEqual(status, "200 OK")
        finally:
            SECURITY.limit = old_limit
            SECURITY._buckets.clear()

    def test_rate_limit_is_per_client(self):
        from app import SECURITY
        old_limit = SECURITY.limit
        try:
            SECURITY.limit = 1
            first, _, _ = self.request("/api/health", remote="client-a")
            blocked, _, _ = self.request("/api/health", remote="client-a")
            other, _, _ = self.request("/api/health", remote="client-b")
            self.assertEqual(first, "200 OK")
            self.assertEqual(blocked, "429 Too Many Requests")
            self.assertEqual(other, "200 OK")
        finally:
            SECURITY.limit = old_limit
            SECURITY._buckets.clear()

    def test_explicit_local_notebook_mutation_requires_local_host(self):
        from app import _authorize_remote_mutation
        names = {
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED",
            "CONTROLADOR_TRUSTED_IDENTITY_HEADER",
            "CONTROLADOR_LOCAL_MUTATIONS_ALLOWED",
            "CONTROLADOR_LOCAL_MUTATION_HOSTS",
        }
        old = {name: os.environ.get(name) for name in names}
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            os.environ["CONTROLADOR_TRUSTED_IDENTITY_HEADER"] = "X-Authenticated-User"
            os.environ["CONTROLADOR_LOCAL_MUTATIONS_ALLOWED"] = "true"
            os.environ["CONTROLADOR_LOCAL_MUTATION_HOSTS"] = "localhost,127.0.0.1"
            local_allowed, _ = _authorize_remote_mutation(
                {"REMOTE_ADDR": "127.0.0.1", "HTTP_HOST": "localhost:8000"}
            )
            public_host_denied, _ = _authorize_remote_mutation(
                {"REMOTE_ADDR": "127.0.0.1", "HTTP_HOST": "controlador.example.com"}
            )
            remote_denied, _ = _authorize_remote_mutation(
                {"REMOTE_ADDR": "10.0.0.25", "HTTP_HOST": "controlador.example.com"}
            )
            self.assertTrue(local_allowed)
            self.assertFalse(public_host_denied)
            self.assertFalse(remote_denied)
        finally:
            for name, value in old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_remote_access_requires_verified_single_tenant_oidc_identity(self):
        from app import _authorize_remote_mutation
        names = {
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED",
            "CONTROLADOR_SINGLE_USER_IDENTITY",
            "CONTROLADOR_OIDC_ALLOWED_TENANT_ID",
            "CONTROLADOR_OIDC_REQUIRED_ROLE",
            "CONTROLADOR_LOCAL_MUTATIONS_ALLOWED",
            "CONTROLADOR_TRUSTED_IDENTITY_HEADER",
        }
        old = {name: os.environ.get(name) for name in names}
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            os.environ["CONTROLADOR_SINGLE_USER_IDENTITY"] = "user-17"
            os.environ["CONTROLADOR_OIDC_ALLOWED_TENANT_ID"] = "tenant-3"
            os.environ["CONTROLADOR_OIDC_REQUIRED_ROLE"] = "OWNER"
            os.environ.pop("CONTROLADOR_LOCAL_MUTATIONS_ALLOWED", None)
            os.environ["CONTROLADOR_TRUSTED_IDENTITY_HEADER"] = "X-Authenticated-User"
            verified = {
                "REMOTE_ADDR": "203.0.113.10",
                "controlador.identity_verified": True,
                "controlador.tenant_id": "tenant-3",
                "controlador.role": "OWNER",
                "REMOTE_USER": "user-17",
            }
            allowed, _ = _authorize_remote_mutation(verified)
            denied_missing = _authorize_remote_mutation(
                {"REMOTE_ADDR": "203.0.113.10"}
            )[0]
            denied_spoofed_header = _authorize_remote_mutation({
                "REMOTE_ADDR": "203.0.113.10",
                "HTTP_X_AUTHENTICATED_USER": "user-17",
            })[0]
            denied_wrong_tenant = _authorize_remote_mutation({
                **verified, "controlador.tenant_id": "tenant-other"
            })[0]
            denied_wrong_subject = _authorize_remote_mutation({
                **verified, "REMOTE_USER": "user-other"
            })[0]
            denied_wrong_role = _authorize_remote_mutation({
                **verified, "controlador.role": "MEMBER"
            })[0]
            self.assertTrue(allowed)
            self.assertFalse(denied_missing)
            self.assertFalse(denied_spoofed_header)
            self.assertFalse(denied_wrong_tenant)
            self.assertFalse(denied_wrong_subject)
            self.assertFalse(denied_wrong_role)
        finally:
            for name, value in old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_wsgi_builder_requires_oidc_configuration_for_remote_access(self):
        from app import build_wsgi_application
        from security.oidc_identity import OIDCIdentityScopeMiddleware, OIDCWSGIMiddleware
        names = {
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true",
            "CONTROLADOR_OIDC_ISSUER": "https://identity.example.test/",
            "CONTROLADOR_OIDC_AUDIENCE": "controlador-api",
            "CONTROLADOR_OIDC_JWKS_URL": "https://identity.example.test/.well-known/jwks.json",
            "CONTROLADOR_OIDC_ALLOWED_TENANT_ID": "tenant-3",
            "CONTROLADOR_SINGLE_USER_IDENTITY": "user-17",
            "CONTROLADOR_OIDC_REQUIRED_ROLE": "OWNER",
        }
        old = {name: os.environ.get(name) for name in names}
        try:
            os.environ.update(names)
            built = build_wsgi_application()
            self.assertIsInstance(built, OIDCWSGIMiddleware)
            self.assertIsInstance(built.app, OIDCIdentityScopeMiddleware)
        finally:
            for name, value in old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value

    def test_wsgi_builder_fails_closed_when_remote_oidc_configuration_is_missing(self):
        from app import build_wsgi_application
        names = {
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED",
            "CONTROLADOR_OIDC_ISSUER",
            "CONTROLADOR_OIDC_AUDIENCE",
            "CONTROLADOR_OIDC_JWKS_URL",
            "CONTROLADOR_OIDC_ALLOWED_TENANT_ID",
            "CONTROLADOR_SINGLE_USER_IDENTITY",
        }
        old = {name: os.environ.get(name) for name in names}
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            for name in names - {"CONTROLADOR_REMOTE_ACCESS_REQUIRED"}:
                os.environ.pop(name, None)
            with self.assertRaisesRegex(RuntimeError, "Remote access requires OIDC"):
                build_wsgi_application()
        finally:
            for name, value in old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value



if __name__ == "__main__":
    unittest.main()
