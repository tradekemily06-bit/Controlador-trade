from __future__ import annotations

import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
from pathlib import Path

from security.sqlite_tenant_storage import SQLiteTenantStorage
from security.tenant_storage import TenantAtomicListStorage, TenantStorageBoundary
from security.tenant_context import TenantContext
from security.tenant_scoped_ecosystem_state import TenantScopedEcosystemState


class InMemoryTenantStorage(TenantStorageBoundary, TenantAtomicListStorage):
    production_durable = False

    def __init__(self):
        from threading import RLock
        self.values = {}
        self._lock = RLock()

    def get(self, context, key):
        with self._lock:
            return self.values.get((context.tenant_id, context.subject_id, key))

    def put(self, context, key, value):
        with self._lock:
            self.values[(context.tenant_id, context.subject_id, key)] = value

    def delete(self, context, key):
        with self._lock:
            self.values.pop((context.tenant_id, context.subject_id, key), None)

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        with self._lock:
            current = list(self.get(context, key) or [])
            if any(entry.get(unique_field) == item.get(unique_field) for entry in current):
                return False
            current.append(dict(item))
            self.put(context, key, current[-limit:])
            return True

    def put_if_absent_with_index(
        self, context, record_key, record_value, index_key, index_item,
        *, unique_field, limit,
    ):
        with self._lock:
            record = (context.tenant_id, context.subject_id, record_key)
            if record in self.values:
                return False
            if not self.append_unique_list_item(
                context, index_key, index_item,
                unique_field=unique_field, limit=limit,
            ):
                return False
            self.values[record] = record_value
            return True

    def upsert_unique_list_item(
        self, context, key, item, *, unique_fields, limit,
    ):
        with self._lock:
            current = list(self.get(context, key) or [])
            match = next(
                (
                    index for index, existing in enumerate(current)
                    if all(existing.get(field) == item.get(field) for field in unique_fields)
                ),
                None,
            )
            if match is None:
                current.append(dict(item))
                result = dict(item)
            else:
                current[match] = {**current[match], **item}
                result = dict(current[match])
            self.put(context, key, current[-limit:])
            return result

    def update_list_item(self, context, key, *, match_field, match_value, updates):
        with self._lock:
            current = list(self.get(context, key) or [])
            for index, item in enumerate(current):
                if item.get(match_field) == match_value:
                    current[index] = {**item, **updates}
                    self.put(context, key, current)
                    return True
            return False

    def update_list_item_unique(
        self, context, key, *, match_field, match_value, updates, unique_fields,
    ):
        with self._lock:
            current = list(self.get(context, key) or [])
            for index, item in enumerate(current):
                if item.get(match_field) == match_value:
                    candidate = {**item, **updates}
                    if any(
                        other_index != index
                        and all(
                            other.get(field) == candidate.get(field)
                            for field in unique_fields
                        )
                        for other_index, other in enumerate(current)
                    ):
                        return False
                    current[index] = candidate
                    self.put(context, key, current)
                    return True
            return False


class NonAtomicTenantStorage(TenantStorageBoundary):
    production_durable = False

    def get(self, context, key):
        return None

    def put(self, context, key, value):
        return None

    def delete(self, context, key):
        return None

    def append_unique_list_item(self, context, key, item, *, unique_field, limit):
        return True

