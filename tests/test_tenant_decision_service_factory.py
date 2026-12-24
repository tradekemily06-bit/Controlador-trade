from __future__ import annotations

import unittest
from unittest.mock import patch

from integration.tenant_decision_service_factory import build_request_scoped_tenant_decision_service
from security.oidc_auth import VerifiedIdentity


class ConfiguredService:
    engine = object()
    senior_context = object()
    operational_risk_bridge = object()
    senior_analysis_gate = object()


class TenantDecisionServiceFactoryTests(unittest.TestCase):
    def setUp(self):
        self.environ = {"HTTP_AUTHORIZATION": "Bearer verified-user-jwt"}
        self.identity = VerifiedIdentity(
            subject="user-1",
            tenant_id="tenant-1",
            claims={"role": "authenticated"},
        )

    def test_factory_uses_request_scoped_supabase_store_and_existing_gates(self):
        with patch(
            "integration.tenant_decision_service_factory.build_request_scoped_supabase_decision_store",
            return_value=object(),
        ) as build_store:
            service = build_request_scoped_tenant_decision_service(
                self.environ,
                self.identity,
                ConfiguredService(),
            )

        build_store.assert_called_once_with(self.environ, self.identity)
        self.assertIs(service.engine, ConfiguredService.engine)
        self.assertIs(service.senior_context, ConfiguredService.senior_context)
        self.assertIs(service.operational_risk_bridge, ConfiguredService.operational_risk_bridge)
        self.assertIs(service.senior_analysis_gate, ConfiguredService.senior_analysis_gate)

    def test_missing_supabase_configuration_is_an_operational_failure(self):
        with patch(
            "integration.tenant_decision_service_factory.build_request_scoped_supabase_decision_store",
            side_effect=ValueError("SUPABASE_ANON_KEY is required"),
        ):
            with self.assertRaisesRegex(RuntimeError, "not configured"):
                build_request_scoped_tenant_decision_service(
                    self.environ,
                    self.identity,
                    ConfiguredService(),
                )

    def test_factory_fails_closed_when_existing_safety_gate_is_missing(self):
        configured = ConfiguredService()
        configured.senior_analysis_gate = None
        with patch(
            "integration.tenant_decision_service_factory.build_request_scoped_supabase_decision_store"
        ) as build_store:
            with self.assertRaises(RuntimeError):
                build_request_scoped_tenant_decision_service(
                    self.environ,
                    self.identity,
                    configured,
                )
        build_store.assert_not_called()


if __name__ == "__main__":
    unittest.main()
