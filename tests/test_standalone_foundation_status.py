from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from integration.standalone_foundation_status import _DATABASES, _REQUIRED_TRIGGERS, _integrity, standalone_storage_status


class StandaloneFoundationStatusTests(unittest.TestCase):
    def test_reports_required_sqlite_stores_as_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for _store_id, filename, required, expected_schema in _DATABASES:
                if not required:
                    continue
                with sqlite3.connect(root / filename) as connection:
                    for table, columns in expected_schema.items():
                        definitions = ", ".join(f'"{column}" TEXT' for column in sorted(columns))
                        connection.execute(f'CREATE TABLE "{table}" ({definitions})')
                        for trigger in _REQUIRED_TRIGGERS.get(table, set()):
                            operation = "UPDATE" if "update" in trigger else "DELETE"
                            connection.execute(
                                f"CREATE TRIGGER \"{trigger}\" BEFORE {operation} "
                                f"ON \"{table}\" BEGIN SELECT RAISE(ABORT, 'immutable'); END"
                            )
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        self.assertEqual(result["required_stores"], "HEALTHY")
        self.assertEqual(result["multi_tenant_isolation"], "NOT_IMPLEMENTED")
        self.assertEqual(result["backup_restore"], "ON_DEMAND_LOCAL_ONLY")
        self.assertFalse(result["execution_authorized"])

    def test_missing_fiscal_pending_queue_degrades_fiscal_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root / "fiscal-reserve.sqlite3") as connection:
                connection.execute("""
                    CREATE TABLE fiscal_reserve_entries (
                        entry_id TEXT, owner_id TEXT, category TEXT, entry_type TEXT,
                        realized_result_brl REAL, reserve_rate REAL, reserve_amount_brl REAL,
                        reference TEXT, occurred_on TEXT, created_at TEXT, notes TEXT
                    )
                """)
                connection.execute("""
                    CREATE TABLE fiscal_reserve_settings (
                        owner_id TEXT, category TEXT, rate REAL, rate_source TEXT
                    )
                """)
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        fiscal = next(item for item in result["stores"] if item["id"] == "fiscal")
        self.assertEqual(fiscal["state"], "SCHEMA_INCOMPLETE")
        self.assertEqual(fiscal["missing_schema"]["fiscal_reserve_pending_foreign"], ["<table>"])
        self.assertEqual(result["required_stores"], "DEGRADED")

    def test_tenant_scoped_market_monitor_schema_is_recognized(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root / "market-timeframe-monitor.sqlite3") as connection:
                connection.execute("""
                    CREATE TABLE market_timeframe_watch_v2 (
                        tenant_id TEXT, subject_id TEXT, symbol TEXT, timeframe TEXT,
                        enabled INTEGER, created_at REAL, last_processed_candle TEXT,
                        last_signal TEXT, last_status TEXT, last_error TEXT
                    )
                """)
                connection.execute("""
                    CREATE TABLE market_timeframe_results_v2 (
                        tenant_id TEXT, subject_id TEXT, symbol TEXT, timeframe TEXT,
                        candle_at TEXT, result_json TEXT, recorded_at REAL
                    )
                """)
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        monitor = next(item for item in result["stores"] if item["id"] == "market_timeframe_monitor")
        self.assertEqual(monitor["state"], "HEALTHY")
        self.assertFalse(monitor["required"])

    def test_missing_required_store_degrades_foundation_status(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for filename in (
                "fiscal-reserve.sqlite3",
                "ecosystem-state.sqlite3",
                "tenant-state.sqlite3",
                "notification-outbox.sqlite3",
                "decision-memory.sqlite3",
            ):
                with sqlite3.connect(root / filename) as connection:
                    connection.execute("CREATE TABLE foundation_probe (id INTEGER)")
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        self.assertEqual(result["required_stores"], "DEGRADED")
        assistant = next(item for item in result["stores"] if item["id"] == "assistant_conversations")
        self.assertEqual(assistant["state"], "MISSING")
        self.assertTrue(assistant["required"])

    def test_empty_but_valid_sqlite_is_schema_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for filename in (
                "fiscal-reserve.sqlite3",
                "ecosystem-state.sqlite3",
                "tenant-state.sqlite3",
                "notification-outbox.sqlite3",
                "decision-memory.sqlite3",
                "assistant-conversations.sqlite3",
            ):
                sqlite3.connect(root / filename).close()
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        self.assertEqual(result["required_stores"], "DEGRADED")
        decision = next(item for item in result["stores"] if item["id"] == "decision_memory")
        self.assertEqual(decision["state"], "SCHEMA_INCOMPLETE")
        self.assertEqual(decision["missing_schema"], {"decisions": ["<table>"]})

    def test_missing_required_column_degrades_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schemas = {
                "fiscal-reserve.sqlite3": {
                    "fiscal_reserve_entries": "entry_id TEXT, owner_id TEXT, category TEXT, entry_type TEXT, realized_result_brl REAL, reserve_rate REAL, reserve_amount_brl REAL, reference TEXT, occurred_on TEXT, created_at TEXT, notes TEXT",
                    "fiscal_reserve_settings": "owner_id TEXT, category TEXT, rate REAL, rate_source TEXT",
                    "fiscal_reserve_pending_foreign": "pending_id TEXT, owner_id TEXT, reference TEXT, original_amount REAL, original_currency TEXT, instrument TEXT, jurisdiction TEXT, occurred_on TEXT, status TEXT, created_at TEXT",
                    "fiscal_pending_reviews": "review_id TEXT, owner_id TEXT, pending_id TEXT, candidate_classification TEXT, confirmed_jurisdiction TEXT, reviewer_name TEXT, reviewer_role TEXT, professional_registration TEXT, evidence_reference TEXT, reviewed_on TEXT, created_at TEXT",
                    "fiscal_reserve_pending_domestic": "pending_id TEXT, owner_id TEXT, reference TEXT, instrument TEXT, occurred_on TEXT, status TEXT, created_at TEXT",
                    "fiscal_domestic_pending_reviews": "review_id TEXT, owner_id TEXT, pending_id TEXT, candidate_classification TEXT, confirmed_jurisdiction TEXT, reviewer_name TEXT, reviewer_role TEXT, professional_registration TEXT, evidence_reference TEXT, reviewed_on TEXT, created_at TEXT",
                },
                "ecosystem-state.sqlite3": {"ecosystem_state": "key TEXT, value_json TEXT"},
                "tenant-state.sqlite3": {"tenant_state": "tenant_id TEXT, subject_id TEXT, key TEXT, value_json TEXT, updated_at TEXT"},
                "notification-outbox.sqlite3": {"notification_outbox": "idempotency_key TEXT, payload_json TEXT, status TEXT, attempts INTEGER, available_at REAL, lease_until REAL, created_at REAL, delivered_at REAL, last_error TEXT"},
                "decision-memory.sqlite3": {"decisions": "decision_id TEXT, created_at TEXT, symbol TEXT, timeframe TEXT, signal TEXT, score REAL, confirmed INTEGER, reason TEXT, execution_allowed INTEGER, outcome TEXT"},
                "assistant-conversations.sqlite3": {
                    "conversations": "id TEXT, owner TEXT, title TEXT, updated_at TEXT",
                    "messages": "id INTEGER, conversation_id TEXT, role TEXT, content TEXT, created_at TEXT",
                },
            }
            for filename, tables in schemas.items():
                with sqlite3.connect(root / filename) as connection:
                    for table, columns in tables.items():
                        connection.execute(f"CREATE TABLE {table} ({columns})")
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        self.assertEqual(result["required_stores"], "DEGRADED")
        decision = next(item for item in result["stores"] if item["id"] == "decision_memory")
        self.assertEqual(decision["state"], "SCHEMA_INCOMPLETE")
        self.assertEqual(decision["missing_schema"], {"decisions": ["outcome_source"]})

    def test_corrupt_required_store_is_not_reported_healthy(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            schemas = {
                "fiscal-reserve.sqlite3": {
                    "fiscal_reserve_entries": "entry_id TEXT, owner_id TEXT, category TEXT, realized_result_brl REAL, reserve_amount_brl REAL, reference TEXT, occurred_on TEXT",
                    "fiscal_reserve_settings": "owner_id TEXT, category TEXT, rate REAL, rate_source TEXT",
                    "fiscal_reserve_pending_foreign": "pending_id TEXT, owner_id TEXT, reference TEXT, original_amount REAL, original_currency TEXT, instrument TEXT, jurisdiction TEXT, occurred_on TEXT, status TEXT, created_at TEXT",
                    "fiscal_pending_reviews": "review_id TEXT, owner_id TEXT, pending_id TEXT, candidate_classification TEXT, confirmed_jurisdiction TEXT, reviewer_name TEXT, reviewer_role TEXT, professional_registration TEXT, evidence_reference TEXT, reviewed_on TEXT, created_at TEXT",
                    "fiscal_reserve_pending_domestic": "pending_id TEXT, owner_id TEXT, reference TEXT, instrument TEXT, occurred_on TEXT, status TEXT, created_at TEXT",
                    "fiscal_domestic_pending_reviews": "review_id TEXT, owner_id TEXT, pending_id TEXT, candidate_classification TEXT, confirmed_jurisdiction TEXT, reviewer_name TEXT, reviewer_role TEXT, professional_registration TEXT, evidence_reference TEXT, reviewed_on TEXT, created_at TEXT",
                },
                "ecosystem-state.sqlite3": {"ecosystem_state": "key TEXT, value_json TEXT"},
                "tenant-state.sqlite3": {"tenant_state": "tenant_id TEXT, subject_id TEXT, key TEXT, value_json TEXT, updated_at TEXT"},
                "notification-outbox.sqlite3": {"notification_outbox": "idempotency_key TEXT, payload_json TEXT, status TEXT, attempts INTEGER, available_at REAL, created_at REAL"},
                "assistant-conversations.sqlite3": {
                    "conversations": "id TEXT, owner TEXT, title TEXT, updated_at TEXT",
                    "messages": "id INTEGER, conversation_id TEXT, role TEXT, content TEXT, created_at TEXT",
                },
            }
            for filename, tables in schemas.items():
                with sqlite3.connect(root / filename) as connection:
                    for table, columns in tables.items():
                        connection.execute(f"CREATE TABLE {table} ({columns})")
            (root / "decision-memory.sqlite3").write_bytes(b"not a sqlite database")
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        self.assertEqual(result["required_stores"], "DEGRADED")
        decision = next(item for item in result["stores"] if item["id"] == "decision_memory")
        self.assertEqual(decision["state"], "UNREADABLE")

    def test_missing_market_snapshot_table_is_reported_by_readiness(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "evidence.sqlite3"
            with sqlite3.connect(path):
                pass
            integrity, missing = _integrity(
                path, {"tenant_market_snapshots": {"snapshot_id"}}
            )
        self.assertEqual(integrity, "ok")
        self.assertEqual(missing, {"tenant_market_snapshots": ["<table>"]})

    def test_missing_market_snapshot_immutability_triggers_degrades_integrity(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "snapshots.sqlite3"
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "CREATE TABLE tenant_market_snapshots (snapshot_id TEXT PRIMARY KEY)"
                )
                connection.execute("""
                    CREATE TRIGGER trg_market_snapshots_no_update
                    BEFORE UPDATE ON tenant_market_snapshots
                    BEGIN SELECT RAISE(ABORT, 'market snapshots are immutable'); END
                """)
            integrity, missing = _integrity(
                path, {"tenant_market_snapshots": {"snapshot_id"}}
            )
        self.assertEqual(integrity, "ok")
        self.assertEqual(
            missing,
            {"tenant_market_snapshots::<triggers>": ["trg_market_snapshots_no_delete"]},
        )

    def test_foreign_key_violation_is_reported_as_integrity_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "broken.sqlite3"
            with sqlite3.connect(path) as connection:
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute("CREATE TABLE parent (id INTEGER PRIMARY KEY)")
                connection.execute(
                    "CREATE TABLE child (parent_id INTEGER REFERENCES parent(id))"
                )
                connection.execute("INSERT INTO child (parent_id) VALUES (404)")
            integrity, missing = _integrity(path, {"child": {"parent_id"}})
        self.assertEqual(integrity, "FOREIGN_KEY_VIOLATIONS:1")
        self.assertEqual(missing, {})


    def test_backup_scheduler_is_not_reported_scheduled_when_worker_is_stopped(self):
        scheduler = SimpleNamespace(status=lambda: {
            "enabled": True, "worker_running": False,
            "last_status": "SUCCESS", "last_run_at": "2026-11-28T10:00:00+00:00",
        })
        result = standalone_storage_status(SimpleNamespace(
            runtime_dir=Path("runtime-test"), backup_scheduler=scheduler
        ))
        self.assertEqual(result["backup_restore"], "SCHEDULER_STOPPED")
        self.assertFalse(result["backup_scheduler"]["worker_running"])

    def test_running_backup_scheduler_without_completed_backup_is_not_claimed_successful(self):
        scheduler = SimpleNamespace(status=lambda: {
            "enabled": True, "worker_running": True,
            "last_status": "WAITING_FOR_FIRST_SCHEDULE", "last_run_at": None,
        })
        result = standalone_storage_status(SimpleNamespace(
            runtime_dir=Path("runtime-test"), backup_scheduler=scheduler
        ))
        self.assertEqual(
            result["backup_restore"], "SCHEDULER_RUNNING_NO_CONFIRMED_BACKUP"
        )
        self.assertIsNone(result["backup_scheduler"]["last_backup_at"])

    def test_failed_last_backup_marks_scheduler_degraded(self):
        scheduler = SimpleNamespace(status=lambda: {
            "enabled": True, "worker_running": True,
            "last_status": "PARTIAL_OR_FAILED",
            "last_run_at": "2026-11-28T10:00:00+00:00",
        })
        result = standalone_storage_status(SimpleNamespace(
            runtime_dir=Path("runtime-test"), backup_scheduler=scheduler
        ))
        self.assertEqual(result["backup_restore"], "SCHEDULED_LOCAL_ONLY_DEGRADED")
        self.assertEqual(result["backup_scheduler"]["last_backup_status"], "PARTIAL_OR_FAILED")


    def test_injected_adapter_without_readiness_evidence_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = SimpleNamespace(
                runtime_dir=Path(directory),
                injected_storage_adapters={
                    "oauth_tokens": SimpleNamespace(production_durable=True)
                },
            )
            result = standalone_storage_status(runtime)
        adapter = result["injected_storage_adapters"][0]
        self.assertEqual(adapter["state"], "INJECTED_UNVERIFIED")
        self.assertFalse(adapter["production_durable_claim_trusted"])
        self.assertEqual(result["external_storage_readiness"], "DEGRADED_UNVERIFIED")
        self.assertEqual(result["required_stores"], "DEGRADED")
        token_store = next(item for item in result["stores"] if item["id"] == "ctrader_oauth_tokens")
        self.assertEqual(token_store["state"], "INJECTED_UNVERIFIED")

    def test_injected_adapter_attestation_is_never_called_independent_proof(self):
        class Adapter:
            def readiness_report(self):
                return {
                    "provider": "postgresql-test",
                    "checked_at": "2026-11-29T12:00:00Z",
                    "evidence_ref": "test-run:storage-health-1",
                    "health_check_passed": True,
                    "tenant_isolation_verified": True,
                    "atomicity_verified": True,
                    "backup_restore_verified": True,
                }

        with tempfile.TemporaryDirectory() as directory:
            runtime = SimpleNamespace(
                runtime_dir=Path(directory),
                injected_storage_adapters={"oauth_tokens": Adapter()},
            )
            result = standalone_storage_status(runtime)
        adapter = result["injected_storage_adapters"][0]
        self.assertEqual(adapter["state"], "ATTESTED_HEALTHY_NOT_INDEPENDENTLY_PROVEN")
        self.assertFalse(adapter["production_durable_claim_trusted"])
        self.assertEqual(
            result["external_storage_readiness"], "ATTESTED_WITHOUT_INDEPENDENT_PROOF"
        )
        self.assertEqual(result["required_stores"], "DEGRADED")


    def test_injected_tradingview_alert_storage_overrides_unused_local_sqlite_health(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = next(
                schema for store_id, _filename, _required, schema in _DATABASES
                if store_id == "tenant_tradingview_alerts"
            )
            with sqlite3.connect(root / "tenant-tradingview-alerts.sqlite3") as connection:
                for table, columns in expected.items():
                    definitions = ", ".join(f'"{column}" TEXT' for column in sorted(columns))
                    connection.execute(f'CREATE TABLE "{table}" ({definitions})')

            class InjectedAdapter:
                def record_event(self, *args, **kwargs):
                    return True

                def list_events(self, *args, **kwargs):
                    return []

            runtime = SimpleNamespace(
                runtime_dir=root,
                injected_storage_adapters={"tradingview_alerts": InjectedAdapter()},
            )
            result = standalone_storage_status(runtime)

        alert_store = next(
            item for item in result["stores"] if item["id"] == "tenant_tradingview_alerts"
        )
        self.assertEqual(alert_store["state"], "INJECTED_UNVERIFIED")
        self.assertEqual(
            alert_store["integrity"], "READINESS_REPORT_NOT_IMPLEMENTED"
        )
        self.assertEqual(result["required_stores"], "DEGRADED")


    def test_injected_tenant_notification_outbox_overrides_local_sqlite_health(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = next(
                schema for store_id, _filename, _required, schema in _DATABASES
                if store_id == "tenant_notification_outbox"
            )
            with sqlite3.connect(root / "tenant-state.sqlite3") as connection:
                for table, columns in expected.items():
                    definitions = ", ".join(f'"{column}" TEXT' for column in sorted(columns))
                    connection.execute(f'CREATE TABLE "{table}" ({definitions})')

            class InjectedAdapter:
                def publish(self, *args, **kwargs):
                    return True

                def dispatch_due(self, *args, **kwargs):
                    return None

                def status_counts(self, *args, **kwargs):
                    return {}

            runtime = SimpleNamespace(
                runtime_dir=root,
                injected_storage_adapters={"tenant_notification_outbox": InjectedAdapter()},
            )
            result = standalone_storage_status(runtime)

        store = next(
            item for item in result["stores"] if item["id"] == "tenant_notification_outbox"
        )
        self.assertEqual(store["state"], "INJECTED_UNVERIFIED")
        self.assertEqual(store["integrity"], "READINESS_REPORT_NOT_IMPLEMENTED")
        self.assertEqual(result["required_stores"], "DEGRADED")


    def test_signal_evidence_adapter_does_not_hide_sibling_sqlite_stores(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            sibling_stores = [
                (store_id, schema)
                for store_id, filename, _required, schema in _DATABASES
                if filename == "tenant-signal-evidence.sqlite3" and store_id != "tenant_signal_evidence"
            ]
            with sqlite3.connect(root / "tenant-signal-evidence.sqlite3") as connection:
                for _store_id, schema in sibling_stores:
                    for table, columns in schema.items():
                        definitions = ", ".join(f'"{column}" TEXT' for column in sorted(columns))
                        connection.execute(f'CREATE TABLE "{table}" ({definitions})')
                        for trigger in _REQUIRED_TRIGGERS.get(table, set()):
                            operation = "UPDATE" if "update" in trigger else "DELETE"
                            connection.execute(
                                f"CREATE TRIGGER \"{trigger}\" BEFORE {operation} "
                                f"ON \"{table}\" BEGIN SELECT RAISE(ABORT, 'immutable'); END"
                            )

            class InjectedAdapter:
                def record_signal(self, *args, **kwargs):
                    return True

                def list_signals(self, *args, **kwargs):
                    return []

                def resolve(self, *args, **kwargs):
                    return {}

                def resolve_pending_for_candle(self, *args, **kwargs):
                    return []

                def list_outcomes(self, *args, **kwargs):
                    return []

            runtime = SimpleNamespace(
                runtime_dir=root,
                injected_storage_adapters={"signal_evidence": InjectedAdapter()},
            )
            result = standalone_storage_status(runtime)

        states = {item["id"]: item["state"] for item in result["stores"]}
        self.assertEqual(states["tenant_signal_evidence"], "INJECTED_UNVERIFIED")
        self.assertEqual(states["tenant_operation_learning"], "HEALTHY")
        self.assertEqual(states["tenant_strategy_robustness"], "HEALTHY")
        self.assertEqual(states["tenant_market_snapshots"], "SCHEMA_INCOMPLETE")


if __name__ == "__main__":
    unittest.main()
