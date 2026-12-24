from __future__ import annotations

import base64
import json
import unittest

from security.oidc_auth import VerifiedIdentity
from storage.supabase_user_jwt_decision_store import SupabaseUserJwtDecisionStore


def legacy_key(role: str) -> str:
    payload = base64.urlsafe_b64encode(
        json.dumps({"role": role}).encode("utf-8")
    ).decode("ascii").rstrip("=")
    return f"header.{payload}.signature"


class SupabaseUserJwtDecisionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.identity = VerifiedIdentity(
            subject="user-1",
            tenant_id="tenant-1",
            claims={},
        )

    def test_rejects_legacy_service_role_key(self) -> None:
        with self.assertRaisesRegex(ValueError, "never service_role"):
            SupabaseUserJwtDecisionStore(
                access_token="user-access-token",
                identity=self.identity,
                supabase_url="https://example.supabase.co",
                anon_key=legacy_key("service_role"),
            )

    def test_accepts_legacy_anon_key(self) -> None:
        store = SupabaseUserJwtDecisionStore(
            access_token="user-access-token",
            identity=self.identity,
            supabase_url="https://example.supabase.co",
            anon_key=legacy_key("anon"),
        )
        self.assertEqual(store.identity.tenant_id, "tenant-1")

    def test_rejects_secret_key_format(self) -> None:
        with self.assertRaisesRegex(ValueError, "secret key"):
            SupabaseUserJwtDecisionStore(
                access_token="user-access-token",
                identity=self.identity,
                supabase_url="https://example.supabase.co",
                anon_key="sb_secret_never-use-this",
            )

    def test_rejects_cross_tenant_access_before_network_request(self) -> None:
        store = SupabaseUserJwtDecisionStore(
            access_token="user-access-token",
            identity=self.identity,
            supabase_url="https://example.supabase.co",
            anon_key="sb_publishable_test",
        )
        with self.assertRaisesRegex(PermissionError, "does not match"):
            store.list(tenant_id="tenant-2")


if __name__ == "__main__":
    unittest.main()
