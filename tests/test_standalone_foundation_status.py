from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from integration.standalone_foundation_status import _DATABASES, _integrity, standalone_storage_status


class StandaloneFoundationStatusTests(unittest.TestCase):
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
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        self.assertEqual(result["required_stores"], "HEALTHY")
        self.assertEqual(result["multi_tenant_isolation"], "NOT_IMPLEMENTED")
        self.assertEqual(result["backup_restore"], "ON_DEMAND_LOCAL_ONLY")
        self.assertFalse(result["execution_authorized"])

    def test_missing_fiscal_pending_queue_degrades_fiscal_store(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with sqlite3.connect(root / "fiscal-reserve.sqlite3") as connection:
                connection.execute("CREATE TABLE fiscal_reserve_entries (entry_id TEXT)")
            result = standalone_storage_status(SimpleNamespace(runtime_dir=root))
        fiscal = next(item for item in result["stores"] if item["id"] == "fiscal")
        self.assertEqual(fiscal["state"], "SCHEMA_INCOMPLETE")


if __name__ == "__main__":
    unittest.main()
