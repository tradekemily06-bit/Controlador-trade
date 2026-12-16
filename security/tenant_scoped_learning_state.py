from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from typing import Any, Mapping

from core.learning_content import (
    ContentType, LearningActivity, LearningAttempt, LearningObservation,
    LearningResource, LearningStatus,
)
from core.p128_learning_source_gate import (
    LearningSource, LearningSourceStatus, LearningSourceType,
)
from security.tenant_context import TenantContext
from security.tenant_storage import TenantAtomicListStorage, require_tenant_context


class TenantScopedLearningStateStore:
    """Tenant/subject-scoped persistence for Study domain records.

    Records are stored by stable domain identity. Sources, resources and
    activities use atomic upsert; observations and attempts use deterministic
    append-only identities so concurrent snapshots cannot overwrite one
    another. This adapter does not migrate or assign ownership to legacy
    global learning_state data.
    """

    SCHEMA_VERSION = 1
    _KEYS = {
        "sources": "study:sources",
        "resources": "study:resources",
        "observations": "study:observations",
        "activities": "study:activities",
        "attempts": "study:attempts",
    }
    _INDEX_LIMIT = 200
    _EVENT_LIMIT = 2000

    def __init__(self, storage: TenantAtomicListStorage) -> None:
        if not isinstance(storage, TenantAtomicListStorage):
            raise TypeError("atomic tenant list storage implementation is required")
        self.storage = storage

    @staticmethod
    def _context(context: TenantContext) -> TenantContext:
        return require_tenant_context(context)

    @staticmethod
    def _mapping(value: Any) -> dict[str, Any]:
        if is_dataclass(value):
            return asdict(value)
        if isinstance(value, Mapping):
            return dict(value)
        raise ValueError("learning records must be dataclasses or mappings")

    def save(
        self, context: TenantContext, *, sources: Mapping[str, Any],
        resources: Mapping[str, Any], observations: list[Any],
        activities: Mapping[str, Any], attempts: list[Any],
    ) -> None:
        trusted = self._context(context)
        collections = {"sources": sources, "resources": resources, "observations": observations,
                       "activities": activities, "attempts": attempts}
        if any(not isinstance(value, (Mapping, list)) for value in collections.values()):
            raise ValueError("learning collections have an invalid shape")
        for name in ("sources", "resources", "activities"):
            if not isinstance(collections[name], Mapping):
                raise ValueError(f"{name} must be a mapping")
        for name in ("observations", "attempts"):
            if not isinstance(collections[name], list):
                raise ValueError(f"{name} must be a list")

        operations: list[dict[str, Any]] = []
        prepared = {"sources": {}, "resources": {}, "activities": {}}
        for name, identity_field in (("sources", "source_id"), ("resources", "resource_id"),
                                     ("activities", "activity_id")):
            for record_key, value in collections[name].items():
                item = self._mapping(value)
                identity = item.get(identity_field, record_key)
                if not isinstance(identity, str) or not identity.strip():
                    raise ValueError(f"{identity_field} is required")
                item[identity_field] = identity
                json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
                prepared[name][identity] = item
                operations.append({"key": self._KEYS[name], "mode": "upsert", "item": item,
                                   "unique_fields": (identity_field,), "limit": self._INDEX_LIMIT})

        for name in ("observations", "attempts"):
            seen: dict[str, str] = {}
            for value in collections[name]:
                item = self._mapping(value)
                event_id = item.get("event_id")
                if not isinstance(event_id, str) or not event_id.strip():
                    raise ValueError(f"{name} require a stable source event_id")
                normalized = json.dumps(item, ensure_ascii=False, sort_keys=True,
                                        separators=(",", ":"), allow_nan=False)
                if event_id in seen and seen[event_id] != normalized:
                    raise ValueError("event_id reused with different content in one batch")
                seen[event_id] = normalized
                operations.append({"key": self._KEYS[name], "mode": "append_idempotent",
                                   "item": item, "unique_field": "event_id", "limit": self._EVENT_LIMIT})

        # Validate references before any writes, including references to previously saved tenant records.
        current = self.load(trusted)
        resources_available = set(current["resources"]) | set(prepared["resources"])
        activities_available = set(current["activities"]) | set(prepared["activities"])
        for value in collections["observations"]:
            item = self._mapping(value)
            if item.get("resource_id") not in resources_available:
                raise ValueError("tenant learning observation references an unknown resource")
        for value in collections["attempts"]:
            item = self._mapping(value)
            if item.get("activity_id") not in activities_available:
                raise ValueError("tenant learning attempt references an unknown activity")

        if operations:
            apply_batch = getattr(self.storage, "apply_list_batch", None)
            if not callable(apply_batch):
                raise RuntimeError("tenant storage does not support atomic learning batches")
            apply_batch(trusted, operations)

    def load(self, context: TenantContext) -> dict[str, Any]:
        trusted = self._context(context)
        raw: dict[str, list[dict[str, Any]]] = {}
        for name, key in self._KEYS.items():
            value = self.storage.get(trusted, key)
            if value is None:
                value = []
            if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
                raise ValueError(f"stored tenant learning {name} have an invalid shape")
            raw[name] = value

        sources = {
            item["source_id"]: LearningSource(
                source_id=str(item["source_id"]),
                source_type=LearningSourceType(item["source_type"]),
                uri=str(item["uri"]),
                status=LearningSourceStatus(item["status"]),
                content_verified=bool(item.get("content_verified", False)),
                security_checked=bool(item.get("security_checked", False)),
                knowledge_validated=bool(item.get("knowledge_validated", False)),
                operation_eligible=False,
            )
            for item in raw["sources"]
        }
        resources = {
            item["resource_id"]: LearningResource(
                resource_id=str(item["resource_id"]),
                title=str(item["title"]),
                content_type=ContentType(item["content_type"]),
                source_url=item.get("source_url"),
                source_name=item.get("source_name"),
                status=LearningStatus(item.get("status", "RECEIVED")),
                tags=tuple(item.get("tags", ())),
            )
            for item in raw["resources"]
        }
        activities = {
            item["activity_id"]: LearningActivity(
                activity_id=str(item["activity_id"]),
                prompt=str(item["prompt"]),
                expected_concepts=tuple(item.get("expected_concepts", ())),
                difficulty=str(item.get("difficulty", "UNSPECIFIED")),
            )
            for item in raw["activities"]
        }
        observations = [
            LearningObservation(
                resource_id=str(item["resource_id"]),
                statement=str(item["statement"]),
                concepts=tuple(item.get("concepts", ())),
                evidence=item.get("evidence"),
                confidence=item.get("confidence"),
                validated=bool(item.get("validated", False)),
                event_id=item.get("event_id"),
            )
            for item in raw["observations"]
        ]
        attempts = [
            LearningAttempt(
                activity_id=str(item["activity_id"]),
                answer=str(item["answer"]),
                correct=item.get("correct"),
                feedback=str(item.get("feedback", "")),
                event_id=item.get("event_id"),
            )
            for item in raw["attempts"]
        ]
        if any(item.resource_id not in resources for item in observations):
            raise ValueError("tenant learning observation references an unknown resource")
        if any(item.activity_id not in activities for item in attempts):
            raise ValueError("tenant learning attempt references an unknown activity")
        return {
            "sources": sources,
            "resources": resources,
            "observations": observations,
            "activities": activities,
            "attempts": attempts,
        }

    def readiness(self) -> dict[str, object]:
        return {
            "status": "TENANT_SCOPED_ATOMIC_STORAGE",
            "tenant_context_required": True,
            "legacy_data_migrated": False,
            "production_durable": bool(getattr(self.storage, "ready_for_production", False)),
            "production_ready": False,
            "execution_authorized": False,
        }
