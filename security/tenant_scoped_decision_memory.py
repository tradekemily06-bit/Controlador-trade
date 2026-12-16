from __future__ import annotations

from math import isfinite
from typing import Any

from analysis.decision_record import DecisionRecord
from security.tenant_storage import TenantStorageBoundary
from security.tenant_context import TenantContext


class TenantScopedDecisionMemory:
    """Decision history addressed to one verified tenant and subject.

    This is deliberately separate from the legacy global DecisionStore.
    It never imports or assigns historical global decisions to a user.
    """

    _INDEX_KEY = "analysis:decision-index"
    _RECORD_PREFIX = "analysis:decision:"
    _OUTCOMES_KEY = "analysis:decision-outcomes"

    def __init__(self, storage: TenantStorageBoundary) -> None:
        if not isinstance(storage, TenantStorageBoundary):
            raise TypeError("TenantStorageBoundary implementation is required")
        if not callable(getattr(storage, "put_if_absent_with_index", None)):
            raise TypeError("tenant decision storage must implement atomic indexed insert")
        if not callable(getattr(storage, "append_unique_list_item", None)):
            raise TypeError("tenant decision storage must implement atomic outcome append")
        self.storage = storage

    @staticmethod
    def _context(context: TenantContext | None) -> TenantContext:
        if not isinstance(context, TenantContext):
            raise PermissionError("trusted tenant context is required")
        return context

    @staticmethod
    def _record(value: Any) -> DecisionRecord:
        if not isinstance(value, dict):
            raise ValueError("stored decision has an invalid shape")
        raw_score = value.get("score")
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise ValueError("stored decision score must be numeric")
        try:
            record = DecisionRecord(
                decision_id=value["decision_id"],
                created_at=value["created_at"],
                symbol=value.get("symbol"),
                timeframe=value.get("timeframe"),
                signal=value["signal"],
                score=float(raw_score),
                confirmed=value["confirmed"],
                reason=value["reason"],
                execution_allowed=value.get("execution_allowed", False),
                outcome=value.get("outcome"),
                outcome_source=value.get("outcome_source", "MANUAL_STUDY"),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("stored decision failed domain validation") from exc
        if (
            not isinstance(record.decision_id, str) or not record.decision_id.strip()
            or len(record.decision_id) > 120
            or not isinstance(record.created_at, str) or not record.created_at.strip()
            or not isinstance(record.signal, str) or record.signal not in {"COMPRA", "VENDA", "AGUARDAR"}
            or not isfinite(record.score)
            or (record.symbol is not None and not isinstance(record.symbol, str))
            or (record.timeframe is not None and not isinstance(record.timeframe, str))
            or not isinstance(record.reason, str)
            or not isinstance(record.confirmed, bool)
            or not isinstance(record.execution_allowed, bool)
            or record.execution_allowed
            or (record.outcome is not None and record.outcome not in {"WIN", "LOSS", "DRAW", "OPEN", "VOID"})
            or record.outcome_source != "MANUAL_STUDY"
        ):
            raise ValueError("stored decision failed domain validation")
        return record

    def save(self, context: TenantContext, record: DecisionRecord) -> bool:
        trusted = self._context(context)
        if not isinstance(record, DecisionRecord):
            raise TypeError("DecisionRecord is required")
        if record.execution_allowed:
            raise ValueError("decision memory cannot store execution authority")
        record_key = self._RECORD_PREFIX + record.decision_id
        # Record and index are committed together. Concurrent retries cannot
        # overwrite a manual outcome or leave an unindexed orphan record.
        return self.storage.put_if_absent_with_index(
            trusted,
            record_key,
            record.to_dict(),
            self._INDEX_KEY,
            {"decision_id": record.decision_id},
            unique_field="decision_id",
            limit=2000,
        )

    def load(self, context: TenantContext, *, limit: int = 1000) -> list[DecisionRecord]:
        trusted = self._context(context)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 2000:
            raise ValueError("limit must be an integer between 1 and 2000")
        index = self.storage.get(trusted, self._INDEX_KEY)
        if index is None:
            return []
        if not isinstance(index, list) or any(
            not isinstance(item, dict)
            or not isinstance(item.get("decision_id"), str)
            or not item["decision_id"].strip()
            for item in index
        ):
            raise ValueError("stored decision index has an invalid shape")
        outcomes = self.storage.get(trusted, self._OUTCOMES_KEY)
        outcome_by_decision: dict[str, str] = {}
        if outcomes is not None:
            if not isinstance(outcomes, list):
                raise ValueError("stored decision outcomes have an invalid shape")
            for item in outcomes:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("decision_id"), str)
                    or not item["decision_id"].strip()
                    or item.get("outcome") not in {"WIN", "LOSS", "DRAW", "OPEN", "VOID"}
                    or item.get("outcome_source") != "MANUAL_STUDY"
                    or item["decision_id"] in outcome_by_decision
                ):
                    raise ValueError("stored decision outcomes have an invalid shape")
                outcome_by_decision[item["decision_id"]] = item["outcome"]
        records: list[DecisionRecord] = []
        for item in index[-limit:]:
            raw = self.storage.get(
                trusted, self._RECORD_PREFIX + item["decision_id"]
            )
            if raw is None:
                raise ValueError("decision index references a missing record")
            record = self._record(raw)
            if record.decision_id != item["decision_id"]:
                raise ValueError("decision index and record identifiers do not match")
            appended_outcome = outcome_by_decision.get(record.decision_id)
            if appended_outcome is not None:
                if record.outcome is not None and record.outcome != appended_outcome:
                    raise ValueError("legacy decision outcome conflicts with append-only outcome ledger")
                record = record.with_outcome(appended_outcome, source="MANUAL_STUDY")
            records.append(record)
        return records

    def record_outcome(
        self, context: TenantContext, decision_id: str, outcome: str
    ) -> DecisionRecord:
        trusted = self._context(context)
        if not isinstance(decision_id, str) or not decision_id.strip() or len(decision_id.strip()) > 120:
            raise ValueError("decision_id is required and must not exceed 120 characters")
        raw = self.storage.get(trusted, self._RECORD_PREFIX + decision_id.strip())
        if raw is None:
            raise ValueError("decision_id não encontrado")
        current = self._record(raw)
        updated = current.with_outcome(outcome, source="MANUAL_STUDY")
        existing_ledger = self.storage.get(trusted, self._OUTCOMES_KEY)
        existing_item = next(
            (
                item for item in existing_ledger or []
                if isinstance(item, dict) and item.get("decision_id") == updated.decision_id
            ),
            None,
        )
        if current.outcome is not None:
            if existing_item is not None and existing_item.get("outcome") != current.outcome:
                raise ValueError("legacy decision outcome conflicts with append-only outcome ledger")
            if current.outcome != outcome:
                raise ValueError("manual outcome already recorded; correction requires an audited correction flow")
            return current
        appended = self.storage.append_unique_list_item(
            trusted,
            self._OUTCOMES_KEY,
            {
                "decision_id": updated.decision_id,
                "outcome": updated.outcome,
                "outcome_source": "MANUAL_STUDY",
            },
            unique_field="decision_id",
            limit=2000,
        )
        if appended:
            return updated
        # Another request may have won the unique append concurrently. Read
        # its committed value and never silently replace a different outcome.
        outcomes = self.storage.get(trusted, self._OUTCOMES_KEY)
        existing = next(
            (
                item for item in outcomes or []
                if isinstance(item, dict) and item.get("decision_id") == updated.decision_id
            ),
            None,
        )
        if existing is None or existing.get("outcome_source") != "MANUAL_STUDY":
            raise ValueError("decision outcome append could not be verified")
        if existing.get("outcome") != outcome:
            raise ValueError(
                "manual outcome already recorded; correction requires an audited correction flow"
            )
        return updated

    def readiness(self) -> dict[str, object]:
        return {
            "status": "LOCAL_TENANT_SCOPED_DECISION_MEMORY",
            "storage_provider": str(getattr(self.storage, "provider_name", "UNKNOWN")),
            "tenant_context_required": True,
            "legacy_global_history_migrated": False,
            "production_durable": self.storage.ready_for_production,
            "production_ready": False,
            "execution_authorized": False,
        }
