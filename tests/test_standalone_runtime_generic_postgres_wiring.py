from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from integration.standalone_runtime import StandaloneRuntime
from integration.postgres_tenant_connection_timeframe_storage import PostgresTenantConnectionTimeframeStorage
from integration.postgres_news_evidence_store import PostgresNewsEvidenceStore
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_scoped_ecosystem_state import TenantBoundEcosystemStateStore


class _Factory:
    shared_database = True
    production_durable = True

    def __call__(self):
        raise AssertionError("wiring test must not open PostgreSQL")


class _CapturingRuntime(StandaloneRuntime):
    def __init__(self, **kwargs):
        self.kwargs = kwargs


class StandaloneRuntimeGenericPostgresWiringTests(unittest.TestCase):
    def test_shared_research_timeframe_calendar_and_ecosystem_adapters_are_wired(self):
        env = {
            "CONTROLADOR_SINGLE_USER_IDENTITY": "runtime-test-user",
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED": "0",
            "CONTROLADOR_MARKET_DATA_PROVIDERS": "",
            "CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED": "1",
            "CONTROLADOR_ECOSYSTEM_STATE_POSTGRES_ENABLED": "1",
            "CONTROLADOR_MARKET_SNAPSHOT_POSTGRES_ENABLED": "1",
            "CONTROLADOR_STRATEGY_TRIAL_POSTGRES_ENABLED": "1",
            "CONTROLADOR_OPERATION_LEARNING_POSTGRES_ENABLED": "1",
            "CONTROLADOR_ACCOUNT_TIMEFRAME_POSTGRES_ENABLED": "1",
            "CONTROLADOR_GENERIC_TIMEFRAME_POSTGRES_ENABLED": "1",
            "CONTROLADOR_ECONOMIC_CALENDAR_POSTGRES_ENABLED": "1",
            "CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED": "1",
        }
        factory = _Factory()
        with patch.dict(os.environ, env, clear=False), patch(
            "security.postgres_connection_factory.EnvironmentPostgresConnectionFactory.from_environment",
            return_value=factory,
        ):
            runtime = _CapturingRuntime.from_environment()
        kwargs = runtime.kwargs
        shared = kwargs["tenant_market_snapshot_storage"]
        self.assertIsInstance(shared, PostgresTenantConnectionTimeframeStorage)
        self.assertIs(kwargs["tenant_strategy_trial_storage"], shared)
        self.assertIs(kwargs["tenant_operation_learning_storage"], shared)
        self.assertIs(kwargs["tenant_connection_timeframe_storage"], shared)
        self.assertIs(kwargs["market_timeframe_storage"], shared)
        self.assertIsInstance(kwargs["tenant_state_storage"], PostgresTenantStorage)
        self.assertIsInstance(kwargs["ecosystem_state_storage"], TenantBoundEcosystemStateStore)
        self.assertIs(kwargs["ecosystem_state_storage"].state.storage, kwargs["tenant_state_storage"])
        self.assertIs(kwargs["economic_calendar_store"].storage, shared)
        self.assertIsInstance(kwargs["news_evidence_storage"], PostgresNewsEvidenceStore)
        self.assertEqual(kwargs["news_evidence_storage"].tenant_id, "local-single-user")
        self.assertEqual(kwargs["news_evidence_storage"].subject_id, "runtime-test-user")

    def test_ecosystem_state_postgres_requires_tenant_state_postgres(self):
        env = {
            "CONTROLADOR_SINGLE_USER_IDENTITY": "runtime-test-user",
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED": "0",
            "CONTROLADOR_MARKET_DATA_PROVIDERS": "",
            "CONTROLADOR_TENANT_STATE_POSTGRES_ENABLED": "0",
            "CONTROLADOR_ECOSYSTEM_STATE_POSTGRES_ENABLED": "1",
        }
        with patch.dict(os.environ, env, clear=False):
            with self.assertRaisesRegex(RuntimeError, "requires tenant state"):
                _CapturingRuntime.from_environment()

    def test_system_notification_outbox_is_selected_and_exclusive(self):
        class _Outbox:
            def __init__(self, connection_factory):
                self.connection_factory = connection_factory

        env = {
            "CONTROLADOR_SINGLE_USER_IDENTITY": "runtime-test-user",
            "CONTROLADOR_REMOTE_ACCESS_REQUIRED": "0",
            "CONTROLADOR_MARKET_DATA_PROVIDERS": "",
            "CONTROLADOR_SYSTEM_NOTIFICATION_OUTBOX_POSTGRES_ENABLED": "1",
            "CONTROLADOR_TENANT_NOTIFICATION_OUTBOX_POSTGRES_ENABLED": "0",
        }
        factory = _Factory()
        with patch.dict(os.environ, env, clear=False), patch(
            "security.postgres_connection_factory.EnvironmentPostgresConnectionFactory.from_environment",
            return_value=factory,
        ), patch("core.postgres_notification_outbox.PostgresPersistentNotificationOutbox", _Outbox):
            runtime = _CapturingRuntime.from_environment()
        self.assertIsInstance(runtime.kwargs["notification_outbox"], _Outbox)
        self.assertIs(runtime.kwargs["notification_outbox"].connection_factory, factory)

        env["CONTROLADOR_TENANT_NOTIFICATION_OUTBOX_POSTGRES_ENABLED"] = "1"
        with patch.dict(os.environ, env, clear=False):
            with self.assertRaisesRegex(RuntimeError, "must not be enabled together"):
                _CapturingRuntime.from_environment()
