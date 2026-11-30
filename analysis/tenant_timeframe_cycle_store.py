"""Durable, tenant-scoped audit ledger for completed timeframe analysis cycles.

This ledger is separate from the monitor's scheduling state. It records the
result of every completed cycle and fails closed if the shared adapter cannot
atomically deduplicate records. It never submits orders.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from data.timeframes import normalize_timeframe
from security.tenant_context import TenantContext
from security.tenant_storage import TenantAtomicListStorage, require_tenant_context


class TenantTimeframeCycleStore:
    """Append-only cycle history over an atomic tenant-scoped list adapter."""

    MAX_HISTORY_PER_STREAM = 2000

    def __init__(self, storage: TenantAtomicListStorage) -> None:
        if not isinstance(storage, TenantAtomicListStorage):
            raise TypeError("storage must implement TenantAtomicListStorage")
        if not callable(getattr(storage, "get", None)):
            raise TypeError("storage must also implement TenantStorageBoundary.get")
        self.storage = storage

    @staticmethod
    def _timestamp(value: Any, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} must be an ISO-8601 timestamp")
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{field} must be a valid ISO-8601 timestamp") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"{field} must include timezone")
        return parsed.astimezone(timezone.utc).isoformat()

    @staticmethod
    def _stream_key(source_id: str, symbol: str, timeframe: str) -> str:
        identity = json.dumps(
            [source_id, symbol, timeframe], ensure_ascii=True, separators=(",", ":")
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return f"timeframe_cycles:{digest}"

    def record_cycle(
        self,
        context: TenantContext,
        *,
        source_id: str,
        symbol: str,
        timeframe: str,
        candle_at: str,
        observed_at: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        owner = require_tenant_context(context)
        if not isinstance(source_id, str) or not source_id.strip() or len(source_id.strip()) > 200:
            raise ValueError("source_id must identify the provider/account")
        if not isinstance(symbol, str) or not symbol.strip() or len(symbol.strip()) > 32:
            raise ValueError("symbol is required")
        canonical_symbol = symbol.strip().upper()
        canonical_timeframe = normalize_timeframe(timeframe)
        closed_at = self._timestamp(candle_at, "candle_at")
        observed = self._timestamp(observed_at, "observed_at")
        if datetime.fromisoformat(closed_at) > datetime.fromisoformat(observed):
            raise ValueError("cycle observation cannot precede candle close")
        if not isinstance(result, dict):
            raise ValueError("result must be an object")
        # Round-trip through strict JSON to reject unserializable values,
        # NaN/Infinity and accidental object references such as TenantContext.
        result_json = json.dumps(
            result, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        )
        normalized_result = json.loads(result_json)
        identity = [owner.tenant_id, owner.subject_id, source_id.strip(),
                    canonical_symbol, canonical_timeframe, closed_at]
        cycle_id = hashlib.sha256(
            json.dumps(identity, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        record = {
            "cycle_id": cycle_id,
            "source_id": source_id.strip(),
            "symbol": canonical_symbol,
            "timeframe": canonical_timeframe,
            "candle_at": closed_at,
            "observed_at": observed,
            "result": normalized_result,
            "execution_authorized": False,
        }
        key = self._stream_key(source_id.strip(), canonical_symbol, canonical_timeframe)
        record_key = f"timeframe_cycle_record:{cycle_id}"
        index_item = {"cycle_id": cycle_id}
        inserted = self.storage.put_if_absent_with_index(
            owner, record_key, record, key, index_item,
            unique_field="cycle_id", limit=self.MAX_HISTORY_PER_STREAM,
        )
        if not inserted:
            existing = self.storage.get(owner, record_key)
            if not isinstance(existing, dict):
                raise RuntimeError("cycle deduplication reported a missing immutable record")
            if existing != record:
                raise ValueError("same timeframe candle produced conflicting immutable cycle evidence")
        return {"cycle_id": cycle_id, "status": "RECORDED" if inserted else "ALREADY_RECORDED"}

    def list_cycles(
        self,
        context: TenantContext,
        *,
        source_id: str,
        symbol: str,
        timeframe: str,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        owner = require_tenant_context(context)
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("source_id is required")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol is required")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        canonical_symbol = symbol.strip().upper()
        canonical_timeframe = normalize_timeframe(timeframe)
        key = self._stream_key(source_id.strip(), canonical_symbol, canonical_timeframe)
        index = self.storage.get(owner, key)
        if index is None:
            return []
        if not isinstance(index, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("cycle_id"), str)
            for item in index
        ):
            raise RuntimeError("stored timeframe cycle index has an invalid shape")
        output = []
        for item in reversed(index[-limit:]):
            record = self.storage.get(owner, f"timeframe_cycle_record:{item['cycle_id']}")
            if not isinstance(record, dict) or record.get("cycle_id") != item["cycle_id"]:
                raise RuntimeError("timeframe cycle index points to a missing immutable record")
            output.append(record)
        return output
