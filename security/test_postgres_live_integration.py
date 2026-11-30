from __future__ import annotations

"""Opt-in integration tests against a real PostgreSQL server.

Set CONTROLADOR_TEST_POSTGRES_DSN and install psycopg (v3) to run these.
Every test creates an isolated schema and drops it afterward; it never uses
or modifies the application's default schema.
"""

import os
import unittest
from concurrent.futures import ThreadPoolExecutor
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
from integration.postgres_tenant_oauth_state import PostgresTenantOAuthStateStorage
from integration.postgres_tenant_oauth_token_storage import PostgresTenantOAuthTokenStorage
from integration.postgres_tenant_mt5_relay_token_storage import PostgresTenantMT5RelayTokenStorage
from integration.postgres_tenant_tradingview_webhook_storage import PostgresTenantTradingViewWebhookStorage
from integration.postgres_tenant_tradingview_alert_storage import PostgresTenantTradingViewAlertStorage
from integration.postgres_tenant_signal_evidence_storage import PostgresTenantSignalEvidenceStorage
from integration.postgres_tenant_connection_timeframe_storage import PostgresTenantConnectionTimeframeStorage
from integration.postgres_tenant_evidence_storage import PostgresTenantMarketSnapshotStorage, PostgresTenantOperationLearningStorage
from integration.tenant_connection_timeframe_monitor import TenantConnectionTimeframeMonitor
from security.tenant_context import TenantContext
from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox
from core.ecosystem_notifications import EcosystemNotification, NotificationKind, NotificationSeverity
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState
from integration.tenant_notification_dispatcher import TenantNotificationDispatcher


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
        self.market_snapshot_storage = PostgresTenantMarketSnapshotStorage(self.factory)
        self.market_snapshot_storage.initialize_schema()
        self.operation_learning_storage = PostgresTenantOperationLearningStorage(self.factory)
        self.operation_learning_storage.initialize_schema()

    def _drop_test_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                sql.Identifier(self.schema)
            ))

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
        outbox = PostgresTenantNotificationOutbox(self.factory)
        context = TenantContext("tenant-claims", "subject")
        for index in range(4):
            self.assertTrue(outbox.publish(
                context,
                {"notification_id": f"event-{index}", "kind": "test"},
                now=100.0,
            ))

        def claim(_):
            return outbox.claim_due(limit=2, now=100.0, lease_seconds=30.0)

        with ThreadPoolExecutor(max_workers=2) as pool:
            batches = list(pool.map(claim, range(2)))
        claimed_ids = [
            item.notification_id for batch in batches for item in batch
        ]
        self.assertEqual(len(claimed_ids), 4)
        self.assertEqual(len(set(claimed_ids)), 4)

    def test_expired_lease_reclaim_fences_stale_worker_acknowledgement(self):
        outbox = PostgresTenantNotificationOutbox(self.factory)
        context = TenantContext("tenant-fence", "subject")
        outbox.publish(
            context, {"notification_id": "fenced-event", "kind": "test"}, now=100.0
        )
        first = outbox.claim_due(limit=1, now=100.0, lease_seconds=5.0)[0]
        second = outbox.claim_due(limit=1, now=106.0, lease_seconds=5.0)[0]
        self.assertNotEqual(first.lease_token, second.lease_token)
        self.assertFalse(outbox.mark_delivered(first, now=107.0))
        self.assertTrue(outbox.mark_delivered(second, now=107.0))
        self.assertEqual(outbox.status_counts(context)["DELIVERED"], 1)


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


    def test_shared_postgres_notification_outbox_is_adopted_by_dispatcher_and_inbox(self):
        outbox = PostgresTenantNotificationOutbox(self.factory)
        state = TenantScopedEcosystemState(self.storage)
        dispatcher = TenantNotificationDispatcher(state, outbox=outbox)
        owner = TenantContext("tenant-dispatcher", "subject-a")
        event = EcosystemNotification(
            notification_id="postgres-notification-1",
            kind=NotificationKind.MARKET,
            severity=NotificationSeverity.IMPORTANT,
            title="EURUSD M1 atualizado",
            message="Revisão manual necessária.",
        )
        self.assertTrue(dispatcher.publish(owner, event))
        self.assertFalse(dispatcher.publish(owner, event))
        self.assertEqual(outbox.status_counts(owner)["PENDING"], 1)
        self.assertEqual(
            state.load_notifications(owner)[0]["notification_id"],
            "postgres-notification-1",
        )


    def test_postgres_market_snapshots_are_immutable_tenant_scoped_and_checksum_verified(self):
        import hashlib
        owner_a = TenantContext("tenant-snapshot-a", "subject-a")
        owner_b = TenantContext("tenant-snapshot-b", "subject-a")
        payload = {
            "symbol": "EURUSD", "timeframe": "1m", "source": "provider",
            "received_at": "2026-11-30T10:02:00+00:00",
            "candles": [{
                "timestamp": "2026-11-30T10:01:00+00:00",
                "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.15, "volume": 10.0,
            }],
        }
        encoded = __import__("json").dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        digest = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
        identity = (
            owner_a.tenant_id, owner_a.subject_id, "snapshot-1", "connection-1",
            "EURUSD", "1m", payload["received_at"],
            payload["candles"][0]["timestamp"], payload["candles"][0]["timestamp"],
            1, encoded, digest, "2026-11-30T10:02:01+00:00",
        )
        self.assertEqual(
            self.market_snapshot_storage.record(owner_a, identity)["status"], "RECORDED"
        )
        self.assertEqual(
            self.market_snapshot_storage.record(owner_a, identity)["status"], "ALREADY_RECORDED"
        )
        self.assertEqual(
            self.market_snapshot_storage.record(
                owner_b, (owner_b.tenant_id, owner_b.subject_id, *identity[2:])
            )["status"],
            "RECORDED",
        )
        self.assertEqual(
            self.market_snapshot_storage.get(owner_a, "snapshot-1")["payload_sha256"],
            digest,
        )
        self.assertIsNone(
            self.market_snapshot_storage.get(
                TenantContext("tenant-snapshot-a", "different-subject"), "snapshot-1"
            )
        )
        with self.factory() as connection:
            with self.assertRaises(Exception):
                with connection.cursor() as cursor:
                    cursor.execute(
                        "DELETE FROM controlador_tenant_market_snapshots "
                        "WHERE tenant_id=%s AND subject_id=%s AND snapshot_id=%s",
                        (owner_a.tenant_id, owner_a.subject_id, "snapshot-1"),
                    )
                connection.commit()

    def test_postgres_operation_learning_hash_chain_is_serialized_and_tenant_scoped(self):
        import json
        owner = TenantContext("tenant-learning", "subject-a")
        other = TenantContext("tenant-learning-other", "subject-a")

        def append(context, cycle_id, note_id):
            payload = {
                "cycle_id": cycle_id,
                "note": {"note_id": note_id},
                "outcome": {"state": "OBSERVED"},
                "reconciliation": {"state": "UNVERIFIED"},
                "learning_eligible": False,
                "record_class": "INVESTIGATION_ONLY_UNVERIFIED",
                "execution_authorized": False,
            }
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                 separators=(",", ":"), allow_nan=False)
            return self.operation_learning_storage.record_post_demo_result(
                context, cycle_id=cycle_id, note_id=note_id,
                reconciliation_state="UNVERIFIED", eligible=False,
                payload=payload, encoded=encoded,
                recorded_at="2026-11-30T10:00:00+00:00",
            )

        first = append(owner, "cycle-1", "note-1")
        replay = append(owner, "cycle-1", "note-1")
        second = append(owner, "cycle-2", "note-2")
        isolated = append(other, "cycle-1", "note-1")
        self.assertEqual(first["status"], "RECORDED")
        self.assertEqual(replay["status"], "IDEMPOTENT_REPLAY")
        self.assertEqual(second["status"], "RECORDED")
        self.assertEqual(isolated["status"], "RECORDED")
        rows = self.operation_learning_storage.list_for_owner(owner)
        self.assertEqual([row["cycle_id"] for row in rows], ["cycle-1", "cycle-2"])
        self.assertIsNone(rows[0]["previous_hash"])
        self.assertEqual(rows[1]["previous_hash"], rows[0]["record_hash"])
        self.assertFalse(rows[0]["learning_eligible"])
        self.assertEqual(self.operation_learning_storage.list_for_owner(other)[0]["cycle_id"], "cycle-1")


if __name__ == "__main__":
    unittest.main()
