import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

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
            "HTTP_HOST": "localhost",
            "wsgi.input": io.BytesIO(body),
        }
        for key, value in (headers or {}).items():
            environ[key] = value
        response = b"".join(application(environ, start_response))
        return captured["status"], captured["headers"], response

    def test_bind_host_defaults_to_loopback_locally_and_all_interfaces_with_port(self):
        from app import _default_bind_host

        self.assertEqual(_default_bind_host({}), "127.0.0.1")
        self.assertEqual(_default_bind_host({"PORT": "7860"}), "0.0.0.0")
        self.assertEqual(
            _default_bind_host({"PORT": "7860", "CONTROLADOR_BIND_HOST": "127.0.0.1"}),
            "127.0.0.1",
        )

    def test_security_headers_and_request_id_are_returned(self):
        status, headers, _ = self.request("/api/health", remote="127.0.0.1")
        self.assertEqual(status, "200 OK")
        self.assertTrue(headers["X-Request-ID"])
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.assertIn("style-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
        self.assertNotIn("unsafe-inline", headers["Content-Security-Policy"].split("script-src ", 1)[1].split(";", 1)[0])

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
            first, _, _ = self.request("/api/health/live", remote="client-a")
            blocked, _, _ = self.request("/api/health", remote="client-a")
            other, _, _ = self.request("/api/health/live", remote="client-b")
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

    def test_remote_access_requires_trusted_identity_when_enabled(self):
        from app import _authorize_remote_mutation
        old_required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        old_header = os.environ.get("CONTROLADOR_TRUSTED_IDENTITY_HEADER")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            os.environ["CONTROLADOR_TRUSTED_IDENTITY_HEADER"] = "X-Authenticated-User"
            forged_header_denied, reason = _authorize_remote_mutation({"REMOTE_ADDR": "10.0.0.25", "HTTP_X_AUTHENTICATED_USER": "user@example.com"})
            missing_identity_denied, _ = _authorize_remote_mutation({"REMOTE_ADDR": "10.0.0.25"})
            self.assertFalse(forged_header_denied)
            self.assertFalse(missing_identity_denied)
            self.assertIn("OIDC", reason)
        finally:
            if old_required is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old_required
            if old_header is None:
                os.environ.pop("CONTROLADOR_TRUSTED_IDENTITY_HEADER", None)
            else:
                os.environ["CONTROLADOR_TRUSTED_IDENTITY_HEADER"] = old_header


    def test_remote_private_api_reads_fail_closed_but_loopback_reads_work(self):
        from app import _authorize_remote_read
        remote_allowed, reason = _authorize_remote_read({"REMOTE_ADDR": "10.0.0.25"})
        missing_address_allowed, _ = _authorize_remote_read({})
        local_allowed, _ = _authorize_remote_read({"REMOTE_ADDR": "127.0.0.1", "HTTP_HOST": "localhost"})
        self.assertFalse(remote_allowed)
        self.assertFalse(missing_address_allowed)
        self.assertTrue(reason)
        self.assertTrue(local_allowed)
        public_host_allowed, _ = _authorize_remote_read({"REMOTE_ADDR": "127.0.0.1", "HTTP_HOST": "controlador.example.com"})
        self.assertFalse(public_host_allowed)

    def test_verified_remote_identity_stays_blocked_on_legacy_reads_and_writes(self):
        from app import _authorize_remote_mutation, _authorize_remote_read
        from security.oidc_auth import VerifiedIdentity
        identity = VerifiedIdentity(subject="user-123", tenant_id="tenant-abc", claims={})
        environ = {"REMOTE_ADDR": "10.0.0.25", "HTTP_AUTHORIZATION": "Bearer signed-token"}
        old_required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            with patch("app.verify_bearer_identity", return_value=(identity, "verified")):
                read_allowed, read_reason = _authorize_remote_read(dict(environ))
                write_allowed, write_reason = _authorize_remote_mutation(dict(environ))
            self.assertFalse(read_allowed)
            self.assertFalse(write_allowed)
            self.assertIn("tenant-scoped storage", read_reason)
            self.assertIn("tenant-scoped storage", write_reason)
        finally:
            if old_required is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old_required

    def test_remote_non_get_post_api_methods_are_fail_closed(self):
        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            status, _, body = self.request("/api/preferences", method="DELETE", remote="10.0.0.25")
            self.assertEqual(status, "503 Service Unavailable")
            self.assertIn(b"OIDC", body)
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_remote_private_api_route_is_denied(self):
        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            status, _, body = self.request("/api/preferences", remote="10.0.0.25")
            self.assertEqual(status, "503 Service Unavailable")
            self.assertIn(b"OIDC", body)
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_verified_remote_identity_stays_blocked_until_tenant_storage_is_wired(self):
        from app import _authorize_remote_mutation, _authorize_remote_read

        old_remote = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        old_local = os.environ.get("CONTROLADOR_LOCAL_MUTATIONS_ALLOWED")
        os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
        os.environ["CONTROLADOR_LOCAL_MUTATIONS_ALLOWED"] = "false"
        identity = SimpleNamespace(subject="user-123", tenant_id="tenant-abc")
        try:
            with patch("app.verify_bearer_identity", return_value=(identity, "verified")):
                environ = {
                    "REMOTE_ADDR": "10.0.0.25",
                    "HTTP_HOST": "controlador.example.com",
                    "HTTP_AUTHORIZATION": "Bearer valid-test-token",
                }
                read_allowed, read_reason = _authorize_remote_read(dict(environ))
                mutation_allowed, mutation_reason = _authorize_remote_mutation(dict(environ))
            self.assertFalse(read_allowed)
            self.assertFalse(mutation_allowed)
            self.assertIn("tenant-scoped storage", read_reason)
            self.assertIn("tenant-scoped storage", mutation_reason)
        finally:
            if old_remote is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old_remote
            if old_local is None:
                os.environ.pop("CONTROLADOR_LOCAL_MUTATIONS_ALLOWED", None)
            else:
                os.environ["CONTROLADOR_LOCAL_MUTATIONS_ALLOWED"] = old_local


    def test_tenant_api_stays_closed_until_storage_readiness_is_approved(self):
        from app import _authorize_tenant_request

        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            environ = {"REMOTE_ADDR": "10.0.0.25", "HTTP_AUTHORIZATION": "Bearer signed-token"}
            with patch("app._tenant_storage_ready", return_value=False), patch("app.verify_bearer_identity") as verifier:
                allowed, reason = _authorize_tenant_request(environ)
            self.assertFalse(allowed)
            self.assertIn("storage readiness", reason)
            verifier.assert_not_called()
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_expired_tenant_bearer_token_returns_401_for_browser_refresh(self):
        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            with patch("app._tenant_storage_ready", return_value=True), patch("app.verify_bearer_identity", return_value=(None, "bearer access token is invalid or could not be verified")):
                status, _, body = self.request(
                    "/api/tenant/decisions",
                    remote="10.0.0.25",
                    headers={"HTTP_AUTHORIZATION": "Bearer expired-token"},
                )
            self.assertEqual(status, "401 Unauthorized")
            self.assertIn(b"bearer access token", body)
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_tenant_api_requires_verified_oidc_identity_and_remote_flag(self):
        from app import _authorize_tenant_request
        from security.oidc_auth import VerifiedIdentity

        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        identity = VerifiedIdentity(subject="user-123", tenant_id="tenant-abc", claims={})
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            environ = {"REMOTE_ADDR": "10.0.0.25", "HTTP_AUTHORIZATION": "Bearer signed-token"}
            with patch("app._tenant_storage_ready", return_value=True), patch("app.verify_bearer_identity", return_value=(identity, "verified")):
                allowed, _ = _authorize_tenant_request(environ)
            self.assertTrue(allowed)
            self.assertIs(environ["controlador.verified_identity"], identity)
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_verified_identity_only_opens_tenant_decision_routes(self):
        from app import _authorize_tenant_request, _authorize_remote_read
        from security.oidc_auth import VerifiedIdentity

        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        identity = VerifiedIdentity(subject="user-123", tenant_id="tenant-abc", claims={})
        environ = {"REMOTE_ADDR": "10.0.0.25", "HTTP_AUTHORIZATION": "Bearer signed-token"}
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            with patch("app._tenant_storage_ready", return_value=True), patch("app.verify_bearer_identity", return_value=(identity, "verified")):
                tenant_allowed, _ = _authorize_tenant_request(dict(environ))
                legacy_allowed, legacy_reason = _authorize_remote_read(dict(environ))
            self.assertTrue(tenant_allowed)
            self.assertFalse(legacy_allowed)
            self.assertIn("tenant-scoped storage", legacy_reason)
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_tenant_analyze_route_uses_request_scoped_service_and_never_authorizes_execution(self):
        from analysis.decision_record import DecisionRecord
        from security.oidc_auth import VerifiedIdentity

        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        identity = VerifiedIdentity(subject="user-123", tenant_id="tenant-abc", claims={})
        record = DecisionRecord(
            decision_id="d-analysis",
            created_at="2026-12-24T12:00:00+00:00",
            symbol="EURUSD",
            timeframe="5m",
            signal="AGUARDAR",
            score=0,
            confirmed=False,
            reason="Fonte de mercado ainda não verificada.",
        )
        service = SimpleNamespace(analyze=lambda payload, **kwargs: record)
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            with patch("app._tenant_storage_ready", return_value=True), patch("app.verify_bearer_identity", return_value=(identity, "verified")), patch("app._tenant_decision_service", return_value=service):
                status, _, body = self.request(
                    "/api/tenant/analyze",
                    method="POST",
                    payload={"score": 99, "confirmed": True, "tenant_id": "attacker-tenant"},
                    remote="10.0.0.25",
                    headers={"HTTP_AUTHORIZATION": "Bearer signed-token"},
                )
            self.assertEqual(status, "200 OK")
            payload = json.loads(body)
            self.assertEqual(payload["decision_id"], "d-analysis")
            self.assertEqual(payload["signal"], "AGUARDAR")
            self.assertFalse(payload["execution_allowed"])
            self.assertTrue(payload["tenant_scoped"])
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_tenant_outcome_route_uses_verified_request_context(self):
        from analysis.decision_record import DecisionRecord
        from security.oidc_auth import VerifiedIdentity

        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        identity = VerifiedIdentity(subject="user-123", tenant_id="tenant-abc", claims={})
        record = DecisionRecord(
            decision_id="d-outcome",
            created_at="2026-12-24T12:00:00+00:00",
            symbol="EURUSD",
            timeframe="5m",
            signal="AGUARDAR",
            score=0,
            confirmed=False,
            reason="Somente estudo.",
            outcome="WIN",
        )
        calls = {}
        def record_outcome(decision_id, outcome, **kwargs):
            calls.update(decision_id=decision_id, outcome=outcome, context=kwargs["context"])
            return record
        service = SimpleNamespace(record_outcome=record_outcome)
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            with patch("app._tenant_storage_ready", return_value=True), patch("app.verify_bearer_identity", return_value=(identity, "verified")), patch("app._tenant_decision_service", return_value=service):
                status, _, body = self.request(
                    "/api/tenant/outcome",
                    method="POST",
                    payload={"decision_id": "d-outcome", "outcome": "WIN"},
                    remote="10.0.0.25",
                    headers={"HTTP_AUTHORIZATION": "Bearer signed-token"},
                )
            self.assertEqual(status, "200 OK")
            payload = json.loads(body)
            self.assertEqual(payload["outcome"], "WIN")
            self.assertFalse(payload["execution_allowed"])
            self.assertEqual(calls["decision_id"], "d-outcome")
            self.assertEqual(calls["context"].tenant_id, "tenant-abc")
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_tenant_decision_history_route_uses_request_scoped_service(self):
        from security.oidc_auth import VerifiedIdentity

        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        identity = VerifiedIdentity(subject="user-123", tenant_id="tenant-abc", claims={})
        service = SimpleNamespace(memory_view=lambda **kwargs: [{"decision_id": "d-1"}])
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            with patch("app._tenant_storage_ready", return_value=True), patch("app.verify_bearer_identity", return_value=(identity, "verified")), patch("app._tenant_decision_service", return_value=service):
                status, _, body = self.request(
                    "/api/tenant/decisions",
                    remote="10.0.0.25",
                    headers={"HTTP_AUTHORIZATION": "Bearer signed-token"},
                )
            self.assertEqual(status, "200 OK")
            payload = json.loads(body)
            self.assertTrue(payload["tenant_scoped"])
            self.assertFalse(payload["execution_allowed"])
            self.assertEqual(payload["records"][0]["decision_id"], "d-1")
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old


    def test_auth_status_forces_remote_mode_for_non_loopback_host_when_flag_is_missing(self):
        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            status, _, body = self.request("/api/auth/status", remote="10.0.0.25")
            self.assertEqual(status, "200 OK")
            payload = json.loads(body)
            self.assertTrue(payload["remote_access_required"])
            self.assertFalse(payload["tenant_api_available"])
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_auth_status_keeps_allowlisted_loopback_local_but_treats_public_host_as_remote(self):
        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            local_status, _, local_body = self.request("/api/auth/status", remote="127.0.0.1")
            self.assertEqual(local_status, "200 OK")
            self.assertFalse(json.loads(local_body)["remote_access_required"])

            proxied_status, _, proxied_body = self.request(
                "/api/auth/status", remote="127.0.0.1",
                headers={"HTTP_HOST": "controlador.example.com"},
            )
            self.assertEqual(proxied_status, "200 OK")
            self.assertTrue(json.loads(proxied_body)["remote_access_required"])
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_auth_status_is_public_and_does_not_expose_supabase_keys(self):
        with patch.dict(os.environ, {
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true",
            "CONTROLADOR_TENANT_STORAGE_READY": "false",
            "CONTROLADOR_OIDC_ISSUER": "",
            "CONTROLADOR_OIDC_AUDIENCE": "",
            "CONTROLADOR_OIDC_JWKS_URL": "",
            "SUPABASE_URL": "https://project-ref.supabase.co",
            "SUPABASE_ANON_KEY": "public-anon-key",
        }, clear=False):
            status, _, body = self.request("/api/auth/status", remote="10.0.0.25")
        self.assertEqual(status, "200 OK")
        payload = json.loads(body)
        self.assertTrue(payload["supabase_auth_configured"])
        self.assertFalse(payload["oidc_verifier_configured"])
        self.assertFalse(payload["tenant_storage_ready"])
        self.assertFalse(payload["tenant_api_available"])
        self.assertNotIn("anon", body.decode().lower())
        self.assertNotIn("project-ref", body.decode())

    def test_tenant_api_readiness_requires_remote_oidc_and_storage_flags(self):
        settings = {
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true",
            "CONTROLADOR_TENANT_STORAGE_READY": "true",
            "CONTROLADOR_OIDC_ISSUER": "https://project-ref.supabase.co/auth/v1",
            "CONTROLADOR_OIDC_AUDIENCE": "authenticated",
            "CONTROLADOR_OIDC_JWKS_URL": "https://project-ref.supabase.co/auth/v1/.well-known/jwks.json",
            "SUPABASE_URL": "https://project-ref.supabase.co",
            "SUPABASE_ANON_KEY": "public-anon-key",
        }
        with patch.dict(os.environ, settings, clear=False):
            status, _, body = self.request("/api/auth/status", remote="10.0.0.25")
        self.assertEqual(status, "200 OK")
        payload = json.loads(body)
        self.assertTrue(payload["oidc_verifier_configured"])
        self.assertTrue(payload["tenant_storage_ready"])
        self.assertTrue(payload["tenant_api_available"])

    def test_password_login_has_a_separate_five_attempt_rate_limit(self):
        from app import AUTH_LOGIN_SECURITY

        AUTH_LOGIN_SECURITY._buckets.clear()
        session = {
            "access_token": "access",
            "refresh_token": "refresh",
            "expires_in": 3600,
            "token_type": "bearer",
            "user": {"id": "user-1", "email": "user@example.com"},
        }
        try:
            with patch.dict(os.environ, {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true"}, clear=False), patch("app._tenant_api_ready", return_value=True), patch("app.sign_in_with_password", return_value=session):
                statuses = []
                for _ in range(5):
                    status, _, _ = self.request(
                        "/api/auth/login",
                        method="POST",
                        payload={"email": "user@example.com", "password": "secret"},
                        remote="198.51.100.77",
                    )
                    statuses.append(status)
                blocked, _, body = self.request(
                    "/api/auth/login",
                    method="POST",
                    payload={"email": "user@example.com", "password": "secret"},
                    remote="198.51.100.77",
                )
            self.assertEqual(statuses, ["200 OK"] * 5)
            self.assertEqual(blocked, "429 Too Many Requests")
            self.assertIn(b"tentativas", body)
        finally:
            AUTH_LOGIN_SECURITY._buckets.clear()

    def test_auth_login_is_unavailable_until_remote_access_is_enabled(self):
        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "false"
            status, _, body = self.request(
                "/api/auth/login",
                method="POST",
                payload={"email": "user@example.com", "password": "secret"},
                remote="10.0.0.25",
            )
            self.assertEqual(status, "503 Service Unavailable")
            self.assertNotIn(b"secret", body)
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old

    def test_login_does_not_issue_session_before_tenant_storage_is_ready(self):
        with patch.dict(os.environ, {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true"}, clear=False), patch("app._tenant_api_ready", return_value=False), patch("app.sign_in_with_password") as sign_in:
            status, _, body = self.request(
                "/api/auth/login",
                method="POST",
                payload={"email": "user@example.com", "password": "secret"},
                remote="192.0.2.45",
            )
        self.assertEqual(status, "503 Service Unavailable")
        self.assertIn(b"persist", body)
        sign_in.assert_not_called()

    def test_remote_login_is_narrow_public_route_and_returns_session(self):
        session = {
            "access_token": "access",
            "refresh_token": "refresh",
            "expires_in": 3600,
            "token_type": "bearer",
            "user": {"id": "user-1", "email": "user@example.com"},
        }
        with patch.dict(os.environ, {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true"}, clear=False), patch("app._tenant_api_ready", return_value=True), patch("app.sign_in_with_password", return_value=session) as sign_in:
            status, _, body = self.request(
                "/api/auth/login",
                method="POST",
                payload={"email": "user@example.com", "password": "secret"},
                remote="10.0.0.25",
            )
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["session"], session)
        sign_in.assert_called_once_with("user@example.com", "secret")

    def test_refresh_and_logout_stay_blocked_until_tenant_storage_is_ready(self):
        with patch.dict(os.environ, {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true"}, clear=False), patch("app._tenant_api_ready", return_value=False), patch("app.refresh_session") as refresh, patch("app.sign_out") as signout:
            refresh_status, _, refresh_body = self.request(
                "/api/auth/refresh",
                method="POST",
                payload={"refresh_token": "refresh-token"},
                remote="10.0.0.25",
            )
            logout_status, _, logout_body = self.request(
                "/api/auth/logout",
                method="POST",
                payload={},
                remote="10.0.0.25",
                headers={"HTTP_AUTHORIZATION": "Bearer access-token"},
            )
        self.assertEqual(refresh_status, "503 Service Unavailable")
        self.assertEqual(logout_status, "503 Service Unavailable")
        self.assertIn(b"persist", refresh_body)
        self.assertIn(b"persist", logout_body)
        refresh.assert_not_called()
        signout.assert_not_called()

    def test_auth_refresh_uses_only_refresh_token_and_logout_requires_bearer(self):
        session = {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 3600,
            "token_type": "bearer",
            "user": {"id": "user-1", "email": "user@example.com"},
        }
        with patch.dict(os.environ, {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true"}, clear=False), patch("app._tenant_api_ready", return_value=True), patch("app.refresh_session", return_value=session) as refresh:
            status, _, body = self.request(
                "/api/auth/refresh",
                method="POST",
                payload={"refresh_token": "old-refresh"},
                remote="10.0.0.25",
            )
        self.assertEqual(status, "200 OK")
        self.assertEqual(json.loads(body)["session"], session)
        refresh.assert_called_once_with("old-refresh")

        with patch.dict(os.environ, {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true"}, clear=False), patch("app._tenant_api_ready", return_value=True), patch("app.sign_out") as signout:
            status, _, body = self.request(
                "/api/auth/logout",
                method="POST",
                payload={},
                remote="10.0.0.25",
                headers={"HTTP_AUTHORIZATION": "Bearer access-token"},
            )
        self.assertEqual(status, "200 OK")
        self.assertTrue(json.loads(body)["signed_out"])
        signout.assert_called_once_with("access-token")

    def test_auth_proxy_failure_returns_safe_status_without_credentials(self):
        from security.supabase_auth_proxy import SupabaseAuthError

        with patch.dict(os.environ, {"CONTROLADOR_REMOTE_ACCESS_REQUIRED": "true"}, clear=False), patch("app._tenant_api_ready", return_value=True), patch("app.sign_in_with_password", side_effect=SupabaseAuthError("Credenciais inválidas.", 401)):
            status, _, body = self.request(
                "/api/auth/login",
                method="POST",
                payload={"email": "user@example.com", "password": "never-echo-this"},
                remote="10.0.0.25",
            )
        self.assertEqual(status, "401 Unauthorized")
        self.assertNotIn(b"never-echo-this", body)

    def test_other_remote_post_routes_remain_blocked_without_tenant_authorization(self):
        old = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED")
        try:
            os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = "true"
            status, _, body = self.request(
                "/api/preferences",
                method="POST",
                payload={"selected_mode": "REAL"},
                remote="10.0.0.25",
            )
            self.assertEqual(status, "503 Service Unavailable")
            self.assertIn(b"OIDC", body)
        finally:
            if old is None:
                os.environ.pop("CONTROLADOR_REMOTE_ACCESS_REQUIRED", None)
            else:
                os.environ["CONTROLADOR_REMOTE_ACCESS_REQUIRED"] = old


if __name__ == "__main__":
    unittest.main()
