import io
import json
import unittest
from urllib.error import HTTPError
from unittest.mock import patch

from security.supabase_auth_proxy import (
    SupabaseAuthError,
    is_supabase_auth_configured,
    refresh_session,
    sign_in_with_password,
    sign_out,
)


class FakeResponse:
    def __init__(self, payload=b"{}"):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=-1):
        return self.payload[:limit]


class SupabaseAuthProxyTests(unittest.TestCase):
    ENV = {
        "SUPABASE_URL": "https://project-ref.supabase.co",
        "SUPABASE_ANON_KEY": "public-anon-key",
    }

    def session_payload(self):
        return json.dumps({
            "access_token": "user-access-token",
            "refresh_token": "refresh-token",
            "expires_in": 3600,
            "token_type": "bearer",
            "user": {"id": "user-1", "email": "user@example.com", "app_metadata": {"tenant_id": "tenant-1"}},
            "service_role": "must-not-be-returned",
        }).encode()

    def test_password_sign_in_uses_https_and_anon_key_and_returns_minimal_session(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["headers"] = dict(request.header_items())
            seen["body"] = json.loads(request.data)
            seen["timeout"] = timeout
            return FakeResponse(self.session_payload())

        result = sign_in_with_password("user@example.com", "correct-password", environ=self.ENV, opener=opener)
        self.assertEqual(seen["url"], "https://project-ref.supabase.co/auth/v1/token?grant_type=password")
        self.assertEqual(seen["headers"]["Apikey"], "public-anon-key")
        self.assertEqual(seen["body"], {"email": "user@example.com", "password": "correct-password"})
        self.assertEqual(seen["timeout"], 10)
        self.assertEqual(set(result), {"access_token", "refresh_token", "expires_in", "token_type", "user"})
        self.assertNotIn("app_metadata", result["user"])
        self.assertNotIn("service_role", result)

    def test_refresh_uses_refresh_grant(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["body"] = json.loads(request.data)
            return FakeResponse(self.session_payload())

        result = refresh_session("refresh-token", environ=self.ENV, opener=opener)
        self.assertIn("grant_type=refresh_token", seen["url"])
        self.assertEqual(seen["body"], {"refresh_token": "refresh-token"})
        self.assertEqual(result["access_token"], "user-access-token")

    def test_missing_or_non_https_configuration_fails_closed(self):
        self.assertFalse(is_supabase_auth_configured({}))
        with self.assertRaises(SupabaseAuthError):
            sign_in_with_password("user@example.com", "password", environ={**self.ENV, "SUPABASE_URL": "http://project.supabase.co"})
        with self.assertRaises(SupabaseAuthError):
            sign_in_with_password("user@example.com", "password", environ={**self.ENV, "SUPABASE_URL": "https://user:pass@project.supabase.co"})

    def test_supabase_url_rejects_embedded_paths_queries_and_fragments(self):
        for invalid_url in (
            "https://project.supabase.co/untrusted",
            "https://project.supabase.co?override=1",
            "https://project.supabase.co#fragment",
        ):
            with self.subTest(url=invalid_url), self.assertRaises(SupabaseAuthError):
                sign_in_with_password(
                    "user@example.com",
                    "password",
                    environ={**self.ENV, "SUPABASE_URL": invalid_url},
                )

    def test_invalid_credentials_and_upstream_error_do_not_leak_provider_body(self):
        def opener(request, timeout):
            raise HTTPError(request.full_url, 400, "bad credentials", {}, io.BytesIO(b'{"error_description":"private provider detail"}'))

        with self.assertRaises(SupabaseAuthError) as caught:
            sign_in_with_password("user@example.com", "bad-password", environ=self.ENV, opener=opener)
        self.assertNotIn("private provider detail", str(caught.exception))
        self.assertNotIn("bad-password", str(caught.exception))

    def test_provider_rate_limit_is_returned_without_leaking_response(self):
        def opener(request, timeout):
            raise HTTPError(request.full_url, 429, "too many", {}, io.BytesIO(b'{"detail":"private rate limit metadata"}'))

        with self.assertRaises(SupabaseAuthError) as caught:
            sign_in_with_password("user@example.com", "password", environ=self.ENV, opener=opener)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertNotIn("private rate limit metadata", str(caught.exception))

    def test_invalid_session_response_is_rejected(self):
        with self.assertRaisesRegex(SupabaseAuthError, "sessão válida"):
            sign_in_with_password("user@example.com", "password", environ=self.ENV, opener=lambda *a, **k: FakeResponse(b'{"user":{}}'))

    def test_sign_out_revokes_with_user_bearer_token(self):
        seen = {}

        def opener(request, timeout):
            seen["url"] = request.full_url
            seen["headers"] = dict(request.header_items())
            return FakeResponse(b"")

        sign_out("user-access-token", environ=self.ENV, opener=opener)
        self.assertEqual(seen["url"], "https://project-ref.supabase.co/auth/v1/logout")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer user-access-token")


if __name__ == "__main__":
    unittest.main()
