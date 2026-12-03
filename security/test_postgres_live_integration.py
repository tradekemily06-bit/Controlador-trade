from __future__ import annotations

"""Opt-in integration tests against a real PostgreSQL server.

Set CONTROLADOR_TEST_POSTGRES_DSN and install psycopg (v3) to run these.
Every test creates an isolated schema and drops it afterward; it never uses
or modifies the application's default schema.
"""

import os
import unittest
from datetime import date, datetime, timezone
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import multiprocessing
import time
from uuid import uuid4

_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:  # pragma: no cover - depends on optional integration environment
    psycopg = None
    sql = None

from security.postgres_schema_migrations import PostgresMigrationError
from security.postgres_tenant_storage import PostgresTenantStorage
from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory
from integration.postgres_tenant_oauth_state import PostgresTenantOAuthStateStorage
from integration.postgres_tenant_oauth_token_storage import PostgresTenantOAuthTokenStorage
from integration.postgres_tenant_mt5_relay_token_storage import PostgresTenantMT5RelayTokenStorage
from integration.postgres_tenant_tradingview_webhook_storage import PostgresTenantTradingViewWebhookStorage
from integration.postgres_tenant_tradingview_alert_storage import PostgresTenantTradingViewAlertStorage
from integration.postgres_tenant_signal_evidence_storage import PostgresTenantSignalEvidenceStorage
from integration.postgres_tenant_connection_timeframe_storage import PostgresTenantConnectionTimeframeStorage
from integration.tenant_connection_timeframe_monitor import TenantConnectionTimeframeMonitor
from integration.market_timeframe_monitor import MarketTimeframeMonitor
from security.tenant_context import TenantContext
from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox
from core.ecosystem_notifications import EcosystemNotification, NotificationKind, NotificationSeverity
from integration.tenant_notification_dispatcher import TenantNotificationDispatcher
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from analysis.news_evidence_corroboration import NewsEvidenceRecord
from analysis.tenant_market_snapshot_store import TenantMarketSnapshotStore
from analysis.tenant_strategy_trial_ledger import TenantStrategyTrialLedger
from core.p122_broker_market_data import BrokerMarketDataSnapshot
from data.models import Candle
from integration.postgres_news_evidence_store import PostgresNewsEvidenceStore
from assistant.postgres_conversation_store import PostgresAssistantConversationStore
from integration.economic_calendar_ingestion import SQLiteEconomicCalendarStore
from analysis.economic_calendar import EconomicCalendarEvent, CalendarImpact, CalendarStatus
from analysis.tenant_operation_learning_store import TenantOperationLearningStore
from core.operation_learning_journal import OperationLearningNote, OperationOutcome
from core.p48_automation_outcome import AutomationOutcome
from core.p49_outcome_reconciliation import OutcomeReconciliation, ReconciliationState
from core.p47_automation_closure import AutomationLifecycleState
from types import SimpleNamespace
from finance.tenant_fiscal_store import TenantFiscalStoreFactory
from security.postgres_tenant_membership import PostgresTenantMembershipStore
from security.postgres_tenant_assertion import PostgresTenantAssertionSigner
from security.postgres_tenant_context import (
    PostgresTenantAssertionConnectionFactory,
    postgres_tenant_assertion_scope,
)


def _claim_notification_outbox_in_process(dsn: str, schema: str, limit: int, now: float, lease_seconds: float):
    """Open a fresh PostgreSQL connection in a spawned worker process."""
    import psycopg
    from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox

    class ProcessFactory:
        shared_database = True
        production_durable = True

        def __call__(self):
            return psycopg.connect(dsn, options=f"-c search_path={schema}")

    outbox = PostgresTenantNotificationOutbox(ProcessFactory())
    return [
        item.notification_id
        for item in outbox.claim_due(
            limit=limit, now=now, lease_seconds=lease_seconds
        )
    ]


def _claim_notification_and_hold_after_commit(
    dsn: str, schema: str, now: float, lease_seconds: float, ready, hold
):
    """Claim one row in a child process and stay alive until the parent kills it."""
    import psycopg
    from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox

    class ProcessFactory:
        shared_database = True
        production_durable = True

        def __call__(self):
            return psycopg.connect(dsn, options=f"-c search_path={schema}")

    outbox = PostgresTenantNotificationOutbox(ProcessFactory())
    claimed = outbox.claim_due(limit=1, now=now, lease_seconds=lease_seconds)
    ready.put(claimed[0] if claimed else None)
    hold.wait(120)


@unittest.skipUnless(_POSTGRES_DSN and psycopg is not None,
                     "requires CONTROLADOR_TEST_POSTGRES_DSN and psycopg v3")
class PostgreSQLLiveIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_POSTGRES_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_test_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        # Register cleanup immediately: unittest does not call tearDown when
        # setUp fails (for example, if schema initialization is rejected).
        self.addCleanup(self._drop_test_schema)

        class Factory:
            shared_database = True
            production_durable = True
            backup_restore_verified = True
            schema_migrations_allowed = True

            def __call__(_self):
                # Schema is generated locally from hex; options cannot inject SQL.
                return psycopg.connect(
                    _POSTGRES_DSN,
                    options=f"-c search_path={self.schema}",
                )

        self.factory = Factory()
        self.storage = PostgresTenantStorage(self.factory)
        self.storage.initialize_schema()
        self.oauth_state_storage = PostgresTenantOAuthStateStorage(self.factory)
        self.oauth_state_storage.initialize_schema()
        self.oauth_token_storage = PostgresTenantOAuthTokenStorage(self.factory)
        self.oauth_token_storage.initialize_schema()
        self.mt5_relay_storage = PostgresTenantMT5RelayTokenStorage(self.factory)
        self.mt5_relay_storage.initialize_schema()
        self.tradingview_storage = PostgresTenantTradingViewWebhookStorage(self.factory)
        self.tradingview_storage.initialize_schema()
        self.tradingview_alert_storage = PostgresTenantTradingViewAlertStorage(self.factory)
        self.tradingview_alert_storage.initialize_schema()
        self.signal_evidence_storage = PostgresTenantSignalEvidenceStorage(self.factory)
        self.signal_evidence_storage.initialize_schema()
        self.timeframe_storage = PostgresTenantConnectionTimeframeStorage(self.factory)
        self.timeframe_storage.initialize_schema()

    def _drop_test_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                sql.Identifier(self.schema)
            ))

    def test_backup_restore_attestation_replay_is_rejected_across_connections(self):
        # Exercise the production PostgreSQL consumer using independent
        # provider instances/connections against this isolated test schema.
        class ReplayProvider(EnvironmentPostgresConnectionFactory):
            def __call__(self):
                return self.factory()

        def provider():
            instance = object.__new__(ReplayProvider)
            instance.factory = self.factory
            return instance

        now = datetime.now(timezone.utc)
        proof = SimpleNamespace(
            attestation_id="restore-proof-replay-test",
            payload_sha256="a" * 64,
            signer_key_id="test-signer-v1",
            issued_at=now,
            expires_at=now.replace(year=now.year + 1),
        )
        self.assertTrue(provider().consume_backup_restore_attestation(proof))
        self.assertFalse(provider().consume_backup_restore_attestation(proof))
        altered = SimpleNamespace(
            attestation_id=proof.attestation_id,
            payload_sha256="b" * 64,
            signer_key_id=proof.signer_key_id,
            issued_at=proof.issued_at,
            expires_at=proof.expires_at,
        )
        self.assertFalse(provider().consume_backup_restore_attestation(altered))

    def test_real_database_enforces_tenant_and_subject_scope(self):
        owner_a = TenantContext("tenant-a", "subject-a")
        owner_b = TenantContext("tenant-b", "subject-a")
        same_tenant_other_subject = TenantContext("tenant-a", "subject-b")

        self.storage.put(owner_a, "private", {"secret": "A"})
        self.assertEqual(self.storage.get(owner_a, "private"), {"secret": "A"})
        self.assertIsNone(self.storage.get(owner_b, "private"))
        self.assertIsNone(self.storage.get(same_tenant_other_subject, "private"))

    def test_concurrent_duplicate_append_is_serialized(self):
        context = TenantContext("tenant-concurrent", "subject")
        def append():
            return self.storage.append_unique_list_item(
                context, "events", {"event_id": "same-event"},
                unique_field="event_id", limit=100,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: append(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(
            self.storage.get(context, "events"),
            [{"event_id": "same-event"}],
        )

    def test_real_migration_runner_rejects_checksum_drift(self):
        with self.factory() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE controlador_schema_migrations SET checksum=%s WHERE version=1",
                    ("0" * 64,),
                )
            connection.commit()

        with self.assertRaisesRegex(PostgresMigrationError, "history mismatch at version 1"):
            self.storage.initialize_schema()



    def test_postgres_oidc_membership_requires_provisioned_active_tenant_and_subject(self):
        class AdministrationFactory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return self.factory()

        # This legacy CRUD integration test uses the schema-owner fixture for
        # both paths; restricted identity/admin role separation is proved by
        # test_postgres_complete_tenant_rls.py against dedicated logins.
        store = PostgresTenantMembershipStore(
            self.factory,
            administration_connection_factory=AdministrationFactory(),
            schema_connection_factory=self.factory,
        )
        store.initialize_schema()
        issuer = "https://identity.example"
        tenant = "tenant-oidc"
        admin = "bootstrap-admin"
        self.assertTrue(store.provision_tenant(issuer, tenant, actor_subject=admin))
        self.assertFalse(store.is_active(
            issuer=issuer, tenant_id=tenant, subject_id="user-1"
        ))
        store.add_member(
            issuer, tenant, "user-1", roles=["member"], actor_subject=admin
        )
        self.assertTrue(store.is_active(
            issuer=issuer, tenant_id=tenant, subject_id="user-1"
        ))
        self.assertFalse(store.is_active(
            issuer=issuer, tenant_id=tenant, subject_id="user-2"
        ))
        self.assertTrue(store.revoke_member(
            issuer, tenant, "user-1", actor_subject=admin
        ))
        self.assertFalse(store.is_active(
            issuer=issuer, tenant_id=tenant, subject_id="user-1"
        ))
        store.add_member(
            issuer, tenant, "user-1", roles=["viewer"], actor_subject=admin
        )
        self.assertTrue(store.suspend_tenant(
            issuer, tenant, actor_subject=admin
        ))
        self.assertFalse(store.is_active(
            issuer=issuer, tenant_id=tenant, subject_id="user-1"
        ))
        self.assertTrue(store.activate_tenant(
            issuer, tenant, actor_subject=admin
        ))
        self.assertTrue(store.is_active(
            issuer=issuer, tenant_id=tenant, subject_id="user-1"
        ))

        connection = self.factory()
        try:
            with connection.cursor() as cursor:
                with self.assertRaises(Exception):
                    cursor.execute(
                        "DELETE FROM controlador_tenant_membership_audit "
                        "WHERE issuer=%s AND tenant_id=%s",
                        (issuer, tenant),
                    )
            connection.rollback()
        finally:
            connection.close()

    def test_postgres_tenant_fiscal_repositories_isolate_reserve_and_pending_queues(self):
        class ApplicationRoleFactory:
            shared_database = True
            production_durable = True
            backup_restore_verified = True

            def __call__(_self):
                connection = self.factory()
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SET ROLE controlador_app")
                except Exception:
                    connection.close()
                    raise
                return connection

        app_factory = ApplicationRoleFactory()
        scoped_factory = PostgresTenantAssertionConnectionFactory(app_factory)
        storage = PostgresTenantConnectionTimeframeStorage(
            scoped_factory, schema_connection_factory=scoped_factory
        )
        owner_a = TenantContext("tenant-fiscal", "subject-a")
        owner_b = TenantContext("tenant-fiscal", "subject-b")
        issuer = "https://identity.example"
        key_id = "fiscal-ci-" + self.schema[-16:]
        secret = b"fiscal-postgres-ci-signing-key-32-bytes"
        signer = PostgresTenantAssertionSigner(
            key_id=key_id, secret=secret,
            audience="controlador-postgres-rls", issuer=issuer, ttl_seconds=60,
        )
        contexts = (owner_a, owner_b)
        owner_ids = {
            context.key: f"tenant:{TenantFiscalStoreFactory._owner_digest(context)}"
            for context in contexts
        }
        self.admin.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
            VALUES (%s, %s, %s, TRUE)
            """,
            (key_id, secret, issuer),
        )
        with self.admin.cursor() as admin_cursor:
            admin_cursor.executemany(
                """
                INSERT INTO security.fiscal_owner_bindings(owner_id, issuer, tenant_id, subject_id)
                VALUES (%s, %s, %s, %s)
                """,
                [
                    (owner_ids[context.key], issuer, context.tenant_id, context.subject_id)
                    for context in contexts
                ],
            )

        def cleanup_test_identity():
            self.admin.execute(
                "DELETE FROM security.fiscal_owner_bindings WHERE owner_id = ANY(%s)",
                ([owner_ids[context.key] for context in contexts],),
            )
            self.admin.execute(
                "DELETE FROM security.rls_signing_keys WHERE key_id=%s", (key_id,)
            )

        self.addCleanup(cleanup_test_identity)

        def as_owner(context, callback, *args, **kwargs):
            assertion = signer.issue(
                tenant_id=context.tenant_id, subject_id=context.subject_id
            )
            with postgres_tenant_assertion_scope(assertion):
                return callback(*args, **kwargs)

        factory = as_owner(owner_a, TenantFiscalStoreFactory, "/tmp/controlador-fiscal-test", storage=storage)
        repos_a = as_owner(owner_a, factory.get, owner_a)
        repos_b = as_owner(owner_b, factory.get, owner_b)

        self.assertEqual(
            as_owner(owner_a, repos_a.reserve.settings, repos_a.owner_id),
            {"BR_DAY_TRADE": 20.0},
        )
        self.assertEqual(
            as_owner(owner_b, repos_b.reserve.settings, repos_b.owner_id),
            {"BR_DAY_TRADE": 20.0},
        )

        recorded = as_owner(
            owner_a,
            repos_a.reserve.record_realized_result,
            repos_a.owner_id,
            {
                "category": "BR_DAY_TRADE",
                "realized_result_brl": 100.0,
                "reference": "trade-2026-001",
                "occurred_on": "2026-11-29",
                "notes": "DEMO result record",
            },
        )
        self.assertEqual(recorded["reserve_amount_brl"], 20.0)
        summary_a = as_owner(
            owner_a, repos_a.reserve.summary, repos_a.owner_id, as_of=date(2026, 11, 29)
        )
        summary_b = as_owner(
            owner_b, repos_b.reserve.summary, repos_b.owner_id, as_of=date(2026, 11, 29)
        )
        self.assertEqual(summary_a["total_reserved_brl"], 20.0)
        self.assertEqual(summary_b["total_reserved_brl"], 0.0)

        foreign = as_owner(
            owner_a,
            repos_a.foreign_pending.add,
            repos_a.owner_id,
            {
                "reference": "foreign-001", "instrument": "ETF",
                "jurisdiction": "US", "original_currency": "USD",
                "original_amount": 250.0, "occurred_on": "2026-11-29",
            },
        )
        domestic = as_owner(
            owner_a,
            repos_a.domestic_pending.add,
            repos_a.owner_id,
            {
                "reference": "domestic-001", "instrument": "WIN",
                "occurred_on": "2026-11-29",
            },
        )
        foreign_a = as_owner(owner_a, repos_a.foreign_pending.list_pending, repos_a.owner_id)
        foreign_b = as_owner(owner_b, repos_b.foreign_pending.list_pending, repos_b.owner_id)
        domestic_a = as_owner(owner_a, repos_a.domestic_pending.list_pending, repos_a.owner_id)
        domestic_b = as_owner(owner_b, repos_b.domestic_pending.list_pending, repos_b.owner_id)
        self.assertEqual(foreign_a["total"], 1)
        self.assertEqual(foreign_b["total"], 0)
        self.assertEqual(domestic_a["total"], 1)
        self.assertEqual(domestic_b["total"], 0)
        self.assertEqual(foreign["status"], "PENDING_CLASSIFICATION")
        self.assertEqual(domestic["status"], "PENDING_CLASSIFICATION")
        self.assertEqual(factory.readiness()["remote_request_wiring"], "ENABLED_FAIL_CLOSED")
        self.assertTrue(factory.readiness()["remote_storage_attested"])
        self.assertFalse(factory.readiness()["production_ready"])

    def test_postgres_shared_public_news_evidence_uses_dedicated_service_identity(self):
        from datetime import datetime, timezone

        from analysis.news_evidence_corroboration import NewsEvidenceRecord
        from integration.postgres_news_evidence_store import PostgresNewsEvidenceStore
        from security.postgres_tenant_context import (
            BoundPostgresTenantAssertionConnectionFactory,
            PostgresTenantAssertionConnectionFactory,
        )
        from security.postgres_tenant_assertion import PostgresTenantAssertionSigner

        class ApplicationRoleFactory:
            shared_database = True
            production_durable = True
            backup_restore_verified = True

            def __call__(_self):
                connection = self.factory()
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SET ROLE controlador_app")
                except Exception:
                    connection.close()
                    raise
                return connection

        issuer = "https://identity.example"
        key_id = "news-ci-" + self.schema[-16:]
        secret = b"news-postgres-ci-signing-key-32-bytes"
        signer = PostgresTenantAssertionSigner(
            key_id=key_id, secret=secret,
            audience="controlador-postgres-rls", issuer=issuer, ttl_seconds=60,
        )
        service_tenant = "system-market-news"
        service_subject = "rss-ingestion-worker"
        other_tenant = "system-market-news-other"

        self.admin.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
            VALUES (%s, %s, %s, TRUE)
            """,
            (key_id, secret, issuer),
        )
        self.addCleanup(
            lambda: self.admin.execute(
                "DELETE FROM security.rls_signing_keys WHERE key_id=%s", (key_id,)
            )
        )

        scoped_factory = PostgresTenantAssertionConnectionFactory(ApplicationRoleFactory())
        service_factory = BoundPostgresTenantAssertionConnectionFactory(
            scoped_factory, signer,
            tenant_id=service_tenant, subject_id=service_subject,
        )
        store = PostgresNewsEvidenceStore(
            service_factory, tenant_id=service_tenant, subject_id=service_subject
        )
        store.initialize_schema()

        now = datetime.now(timezone.utc)
        record = NewsEvidenceRecord(
            evidence_id="news-" + self.schema[-16:],
            source_id="central-bank",
            source_tier="OFFICIAL_PRIMARY",
            source_host="centralbank.example",
            title="Central bank publishes policy statement",
            url="https://centralbank.example/press/policy-statement",
            published_at=now,
            ingested_at=now,
            event_categories=("MONETARY_POLICY",),
            affected_assets=("USD",),
            fingerprint="f" * 64,
            fact_status="UNVERIFIED_REPORT",
            corroboration_status="SINGLE_SOURCE",
            corroborating_source_ids=(),
            limitations=("headline_and_feed_summary_only",),
            summary="Public market information from a trusted feed",
        )
        self.assertTrue(store.append(record))
        self.assertFalse(store.append(record))
        self.assertEqual(store.load(limit=10), [record])

        other_factory = BoundPostgresTenantAssertionConnectionFactory(
            scoped_factory, signer,
            tenant_id=other_tenant, subject_id=service_subject,
        )
        other_store = PostgresNewsEvidenceStore(
            other_factory, tenant_id=other_tenant, subject_id=service_subject
        )
        other_store.initialize_schema()
        self.assertEqual(other_store.load(limit=10), [])

    def test_postgres_economic_calendar_store_persists_deduplicated_append_only_observations(self):
        storage = PostgresTenantConnectionTimeframeStorage(self.factory)
        store = SQLiteEconomicCalendarStore(storage=storage)
        store.initialize_schema()
        event = EconomicCalendarEvent(
            source_id="federal-reserve",
            source_event_id="fomc-2026-12-01",
            source_url="https://www.federalreserve.gov/newsevents/calendar.htm",
            source_tier="OFFICIAL_PRIMARY",
            title="Federal Open Market Committee decision",
            country_code="US",
            currency="USD",
            scheduled_at=datetime(2026, 12, 1, 19, 0, tzinfo=timezone.utc),
            observed_at=datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc),
            impact=CalendarImpact.HIGH,
            status=CalendarStatus.SCHEDULED,
        )
        self.assertEqual(store.append_batch([event]), 1)
        self.assertEqual(store.append_batch([event]), 0)
        rows = store.list_latest(
            start_at="2026-12-01T00:00:00+00:00",
            end_at="2026-12-02T00:00:00+00:00",
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_id"], "federal-reserve")
        self.assertEqual(rows[0]["status"], "SCHEDULED")

        connection = self.factory()
        try:
            with connection.cursor() as cursor:
                with self.assertRaises(Exception):
                    cursor.execute(
                        "DELETE FROM controlador_economic_calendar_observations "
                        "WHERE source_id=%s AND source_event_id=%s",
                        ("federal-reserve", "fomc-2026-12-01"),
                    )
            connection.rollback()
        finally:
            connection.close()

    def test_postgres_operation_learning_journal_is_owner_scoped_and_hash_chained(self):
        storage = PostgresTenantConnectionTimeframeStorage(self.factory)
        store = TenantOperationLearningStore(storage=storage)
        owner = TenantContext("tenant-learning", "subject-a")
        other = TenantContext("tenant-learning", "subject-b")
        note = OperationLearningNote(
            note_id="note-001",
            outcome=OperationOutcome.NOT_EXECUTED,
            what_happened="No order was submitted.",
            why_assessment="Research-only observation.",
            market_context="DEMO context",
            evidence=(),
            questions=(),
            lessons=(),
        )
        outcome = AutomationOutcome(
            cycle_id="cycle-001",
            terminal_state=list(AutomationLifecycleState)[0],
            observed_at=datetime(2026, 11, 30, 14, 0, tzinfo=timezone.utc),
            outcome="UNKNOWN",
            financial_result=None,
        )
        reconciliation = OutcomeReconciliation(
            cycle_id="cycle-001",
            state=ReconciliationState.UNVERIFIED,
            reason="No independently verified broker observation.",
        )
        handoff = SimpleNamespace(
            cycle_id="cycle-001", note=note, learning_eligible=False,
            evidence=None, execution_authorized=False,
        )
        result = SimpleNamespace(
            execution_authorized=False, handoff=handoff,
            outcome=outcome, reconciliation=reconciliation,
        )
        first = store.record_post_demo_result(owner, result)
        self.assertEqual(first["status"], "RECORDED")
        replay = store.record_post_demo_result(owner, result)
        self.assertEqual(replay["status"], "IDEMPOTENT_REPLAY")
        rows = store.list_for_owner(owner)
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["previous_hash"])
        self.assertFalse(rows[0]["learning_eligible"])
        self.assertFalse(rows[0]["execution_authorized"])
        self.assertEqual(store.list_for_owner(other), [])

    def test_postgres_strategy_trial_ledger_enforces_holdout_and_owner_isolation(self):
        storage = PostgresTenantConnectionTimeframeStorage(self.factory)
        ledger = TenantStrategyTrialLedger(storage=storage)
        owner = TenantContext("tenant-strategy", "subject-a")
        other = TenantContext("tenant-strategy", "subject-b")
        base = {
            "experiment_id": "experiment-001",
            "strategy_version": "strategy-v1",
            "dataset_id": "selection-data",
            "dataset_fingerprint": "a" * 64,
            "window_start": "2026-11-01T00:00:00+00:00",
            "window_end": "2026-11-10T00:00:00+00:00",
            "evaluated_at": "2026-11-11T00:00:00+00:00",
            "metrics": {"observations": 100, "drawdown": 0.12},
        }
        first = ledger.record_selection_trial(owner, trial_id="trial-001", **base)
        self.assertEqual(first["status"], "RECORDED")
        replay = ledger.record_selection_trial(owner, trial_id="trial-001", **base)
        self.assertEqual(replay["status"], "ALREADY_RECORDED")
        self.assertEqual(ledger.list_experiment(other, "experiment-001"), [])
        with self.assertRaises(ValueError):
            ledger.record_holdout_evaluation(
                owner,
                experiment_id="experiment-001",
                trial_id="holdout-001",
                strategy_version="strategy-v1",
                dataset_id="holdout-data",
                dataset_fingerprint="a" * 64,
                window_start="2026-11-12T00:00:00+00:00",
                window_end="2026-11-20T00:00:00+00:00",
                evaluated_at="2026-11-21T00:00:00+00:00",
                metrics={"observations": 20},
            )
        holdout = ledger.record_holdout_evaluation(
            owner,
            experiment_id="experiment-001",
            trial_id="holdout-001",
            strategy_version="strategy-v1",
            dataset_id="holdout-data",
            dataset_fingerprint="b" * 64,
            window_start="2026-11-12T00:00:00+00:00",
            window_end="2026-11-20T00:00:00+00:00",
            evaluated_at="2026-11-21T00:00:00+00:00",
            metrics={"observations": 20},
        )
        self.assertEqual(holdout["status"], "RECORDED")
        with self.assertRaises(ValueError):
            ledger.record_selection_trial(
                owner, trial_id="trial-after-holdout", **base
            )
        self.assertEqual(
            [item["phase"] for item in ledger.list_experiment(owner, "experiment-001")],
            ["SELECTION", "HOLDOUT"],
        )

    def test_postgres_market_snapshot_store_is_immutable_and_owner_scoped(self):
        storage = PostgresTenantConnectionTimeframeStorage(self.factory)
        store = TenantMarketSnapshotStore(storage=storage)
        owner = TenantContext("tenant-market", "subject-a")
        other = TenantContext("tenant-market", "subject-b")
        received = datetime(2026, 11, 30, 13, 0, tzinfo=timezone.utc)
        candle = Candle(
            timestamp=datetime(2026, 11, 30, 12, 55, tzinfo=timezone.utc),
            open=1.10, high=1.12, low=1.09, close=1.11, volume=250.0,
        )
        snapshot = BrokerMarketDataSnapshot(
            symbol="EURUSD", timeframe="M5", candles=(candle,),
            source="read-only-test-provider", received_at=received,
        )
        recorded = store.record(
            owner, snapshot_id="snapshot-001", source_id="provider-1", snapshot=snapshot
        )
        self.assertEqual(recorded["status"], "RECORDED")
        replay = store.record(
            owner, snapshot_id="snapshot-001", source_id="provider-1", snapshot=snapshot
        )
        self.assertEqual(replay["status"], "ALREADY_RECORDED")
        self.assertIsNone(store.get(other, "snapshot-001"))
        retrieved = store.get(owner, "snapshot-001")
        self.assertEqual(retrieved["payload_sha256"], recorded["payload_sha256"])
        self.assertEqual(retrieved["candle_count"], 1)

        changed_candle = Candle(
            timestamp=candle.timestamp, open=1.10, high=1.13,
            low=1.09, close=1.12, volume=250.0,
        )
        changed_snapshot = BrokerMarketDataSnapshot(
            symbol="EURUSD", timeframe="M5", candles=(changed_candle,),
            source="read-only-test-provider", received_at=received,
        )
        with self.assertRaises(ValueError):
            store.record(
                owner, snapshot_id="snapshot-001",
                source_id="provider-1", snapshot=changed_snapshot,
            )

        connection = self.factory()
        try:
            with connection.cursor() as cursor:
                with self.assertRaises(Exception):
                    cursor.execute(
                        "DELETE FROM controlador_tenant_market_snapshots "
                        "WHERE tenant_id=%s AND subject_id=%s AND snapshot_id=%s",
                        ("tenant-market", "subject-a", "snapshot-001"),
                    )
            connection.rollback()
        finally:
            connection.close()

    def test_postgres_assistant_conversation_store_is_owner_scoped_and_transactional(self):
        class ApplicationRoleFactory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                connection = self.factory()
                try:
                    with connection.cursor() as cursor:
                        cursor.execute("SET ROLE controlador_app")
                except Exception:
                    connection.close()
                    raise
                return connection

        raw_app_factory = ApplicationRoleFactory()
        scoped_factory = PostgresTenantAssertionConnectionFactory(raw_app_factory)
        store = PostgresAssistantConversationStore(
            scoped_factory, schema_connection_factory=scoped_factory
        )

        owner = TenantContext("tenant-assistant", "subject-alice")
        other_subject = TenantContext("tenant-assistant", "subject-bob")
        other_tenant = TenantContext("tenant-assistant-other", "subject-alice")
        issuer = "https://identity.example"
        key_id = "assistant-ci-" + self.schema[-16:]
        secret = b"assistant-postgres-ci-signing-key-32-bytes"
        signer = PostgresTenantAssertionSigner(
            key_id=key_id,
            secret=secret,
            audience="controlador-postgres-rls",
            issuer=issuer,
            ttl_seconds=60,
        )
        contexts = (owner, other_subject, other_tenant)
        bindings = [
            (store._scope(context)[2], issuer, context.tenant_id, context.subject_id)
            for context in contexts
        ]

        # Provision only test identities through the privileged fixture connection.
        # Runtime queries below use the restricted application role plus signed
        # transaction-local assertions, matching the production request boundary.
        self.admin.execute(
            """
            INSERT INTO security.rls_signing_keys(key_id, secret, issuer, active)
            VALUES (%s, %s, %s, TRUE)
            """,
            (key_id, secret, issuer),
        )
        with self.admin.cursor() as admin_cursor:
            admin_cursor.executemany(
                """
                INSERT INTO security.assistant_owner_bindings(owner, issuer, tenant_id, subject_id)
                VALUES (%s, %s, %s, %s)
                """,
                bindings,
            )

        def cleanup_test_identity():
            self.admin.execute(
                "DELETE FROM security.assistant_owner_bindings WHERE owner = ANY(%s)",
                ([row[0] for row in bindings],),
            )
            self.admin.execute(
                "DELETE FROM security.rls_signing_keys WHERE key_id=%s",
                (key_id,),
            )

        self.addCleanup(cleanup_test_identity)

        def as_owner(context, callback, *args, **kwargs):
            assertion = signer.issue(
                tenant_id=context.tenant_id, subject_id=context.subject_id
            )
            with postgres_tenant_assertion_scope(assertion):
                return callback(*args, **kwargs)

        as_owner(owner, store.initialize_schema)

        conversation_id = as_owner(
            owner, store.append, owner, None, "user", "Como está o EURUSD?"
        )
        self.assertTrue(conversation_id)
        self.assertEqual(len(as_owner(owner, store.list, owner)), 1)
        self.assertEqual(as_owner(other_subject, store.list, other_subject), [])
        self.assertEqual(as_owner(other_tenant, store.list, other_tenant), [])

        as_owner(
            owner, store.append, owner, conversation_id, "assistant",
            "Dados atuais ainda precisam ser verificados."
        )
        history = as_owner(owner, store.history, owner, conversation_id, limit=10)
        self.assertEqual([item["role"] for item in history], ["user", "assistant"])
        with self.assertRaises(PermissionError):
            as_owner(other_subject, store.history, other_subject, conversation_id)
        with self.assertRaises(PermissionError):
            as_owner(other_tenant, store.history, other_tenant, conversation_id)
        with self.assertRaises(PermissionError):
            as_owner(other_subject, store.delete, other_subject, conversation_id)
        self.assertTrue(as_owner(owner, store.delete, owner, conversation_id))
        self.assertEqual(as_owner(owner, store.list, owner), [])

    def test_postgres_news_evidence_store_is_append_only_and_owner_scoped(self):
        owner_store = PostgresNewsEvidenceStore(
            self.factory, tenant_id="tenant-news", subject_id="subject-a"
        )
        owner_store.initialize_schema()
        other_store = PostgresNewsEvidenceStore(
            self.factory, tenant_id="tenant-news", subject_id="subject-b"
        )
        other_store.initialize_schema()
        published = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
        ingested = datetime(2026, 11, 30, 12, 1, tzinfo=timezone.utc)
        record = NewsEvidenceRecord(
            evidence_id="news-event-001",
            source_id="central-bank",
            source_tier="OFFICIAL_PRIMARY",
            source_host="example.gov",
            title="Policy announcement",
            url="https://example.gov/news/001",
            published_at=published,
            ingested_at=ingested,
            event_categories=("MONETARY_POLICY",),
            affected_assets=("EURUSD",),
            fingerprint="a" * 64,
            fact_status="CONFIRMED_SOURCE_STATEMENT",
            corroboration_status="SINGLE_SOURCE",
            corroborating_source_ids=(),
            limitations=("Not a directional trading signal",),
        )
        self.assertTrue(owner_store.append(record))
        self.assertFalse(owner_store.append(record))
        self.assertEqual(owner_store.load(), [record])
        self.assertEqual(other_store.load(), [])

        connection = self.factory()
        try:
            with connection.cursor() as cursor:
                with self.assertRaises(Exception):
                    cursor.execute(
                        "UPDATE controlador_tenant_news_evidence SET source_id=%s "
                        "WHERE tenant_id=%s AND subject_id=%s AND evidence_id=%s",
                        ("tampered", "tenant-news", "subject-a", "news-event-001"),
                    )
            connection.rollback()
        finally:
            connection.close()

    def test_runtime_dispatcher_uses_shared_postgres_notification_outbox(self):
        outbox = PostgresTenantNotificationOutbox(self.factory)
        state = TenantScopedEcosystemState(self.storage)
        dispatcher = TenantNotificationDispatcher(state, outbox=outbox)
        owner = TenantContext("tenant-dispatch", "subject-a")
        event = EcosystemNotification(
            notification_id="market-eurusd-5m",
            kind=NotificationKind.MARKET,
            severity=NotificationSeverity.IMPORTANT,
            title="EURUSD — COMPRA",
            message="Ciclo atualizado; revisão manual necessária.",
            requires_attention=True,
        )
        self.assertTrue(dispatcher.publish(owner, event))
        self.assertFalse(dispatcher.publish(owner, event))
        self.assertEqual(len(state.load_notifications(owner)), 1)

        class Sink:
            def __init__(self):
                self.deliveries = []

            def deliver(self, idempotency_key, recipient, payload):
                self.deliveries.append((idempotency_key, dict(recipient), dict(payload)))

        sink = Sink()
        result = outbox.dispatch_due(sink)
        self.assertEqual(result.claimed, 1)
        self.assertEqual(result.delivered, 1)
        self.assertEqual(
            sink.deliveries[0][1],
            {"tenant_id": "tenant-dispatch", "subject_id": "subject-a"},
        )
        self.assertEqual(outbox.status_counts(owner)["PROVIDER_ACCEPTED"], 1)
        self.assertEqual(outbox.status_counts(owner)["DELIVERED"], 0)

    def test_postgres_notification_outbox_is_atomic_and_tenant_scoped(self):
        outbox = PostgresTenantNotificationOutbox(self.factory)
        owner_a = TenantContext("tenant-a", "subject-a")
        owner_b = TenantContext("tenant-b", "subject-a")
        event = {"notification_id": "same-id", "kind": "signal", "message": "ready"}
        self.assertTrue(outbox.publish(owner_a, event, now=100.0))
        self.assertFalse(outbox.publish(owner_a, event, now=101.0))
        self.assertTrue(outbox.publish(owner_b, event, now=102.0))
        self.assertEqual(outbox.status_counts(owner_a)["PENDING"], 1)
        self.assertEqual(outbox.status_counts(owner_b)["PENDING"], 1)

    def test_concurrent_workers_claim_disjoint_notification_rows(self):
        # Publish once in the test process; claim from independent OS workers.
        publisher = PostgresTenantNotificationOutbox(self.factory)
        context = TenantContext("tenant-claims", "subject")
        for index in range(4):
            self.assertTrue(publisher.publish(
                context,
                {"notification_id": f"event-{index}", "kind": "test"},
                now=100.0,
            ))

        # Spawn independent OS processes. Each process imports its own
        # adapter instance and opens its own PostgreSQL connection; no Python
        # object, thread lock or in-memory lease state is shared.
        with ProcessPoolExecutor(
            max_workers=2,
            mp_context=multiprocessing.get_context("spawn"),
        ) as pool:
            futures = [
                pool.submit(
                    _claim_notification_outbox_in_process,
                    _POSTGRES_DSN,
                    self.schema,
                    2,
                    100.0,
                    30.0,
                )
                for _ in range(2)
            ]
            batches = [future.result(timeout=20) for future in futures]
        claimed_ids = [notification_id for batch in batches for notification_id in batch]
        self.assertEqual(len(claimed_ids), 4)
        self.assertEqual(len(set(claimed_ids)), 4)

    def test_expired_lease_reclaim_fences_stale_worker_acknowledgement(self):
        publisher = PostgresTenantNotificationOutbox(self.factory)
        stale_worker = PostgresTenantNotificationOutbox(self.factory)
        recovery_worker = PostgresTenantNotificationOutbox(self.factory)
        context = TenantContext("tenant-fence", "subject")
        publisher.publish(
            context, {"notification_id": "fenced-event", "kind": "test"}, now=100.0
        )
        first = stale_worker.claim_due(limit=1, now=100.0, lease_seconds=5.0)[0]
        second = recovery_worker.claim_due(limit=1, now=106.0, lease_seconds=5.0)[0]
        self.assertNotEqual(first.lease_token, second.lease_token)
        self.assertFalse(stale_worker.mark_delivered(first, now=107.0))
        self.assertTrue(recovery_worker.mark_delivered(second, now=107.0))
        self.assertEqual(recovery_worker.status_counts(context)["PROVIDER_ACCEPTED"], 1)

    def test_notification_lease_renewal_extends_only_current_live_fence(self):
        outbox = PostgresTenantNotificationOutbox(self.factory)
        context = TenantContext("tenant-lease-renewal", "subject")
        self.assertTrue(outbox.publish(
            context,
            {"notification_id": "renewal-event", "kind": "test"},
            now=100.0,
        ))
        first = outbox.claim_due(limit=1, now=100.0, lease_seconds=5.0)[0]
        self.assertTrue(outbox.renew_lease(first, lease_seconds=20.0, now=103.0))
        self.assertEqual(outbox.claim_due(limit=1, now=110.0, lease_seconds=5.0), ())
        self.assertFalse(outbox.mark_provider_accepted(first, now=110.0))
        recovered = outbox.claim_due(limit=1, now=124.0, lease_seconds=10.0)
        self.assertEqual(len(recovered), 1)
        self.assertNotEqual(recovered[0].lease_token, first.lease_token)
        self.assertFalse(outbox.renew_lease(first, lease_seconds=30.0, now=125.0))
        self.assertTrue(outbox.mark_provider_accepted(recovered[0], now=125.0))

    def test_slow_provider_delivery_keeps_postgres_lease_alive(self):
        outbox = PostgresTenantNotificationOutbox(self.factory)
        context = TenantContext("tenant-slow-provider", "subject")
        self.assertTrue(outbox.publish(
            context,
            {"notification_id": "slow-provider-event", "kind": "test"},
        ))

        class SlowSink:
            def deliver(self, idempotency_key, recipient, payload):
                time.sleep(2.0)

        result = outbox.dispatch_due(SlowSink(), limit=1, lease_seconds=1.0)
        self.assertEqual(result.claimed, 1)
        self.assertEqual(result.provider_accepted, 1)
        self.assertEqual(outbox.claim_due(limit=1, lease_seconds=5.0), ())
        self.assertEqual(outbox.status_counts(context)["PROVIDER_ACCEPTED"], 1)
        self.assertEqual(recovery_worker.status_counts(context)["DELIVERED"], 0)


    def test_postgres_oauth_state_is_single_use_and_tenant_scoped(self):
        owner = TenantContext("tenant-oauth", "subject-a")
        state_hash = "a" * 64
        self.oauth_state_storage.issue_state(
            state_hash, owner, "connection-1", "ctrader_open_api",
            "2030-01-01T00:00:00+00:00", "2026-11-29T12:00:00+00:00",
        )
        consumed = self.oauth_state_storage.consume_state(
            state_hash, "2026-11-29T12:01:00+00:00"
        )
        self.assertEqual(
            consumed, ("tenant-oauth", "subject-a", "connection-1", "ctrader_open_api")
        )
        self.assertIsNone(self.oauth_state_storage.consume_state(
            state_hash, "2026-11-29T12:02:00+00:00"
        ))

    def test_concurrent_oauth_callbacks_only_consume_state_once(self):
        owner = TenantContext("tenant-oauth-race", "subject")
        state_hash = "b" * 64
        self.oauth_state_storage.issue_state(
            state_hash, owner, "connection-race", "ctrader_open_api",
            "2030-01-01T00:00:00+00:00", "2026-11-29T12:00:00+00:00",
        )

        def consume(_):
            return self.oauth_state_storage.consume_state(
                state_hash, "2026-11-29T12:01:00+00:00"
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(consume, range(2)))
        self.assertEqual(sum(result is not None for result in results), 1)

    def test_expired_oauth_state_cannot_be_consumed(self):
        owner = TenantContext("tenant-oauth-expired", "subject")
        state_hash = "c" * 64
        self.oauth_state_storage.issue_state(
            state_hash, owner, "connection-expired", "ctrader_open_api",
            "2026-11-29T11:59:00+00:00", "2026-11-29T11:00:00+00:00",
        )
        self.assertIsNone(self.oauth_state_storage.consume_state(
            state_hash, "2026-11-29T12:00:00+00:00"
        ))



    def test_postgres_oauth_tokens_are_encrypted_tenant_scoped_and_revocable(self):
        owner_a = TenantContext("tenant-token-a", "subject-a")
        owner_b = TenantContext("tenant-token-b", "subject-a")
        expires = "2030-01-01T00:00:00+00:00"
        updated = "2026-11-29T12:00:00+00:00"
        self.oauth_token_storage.store_token(
            owner_a, "connection-1", "ctrader_open_api", "kms-key-1",
            "Y2lwaGVydGV4dA==", expires, '["accounts","trading"]', updated,
        )
        self.oauth_token_storage.store_token(
            owner_b, "connection-1", "ctrader_open_api", "kms-key-2",
            "b3RoZXItY2lwaGVydGV4dA==", expires, '["accounts"]', updated,
        )

        row_a = self.oauth_token_storage.get_token(owner_a, "connection-1")
        row_b = self.oauth_token_storage.get_token(owner_b, "connection-1")
        self.assertEqual(row_a[1], "kms-key-1")
        self.assertEqual(row_a[2], "Y2lwaGVydGV4dA==")
        self.assertEqual(row_b[1], "kms-key-2")
        self.assertEqual(
            self.oauth_token_storage.list_refresh_owners(10),
            [("tenant-token-a", "subject-a"), ("tenant-token-b", "subject-a")],
        )
        self.assertEqual(
            self.oauth_token_storage.list_owner_connection_ids(owner_a),
            ["connection-1"],
        )
        self.assertEqual(
            self.oauth_token_storage.refresh_candidates(
                owner_a, "2030-01-01T00:00:00+00:00", 10
            ),
            [("connection-1", "ctrader_open_api", expires)],
        )

        self.assertTrue(self.oauth_token_storage.revoke_token(
            owner_a, "connection-1", "2026-11-29T12:05:00+00:00"
        ))
        revoked = self.oauth_token_storage.get_token(owner_a, "connection-1")
        self.assertEqual(revoked[2], "")
        self.assertIsNotNone(revoked[5])
        self.assertFalse(self.oauth_token_storage.revoke_token(
            owner_a, "connection-1", "2026-11-29T12:06:00+00:00"
        ))
        self.assertEqual(
            self.oauth_token_storage.list_refresh_owners(10),
            [("tenant-token-b", "subject-a")],
        )

    def test_postgres_oauth_token_adapter_requires_schema_initialization(self):
        class Factory:
            shared_database = True
            production_durable = True
            backup_restore_verified = True
            schema_migrations_allowed = True

            def __call__(_self):
                return self.factory()

        adapter = PostgresTenantOAuthTokenStorage(Factory())
        with self.assertRaisesRegex(RuntimeError, "schema has not been initialized"):
            adapter.get_token(TenantContext("tenant", "subject"), "connection")


    def test_postgres_mt5_relay_tokens_are_hash_only_tenant_scoped_and_replaceable(self):
        owner_a = TenantContext("tenant-relay-a", "subject-a")
        owner_b = TenantContext("tenant-relay-b", "subject-a")
        first_hash = "a" * 64
        second_hash = "b" * 64
        other_hash = "c" * 64

        self.mt5_relay_storage.issue_token(
            first_hash, owner_a, "connection-1", "mt5_source_first"
        )
        self.mt5_relay_storage.issue_token(
            second_hash, owner_a, "connection-1", "mt5_source_second"
        )
        self.mt5_relay_storage.issue_token(
            other_hash, owner_b, "connection-1", "mt5_source_other_tenant"
        )

        self.assertIsNone(self.mt5_relay_storage.resolve_token(first_hash))
        self.assertEqual(
            self.mt5_relay_storage.resolve_token(second_hash),
            ("tenant-relay-a", "subject-a", "connection-1"),
        )
        self.assertEqual(
            self.mt5_relay_storage.resolve_token(other_hash),
            ("tenant-relay-b", "subject-a", "connection-1"),
        )
        self.assertEqual(
            self.mt5_relay_storage.source_id(owner_a, "connection-1"),
            "mt5_source_second",
        )
        self.assertTrue(self.mt5_relay_storage.revoke_token(owner_a, "connection-1"))
        self.assertIsNone(self.mt5_relay_storage.resolve_token(second_hash))
        self.assertIsNone(self.mt5_relay_storage.source_id(owner_a, "connection-1"))
        self.assertFalse(self.mt5_relay_storage.revoke_token(owner_a, "connection-1"))
        # Revocation of one tenant cannot affect another tenant's relay.
        self.assertEqual(
            self.mt5_relay_storage.resolve_token(other_hash),
            ("tenant-relay-b", "subject-a", "connection-1"),
        )

    def test_postgres_mt5_relay_storage_rejects_non_sha256_hashes(self):
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.mt5_relay_storage.resolve_token("not-a-hash")


    def test_postgres_tradingview_webhook_hashes_are_tenant_scoped_replaceable_and_revocable(self):
        owner_a = TenantContext("tenant-tv-a", "subject-a")
        owner_b = TenantContext("tenant-tv-b", "subject-a")
        first_hash = "d" * 64
        second_hash = "e" * 64
        other_hash = "f" * 64

        self.tradingview_storage.issue_secret(first_hash, owner_a, "connection-tv")
        self.tradingview_storage.issue_secret(second_hash, owner_a, "connection-tv")
        self.tradingview_storage.issue_secret(other_hash, owner_b, "connection-tv")

        self.assertIsNone(self.tradingview_storage.resolve_secret(first_hash))
        self.assertEqual(
            self.tradingview_storage.resolve_secret(second_hash),
            ("tenant-tv-a", "subject-a", "connection-tv"),
        )
        self.assertEqual(
            self.tradingview_storage.resolve_secret(other_hash),
            ("tenant-tv-b", "subject-a", "connection-tv"),
        )
        self.assertTrue(
            self.tradingview_storage.verify_secret(owner_a, "connection-tv", second_hash)
        )
        self.assertFalse(
            self.tradingview_storage.verify_secret(owner_b, "connection-tv", second_hash)
        )
        self.assertTrue(self.tradingview_storage.revoke_secret(owner_a, "connection-tv"))
        self.assertFalse(
            self.tradingview_storage.verify_secret(owner_a, "connection-tv", second_hash)
        )
        self.assertIsNone(self.tradingview_storage.resolve_secret(second_hash))
        self.assertFalse(self.tradingview_storage.revoke_secret(owner_a, "connection-tv"))
        self.assertTrue(
            self.tradingview_storage.verify_secret(owner_b, "connection-tv", other_hash)
        )

    def test_postgres_tradingview_storage_rejects_non_sha256_hashes(self):
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.tradingview_storage.resolve_secret("not-a-hash")


    def test_postgres_tradingview_alert_events_are_deduplicated_and_tenant_scoped(self):
        owner_a = TenantContext("tenant-alert-a", "subject-a")
        owner_b = TenantContext("tenant-alert-b", "subject-a")
        event = {
            "event_id": "alert-000001",
            "ticker": "EURUSD",
            "interval": "5",
            "action": "BUY",
            "price": 1.085,
            "fired_at": "2026-11-29T12:00:00+00:00",
        }
        received = "2026-11-29T12:00:01+00:00"
        self.assertTrue(self.tradingview_alert_storage.record_event(
            owner_a, "connection-1", event, received
        ))
        self.assertFalse(self.tradingview_alert_storage.record_event(
            owner_a, "connection-1", event, received
        ))
        self.assertTrue(self.tradingview_alert_storage.record_event(
            owner_b, "connection-1", event, received
        ))
        self.assertEqual(
            self.tradingview_alert_storage.list_events(owner_a, "connection-1"),
            [{
                "event_id": "alert-000001", "ticker": "EURUSD",
                "interval": "5", "action": "BUY", "price": 1.085,
                "fired_at": event["fired_at"], "received_at": received,
            }],
        )
        self.assertEqual(
            self.tradingview_alert_storage.list_events(owner_b, "connection-1")[0]["event_id"],
            "alert-000001",
        )
        self.assertEqual(
            self.tradingview_alert_storage.list_events(
                TenantContext("tenant-alert-a", "different-subject"), "connection-1"
            ),
            [],
        )

    def test_postgres_tradingview_alert_storage_requires_schema_initialization(self):
        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return self.factory()

        adapter = PostgresTenantTradingViewAlertStorage(Factory())
        with self.assertRaisesRegex(RuntimeError, "schema has not been initialized"):
            adapter.list_events(TenantContext("tenant", "subject"), "connection-1")


    def test_postgres_signal_evidence_is_immutable_tenant_scoped_and_resolves_exact_next_candle(self):
        owner_a = TenantContext("tenant-signal-a", "subject-a")
        owner_b = TenantContext("tenant-signal-b", "subject-a")
        expected = (
            "connection-1", "signal-0001", "EURUSD", "1m", "COMPRA",
            "technical-v1", 75.0, "EVIDENCE_STRENGTH_NOT_WIN_PROBABILITY",
            "2026-11-27T10:01:00+00:00", "2026-11-27T10:01:02+00:00",
            "2026-11-27T10:02:00+00:00", "REAL_MARKET_DATA",
        )
        self.assertTrue(self.signal_evidence_storage.record_signal(owner_a, expected))
        self.assertFalse(self.signal_evidence_storage.record_signal(owner_a, expected))
        self.assertTrue(self.signal_evidence_storage.record_signal(
            owner_b, ("connection-1", "signal-0001", *expected[2:])
        ))
        self.assertEqual(
            self.signal_evidence_storage.list_signals(owner_a)[0]["signal_id"],
            "signal-0001",
        )
        self.assertEqual(self.signal_evidence_storage.list_signals(
            TenantContext("tenant-signal-a", "different-subject")
        ), [])
        candle = {
            "symbol": "EURUSD", "timeframe": "1m",
            "open_time": "2026-11-27T10:01:00+00:00",
            "open": 1.1500, "high": 1.1510, "low": 1.1490, "close": 1.1508,
        }
        outcomes = self.signal_evidence_storage.resolve_pending_for_candle(
            owner_a, source_id="connection-1", candle=candle,
            provenance="REAL_MARKET_DATA",
        )
        self.assertEqual(outcomes[0]["outcome_status"], "DIRECTIONAL_HIT")
        self.assertIsNone(outcomes[0]["probability_of_profit"])
        self.assertEqual(
            self.signal_evidence_storage.list_outcomes(owner_a)[0]["outcome_status"],
            "DIRECTIONAL_HIT",
        )
        self.assertEqual(self.signal_evidence_storage.list_outcomes(owner_b), [])
        with self.factory() as connection:
            with self.assertRaises(Exception):
                with connection.cursor() as cursor:
                    cursor.execute(
                        "UPDATE controlador_tenant_signal_evidence SET direction='VENDA' "
                        "WHERE tenant_id=%s AND subject_id=%s AND signal_id=%s",
                        ("tenant-signal-a", "subject-a", "signal-0001"),
                    )
                connection.commit()


    def test_postgres_timeframe_monitor_persists_scoped_watches_and_fenced_leases(self):
        class Session:
            provider_id = "test-provider"
            adapter = object()

        class SessionRegistry:
            def get(self, owner, *, connection_id):
                return Session()

        monitor = TenantConnectionTimeframeMonitor(
            None, SessionRegistry(), lambda session, owner: None,
            storage=self.timeframe_storage,
        )
        owner = TenantContext("tenant-timeframe", "subject-a")
        connection_id = "a" * 32
        subscribed = monitor.subscribe(owner, connection_id, "EURUSD", "M1")
        self.assertTrue(subscribed["enabled"])
        watches = monitor.subscriptions(owner, connection_id=connection_id)
        self.assertEqual(len(watches), 1)
        self.assertEqual(watches[0]["symbol"], "EURUSD")
        self.assertEqual(watches[0]["timeframe"], "1m")

        lease_row = {
            "tenant_id": owner.tenant_id,
            "subject_id": owner.subject_id,
            "connection_id": connection_id,
            "symbol": "EURUSD",
            "timeframe": "1m",
        }
        lease = monitor._acquire_processing_lease(lease_row, lease_seconds=30)
        self.assertIsNotNone(lease)
        self.assertIsNone(monitor._acquire_processing_lease(lease_row, lease_seconds=30))
        self.assertTrue(monitor._renew_processing_lease(lease, lease_seconds=30))
        monitor._release_processing_lease(lease)
        self.assertIsNotNone(monitor._acquire_processing_lease(lease_row, lease_seconds=30))

        other_owner = TenantContext("tenant-timeframe-other", "subject-a")
        self.assertEqual(monitor.subscriptions(other_owner), [])


    def test_generic_market_timeframe_processing_lease_is_atomic_across_workers(self):
        owner = TenantContext("tenant-lease", "subject-a")
        first = MarketTimeframeMonitor(
            None, type("Analyzer", (), {"analyze": lambda self, **kwargs: {}})(),
            default_context=owner, storage=self.timeframe_storage,
        )
        second = MarketTimeframeMonitor(
            None, type("Analyzer", (), {"analyze": lambda self, **kwargs: {}})(),
            default_context=owner, storage=self.timeframe_storage,
        )

        def claim(monitor):
            return monitor._acquire_processing_lease(owner, "EURUSD", "5m")

        with ThreadPoolExecutor(max_workers=2) as pool:
            leases = list(pool.map(claim, (first, second)))
        claimed = [lease for lease in leases if lease is not None]
        self.assertEqual(len(claimed), 1)
        first._release_processing_lease(claimed[0])
        self.assertIsNotNone(second._acquire_processing_lease(owner, "EURUSD", "5m"))

    def test_generic_market_timeframe_monitor_uses_shared_postgres_and_tenant_scope(self):
        class Analyzer:
            def __init__(self):
                self.calls = []

            def analyze(self, **kwargs):
                self.calls.append(kwargs)
                return {
                    "signal": "COMPRA",
                    "status": "ANALYZED",
                    "market_data": {
                        "last_candle_at": "2026-09-07T10:00:00+00:00"
                    },
                    "execution_authorized": False,
                    "order_submitted": False,
                }

        analyzer = Analyzer()
        monitor = MarketTimeframeMonitor(
            None, analyzer, default_context=TenantContext("tenant-local", "owner"),
            storage=self.timeframe_storage,
        )
        owner = TenantContext("tenant-local", "owner")
        other = TenantContext("tenant-local", "other")
        monitor.subscribe("EURUSD", "M5", context=owner)
        monitor.subscribe("GBPUSD", "M5", context=other)
        self.assertEqual([x["symbol"] for x in monitor.subscriptions(owner)], ["EURUSD"])
        self.assertEqual([x["symbol"] for x in monitor.subscriptions(other)], ["GBPUSD"])

        first = monitor.run_once(
            now=datetime(2026, 9, 7, 10, 5, 5, tzinfo=timezone.utc)
        )
        second = monitor.run_once(
            now=datetime(2026, 9, 7, 10, 5, 5, tzinfo=timezone.utc)
        )
        self.assertEqual(len(first), 2)
        self.assertEqual(second, [])
        self.assertEqual(len(analyzer.calls), 2)
        self.assertEqual(len(monitor.latest_results(context=owner)), 1)
        self.assertEqual(len(monitor.latest_results(context=other)), 1)

        restored = MarketTimeframeMonitor(
            None, analyzer, default_context=owner, storage=self.timeframe_storage
        )
        self.assertEqual(restored.subscriptions(owner)[0]["last_signal"], "COMPRA")
        self.assertFalse(restored.status(owner)["execution_authorized"])


    def test_worker_process_crash_recovers_expired_postgres_lease(self):
        publisher = PostgresTenantNotificationOutbox(self.factory)
        recovery_worker = PostgresTenantNotificationOutbox(self.factory)
        context = TenantContext("tenant-process-crash", "subject")
        self.assertTrue(publisher.publish(
            context,
            {"notification_id": "crash-recovery-event", "kind": "test"},
            now=100.0,
        ))

        process_context = multiprocessing.get_context("spawn")
        ready = process_context.Queue()
        hold = process_context.Event()
        process = process_context.Process(
            target=_claim_notification_and_hold_after_commit,
            args=(_POSTGRES_DSN, self.schema, 100.0, 5.0, ready, hold),
        )
        process.start()
        try:
            stale_item = ready.get(timeout=30)
            self.assertIsNotNone(stale_item, "child worker did not claim the pending row")
        finally:
            if process.is_alive():
                process.terminate()
            process.join(timeout=15)
            ready.close()
            ready.join_thread()

        self.assertFalse(process.is_alive(), "crashed worker process did not terminate")
        self.assertIsNotNone(process.exitcode)

        # The child committed its lease and then died. A separate connection
        # can reclaim it only after the lease deadline.
        reclaimed = recovery_worker.claim_due(limit=1, now=106.0, lease_seconds=30.0)
        self.assertEqual(len(reclaimed), 1)
        self.assertEqual(reclaimed[0].notification_id, "crash-recovery-event")
        self.assertNotEqual(reclaimed[0].lease_token, stale_item.lease_token)
        self.assertFalse(recovery_worker.mark_provider_accepted(stale_item, now=107.0))
        self.assertTrue(recovery_worker.mark_provider_accepted(reclaimed[0], now=107.0))
        self.assertEqual(recovery_worker.status_counts(context)["PROVIDER_ACCEPTED"], 1)


if __name__ == "__main__":
    unittest.main()
