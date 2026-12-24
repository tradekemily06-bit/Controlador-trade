from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from security.oidc_auth import VerifiedIdentity
from storage.supabase_user_jwt_decision_store import SupabaseUserJwtDecisionStore


class FakeResponse:
    def __init__(self, payload=None):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8") if self.payload is not None else b""


class SupabaseUserJwtDecisionStoreTests(unittest.TestCase):
    def setUp(self):
        self.identity = VerifiedIdentity(
            subject="user-123",
            tenant_id="tenant-abc",
            claims={"role": "authenticated"},
        )
        self.store = SupabaseUserJwtDecisionStore(
            access_token="signed-user-jwt",
            identity=self.identity,
            supabase_url="https://example.supabase.co",
            anon_key="public-anon-key",
        )
        self.record = {
            "decision_id": "decision-1",
            "created_at": "2026-12-23T00:00:00+00:00",
            "signal": "AGUARDAR",
            "execution_allowed": False,
        }

    def test_save_uses_user_jwt_and_public_key_not_service_role(self):
        with patch(
            "storage.supabase_user_jwt_decision_store.urlopen",
            return_value=FakeResponse(),
        ) as open_url:
            self.store.save(self.record, tenant_id="tenant-abc")

        request = open_url.call_args.args[0]
        self.assertEqual(request.get_header("Authorization"), "Bearer signed-user-jwt")
        self.assertEqual(request.get_header("Apikey"), "public-anon-key")
        self.assertIn("on_conflict=tenant_id%2Cdecision_id", request.full_url)
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["tenant_id"], "tenant-abc")
        self.assertEqual(body["payload"], self.record)

    def test_other_tenant_is_rejected_before_network_access(self):
        with patch("storage.supabase_user_jwt_decision_store.urlopen") as open_url:
            with self.assertRaises(PermissionError):
                self.store.list(tenant_id="tenant-other")
        open_url.assert_not_called()

    def test_load_filters_by_bound_tenant_and_decision(self):
        expected = {"payload": self.record}
        with patch(
            "storage.supabase_user_jwt_decision_store.urlopen",
            return_value=FakeResponse([expected]),
        ) as open_url:
            result = self.store.load("decision-1", tenant_id="tenant-abc")

        self.assertEqual(result, self.record)
        request = open_url.call_args.args[0]
        self.assertIn("tenant_id=eq.tenant-abc", request.full_url)
        self.assertIn("decision_id=eq.decision-1", request.full_url)

    def test_missing_public_configuration_is_rejected(self):
        with self.assertRaises(ValueError):
            SupabaseUserJwtDecisionStore(
                access_token="jwt",
                identity=self.identity,
                supabase_url="http://example.supabase.co",
                anon_key="anon",
            )


    def test_rejects_legacy_service_role_key(self):
        import base64
        payload = base64.urlsafe_b64encode(json.dumps({"role": "service_role"}).encode()).decode().rstrip("=")
        with self.assertRaisesRegex(ValueError, "never service_role"):
            SupabaseUserJwtDecisionStore(
                access_token="jwt", identity=self.identity,
                supabase_url="https://example.supabase.co",
                anon_key=f"header.{payload}.signature",
            )

    def test_accepts_legacy_anon_key(self):
        import base64
        payload = base64.urlsafe_b64encode(json.dumps({"role": "anon"}).encode()).decode().rstrip("=")
        store = SupabaseUserJwtDecisionStore(
            access_token="jwt", identity=self.identity,
            supabase_url="https://example.supabase.co",
            anon_key=f"header.{payload}.signature",
        )
        self.assertEqual(store.identity.tenant_id, "tenant-abc")

    def test_rejects_secret_key_format(self):
        with self.assertRaisesRegex(ValueError, "secret key"):
            SupabaseUserJwtDecisionStore(
                access_token="jwt", identity=self.identity,
                supabase_url="https://example.supabase.co",
                anon_key="sb_secret_do_not_use",
            )


if __name__ == "__main__":
    unittest.main()