class TenantScopedEcosystemStateTests(unittest.TestCase):
    def test_preferences_and_notifications_are_isolated_and_persistent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tenant-state.sqlite3"
            first = TenantScopedEcosystemState(SQLiteTenantStorage(path))
            alice = TenantContext("tenant-a", "alice")
            bob = TenantContext("tenant-b", "bob")

            first.save_preferences(alice, {"language": "pt-BR"})
            first.save_preferences(bob, {"language": "en"})
            first.save_notifications(alice, [{"title": "Sinal mudou"}])
            first.save_notifications(bob, [{"title": "Other event"}])

            reopened = TenantScopedEcosystemState(SQLiteTenantStorage(path))
            self.assertEqual(reopened.load_preferences(alice), {"language": "pt-BR"})
            self.assertEqual(reopened.load_preferences(bob), {"language": "en"})
            self.assertEqual(reopened.load_notifications(alice), [{"title": "Sinal mudou"}])
            self.assertEqual(reopened.load_notifications(bob), [{"title": "Other event"}])

    def test_missing_or_untrusted_context_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            state = TenantScopedEcosystemState(
                SQLiteTenantStorage(Path(directory) / "tenant-state.sqlite3")
            )
            with self.assertRaises(PermissionError):
                state.load_preferences(None)  # type: ignore[arg-type]
            with self.assertRaises(PermissionError):
                state.load_notifications(None)  # type: ignore[arg-type]

    def test_invalid_shapes_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            state = TenantScopedEcosystemState(
                SQLiteTenantStorage(Path(directory) / "tenant-state.sqlite3")
            )
            tenant = TenantContext("tenant-a", "alice")
            with self.assertRaises(ValueError):
                state.save_preferences(tenant, [])  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                state.save_notifications(tenant, ["not-an-object"])  # type: ignore[list-item]

    def test_rejects_storage_without_full_atomic_list_contract(self):
        with self.assertRaisesRegex(TypeError, "TenantAtomicListStorage"):
            TenantScopedEcosystemState(NonAtomicTenantStorage())

    def test_accepts_provider_neutral_tenant_storage_contract(self):
        state = TenantScopedEcosystemState(InMemoryTenantStorage())
        tenant = TenantContext("tenant-a", "alice")
        self.assertTrue(state.append_notification(
            tenant, {"notification_id": "event-1", "title": "Test"}
        ))
        self.assertEqual(state.load_notifications(tenant), [
            {"notification_id": "event-1", "title": "Test"}
        ])
        self.assertFalse(state.readiness()["production_ready"])

    def test_readiness_does_not_claim_production(self):
        with tempfile.TemporaryDirectory() as directory:
            state = TenantScopedEcosystemState(
                SQLiteTenantStorage(Path(directory) / "tenant-state.sqlite3")
            )
            status = state.readiness()
            self.assertFalse(status["production_ready"])
            self.assertFalse(status["production_durable"])
            self.assertFalse(status["legacy_data_migrated"])

    def test_append_notification_is_idempotent_and_tenant_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            state = TenantScopedEcosystemState(
                SQLiteTenantStorage(Path(directory) / "tenant-state.sqlite3")
            )
            alice = TenantContext("tenant-a", "alice")
            bob = TenantContext("tenant-a", "bob")
            item = {"notification_id": "market-eurusd-m5-1", "title": "Sinal mudou"}
            self.assertTrue(state.append_notification(alice, item))
            self.assertFalse(state.append_notification(alice, item))
            self.assertEqual(state.load_notifications(alice), [item])
            self.assertEqual(state.load_notifications(bob), [])

    def test_append_notification_rejects_missing_id_and_invalid_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            state = TenantScopedEcosystemState(
                SQLiteTenantStorage(Path(directory) / "tenant-state.sqlite3")
            )
            tenant = TenantContext("tenant-a", "alice")
            with self.assertRaises(ValueError):
                state.append_notification(tenant, {"title": "missing id"})
            with self.assertRaises(ValueError):
                state.append_notification(
                    tenant, {"notification_id": "n1"}, limit=0
                )


    def test_concurrent_notification_appends_do_not_lose_events(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tenant-state.sqlite3"
            tenant = TenantContext("tenant-a", "alice")
            states = [
                TenantScopedEcosystemState(SQLiteTenantStorage(path))
                for _ in range(8)
            ]

            def append(index):
                state = states[index % len(states)]
                return state.append_notification(
                    tenant,
                    {"notification_id": f"event-{index}", "title": f"Event {index}"},
                )

            with ThreadPoolExecutor(max_workers=12) as pool:
                outcomes = list(pool.map(append, range(80)))

            self.assertEqual(sum(outcomes), 80)
            notifications = states[0].load_notifications(tenant)
            self.assertEqual(len(notifications), 80)
            self.assertEqual(
                {item["notification_id"] for item in notifications},
                {f"event-{index}" for index in range(80)},
            )

    def test_concurrent_duplicate_notification_is_stored_once(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tenant-state.sqlite3"
            tenant = TenantContext("tenant-a", "alice")
            states = [
                TenantScopedEcosystemState(SQLiteTenantStorage(path))
                for _ in range(8)
            ]
            item = {"notification_id": "same-event", "title": "One event"}

            with ThreadPoolExecutor(max_workers=12) as pool:
                outcomes = list(
                    pool.map(
                        lambda index: states[index % len(states)].append_notification(
                            tenant, item
                        ),
                        range(40),
                    )
                )

            self.assertEqual(sum(outcomes), 1)
            self.assertEqual(states[0].load_notifications(tenant), [item])



if __name__ == "__main__":
    unittest.main()
