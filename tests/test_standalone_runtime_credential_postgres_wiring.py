from __future__ import annotations

import os
import unittest
from unittest.mock import patch, sentinel

from integration.standalone_runtime import StandaloneRuntime
from security.tenant_scoped_ecosystem_state import TenantBoundEcosystemStateStore
from integration.postgres_news_evidence_store import PostgresNewsEvidenceStore
from integration.postgres_tenant_oauth_state import PostgresTenantOAuthStateStorage
from integration.postgres_tenant_oauth_token_storage import PostgresTenantOAuthTokenStorage
from integration.postgres_tenant_mt5_relay_token_storage import PostgresTenantMT5RelayTokenStorage
from integration.postgres_tenant_tradingview_webhook_storage import PostgresTenantTradingViewWebhookStorage
from integration.postgres_tenant_tradingview_alert_storage import PostgresTenantTradingViewAlertStorage


class _Factory:
    shared_database = True
    production_durable = True

    def __call__(self):
        raise AssertionError("adapter construction must not connect to PostgreSQL")


class _CapturingRuntime(StandaloneRuntime):
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class StandaloneRuntimeCredentialPostgresWiringTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {
            "CONTROLADOR_SINGLE_USER_IDENTITY": "runtime-test-user",
            "CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED": "1",
            "CONTROLADOR_TENANT_OAUTH_STATE_POSTGRES_ENABLED": "1",
            "CONTROLADOR_TENANT_OAUTH_TOKENS_POSTGRES_ENABLED": "1",
            "CONTROLADOR_TENANT_MT5_RELAY_TOKENS_POSTGRES_ENABLED": "1",
            "CONTROLADOR_TENANT_TRADINGVIEW_WEBHOOK_POSTGRES_ENABLED": "1",
            "CONTROLADOR_TENANT_TRADINGVIEW_ALERTS_POSTGRES_ENABLED": "1",
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED": "0",
            "CONTROLADOR_MARKET_DATA_PROVIDERS": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_all_credential_and_alert_flags_wire_attested_adapters(self):
        factory = _Factory()
        with patch(
            "security.postgres_connection_factory.EnvironmentPostgresConnectionFactory.from_environment",
            return_value=factory,
        ):
            runtime = _CapturingRuntime.from_environment()
        self.assertIsInstance(runtime.kwargs["news_evidence_storage"], PostgresNewsEvidenceStore)
        self.assertEqual(runtime.kwargs["news_evidence_storage"].tenant_id, "local-single-user")
        self.assertEqual(runtime.kwargs["news_evidence_storage"].subject_id, "runtime-test-user")
        self.assertIsInstance(runtime.kwargs["tenant_oauth_state_storage"], PostgresTenantOAuthStateStorage)
        self.assertIsInstance(runtime.kwargs["tenant_oauth_token_storage"], PostgresTenantOAuthTokenStorage)
        self.assertIsInstance(runtime.kwargs["tenant_mt5_relay_token_storage"], PostgresTenantMT5RelayTokenStorage)
        self.assertIsInstance(runtime.kwargs["tenant_tradingview_webhook_storage"], PostgresTenantTradingViewWebhookStorage)
        self.assertIsInstance(runtime.kwargs["tenant_tradingview_alert_storage"], PostgresTenantTradingViewAlertStorage)

    def test_oauth_state_and_token_flags_must_be_enabled_together(self):
        os.environ["CONTROLADOR_TENANT_OAUTH_TOKENS_POSTGRES_ENABLED"] = "0"
        with self.assertRaisesRegex(RuntimeError, "must be enabled together"):
            _CapturingRuntime.from_environment()

    def test_tradingview_webhook_and_alert_flags_must_be_enabled_together(self):
        os.environ["CONTROLADOR_TENANT_TRADINGVIEW_ALERTS_POSTGRES_ENABLED"] = "0"
        with self.assertRaisesRegex(RuntimeError, "must be enabled together"):
            _CapturingRuntime.from_environment()

    def test_system_notification_outbox_flag_wires_shared_postgres_adapter(self):
        os.environ["CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED"] = "1"
        factory = _Factory()
        with patch(
            "security.postgres_connection_factory.EnvironmentPostgresConnectionFactory.from_environment",
            return_value=factory,
        ), patch(
            "core.postgres_notification_outbox.PostgresPersistentNotificationOutbox",
            return_value=sentinel.system_outbox,
        ) as adapter:
            runtime = _CapturingRuntime.from_environment()
        adapter.assert_called_once_with(factory)
        self.assertIs(runtime.kwargs["notification_outbox"], sentinel.system_outbox)

    def test_system_and_tenant_notification_outboxes_cannot_be_enabled_together(self):
        os.environ["CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED"] = "1"
        os.environ["CONTROLADOR_TENANT_NOTIFICATION_OUTBOX_POSTGRES_ENABLED"] = "1"
        with self.assertRaisesRegex(RuntimeError, "must not be enabled together"):
            _CapturingRuntime.from_environment()

    def test_ecosystem_state_flag_requires_and_uses_tenant_state_adapter(self):
        os.environ["CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED"] = "1"
        os.environ["CONTROLADOR_ECOSYSTEM_STATE_POSTGRES_ENABLED"] = "1"
        factory = _Factory()
        with patch(
            "security.postgres_connection_factory.EnvironmentPostgresConnectionFactory.from_environment",
            return_value=factory,
        ):
            runtime = _CapturingRuntime.from_environment()
        store = runtime.kwargs["ecosystem_state_storage"]
        self.assertIsInstance(store, TenantBoundEcosystemStateStore)
        self.assertEqual(store.context.tenant_id, "local-single-user")
        self.assertEqual(store.context.subject_id, "runtime-test-user")

    def test_ecosystem_state_flag_requires_tenant_state_postgres(self):
        os.environ["CONTROLADOR_ECOSYSTEM_STATE_POSTGRES_ENABLED"] = "1"
        with self.assertRaisesRegex(RuntimeError, "requires tenant state"):
            _CapturingRuntime.from_environment()
