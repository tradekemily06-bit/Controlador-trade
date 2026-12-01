from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
import uuid
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from data.timeframes import get_timeframe_interval, normalize_timeframe
from data.provider_clock import expected_last_closed_candle as provider_expected_last_closed_candle
from security.tenant_context import TenantContext
from security.postgres_tenant_context import (
    postgres_tenant_assertion_scope,
    postgres_worker_data_connection_scope,
)


_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,31}$")


class MarketTimeframeMonitor:
    """Persistent subscriptions and candle-close analysis loop.

    The monitor only requests read-only analysis. It stores subscriptions and
    the last processed candle, and never submits orders. A worker runs only
    while the standalone server process is alive.
    """

    def __init__(
        self,
        path: str | Path | None,
        analyzer: Any,
        on_result: Callable[[dict[str, Any]], None] | None = None,
        *,
        poll_interval_seconds: float = 2.0,
        close_grace_seconds: float = 3.0,
        default_context: TenantContext | None = None,
        provider_clock: Callable[[TenantContext, str], datetime] | None = None,
        session_boundary_provider: Callable[[TenantContext, str, str], datetime] | None = None,
        storage: Any | None = None,
    ) -> None:
        if analyzer is None or not callable(getattr(analyzer, "analyze", None)):
            raise ValueError("analyzer must implement analyze")
        if poll_interval_seconds <= 0 or close_grace_seconds < 0:
            raise ValueError("invalid monitor timing")
        if storage is None and path is None:
            raise ValueError("SQLite path is required when no shared timeframe storage is injected")
        if storage is not None and not all(
            callable(getattr(storage, name, None)) for name in ("initialize_schema", "connect")
        ):
            raise TypeError("timeframe storage must implement initialize_schema and connect")
        self.storage = storage
        self.path = None if path is None else Path(path)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.analyzer = analyzer
        self.on_result = on_result
        if default_context is not None and not isinstance(default_context, TenantContext):
            raise TypeError("default_context must be a trusted TenantContext")
        self.default_context = default_context
        if provider_clock is not None and not callable(provider_clock):
            raise TypeError("provider_clock must be callable")
        self.provider_clock = provider_clock
        if session_boundary_provider is not None and not callable(session_boundary_provider):
            raise TypeError("session_boundary_provider must be callable")
        self.session_boundary_provider = session_boundary_provider
        self.poll_interval_seconds = float(poll_interval_seconds)
        self.close_grace_seconds = float(close_grace_seconds)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._worker_error: str | None = None
        if self.storage is not None:
            self.storage.initialize_schema()
        else:
            self._initialize()

    def _connect(self):
        if self.storage is not None:
            return self.storage.connect()
        if self.path is None:
            raise RuntimeError("SQLite timeframe storage path is unavailable")
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def _initialize(self) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS market_timeframe_watch_v2 (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    last_processed_candle TEXT,
                    last_signal TEXT,
                    last_status TEXT NOT NULL DEFAULT 'WAITING',
                    last_error TEXT,
                    PRIMARY KEY(tenant_id, subject_id, symbol, timeframe)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS market_timeframe_results_v2 (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    candle_at TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    PRIMARY KEY(tenant_id, subject_id, symbol, timeframe, candle_at)
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS market_timeframe_processing_lease (
                    lease_key TEXT PRIMARY KEY,
                    owner_token TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    tenant_id TEXT,
                    subject_id TEXT
                )
                """
            )
            lease_columns = {
                str(row["name"])
                for row in db.execute("PRAGMA table_info(market_timeframe_processing_lease)").fetchall()
            }
            if "tenant_id" not in lease_columns:
                db.execute("ALTER TABLE market_timeframe_processing_lease ADD COLUMN tenant_id TEXT")
            if "subject_id" not in lease_columns:
                db.execute("ALTER TABLE market_timeframe_processing_lease ADD COLUMN subject_id TEXT")
            # The pre-tenant schema was used only by the original single-user
            # runtime. Preserve its rows under the explicitly configured local
            # owner; never assign them to a remote user.
            if self.default_context is not None:
                legacy_watch = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_timeframe_watch'"
                ).fetchone()
                if legacy_watch:
                    db.execute(
                        """
                        INSERT OR IGNORE INTO market_timeframe_watch_v2
                        (tenant_id, subject_id, symbol, timeframe, enabled, created_at,
                         last_processed_candle, last_signal, last_status, last_error)
                        SELECT ?, ?, symbol, timeframe, enabled, created_at,
                               last_processed_candle, last_signal, last_status, last_error
                        FROM market_timeframe_watch
                        """,
                        (self.default_context.tenant_id, self.default_context.subject_id),
                    )
                legacy_results = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_timeframe_results'"
                ).fetchone()
                if legacy_results:
                    db.execute(
                        """
                        INSERT OR IGNORE INTO market_timeframe_results_v2
                        (tenant_id, subject_id, symbol, timeframe, candle_at, result_json, recorded_at)
                        SELECT ?, ?, symbol, timeframe, candle_at, result_json, recorded_at
                        FROM market_timeframe_results
                        """,
                        (self.default_context.tenant_id, self.default_context.subject_id),
                    )

    def _context(self, context: TenantContext | None) -> TenantContext:
        trusted = context if context is not None else self.default_context
        if not isinstance(trusted, TenantContext):
            raise PermissionError("trusted tenant context is required")
        return trusted

    @staticmethod
    def _validate_symbol(symbol: str) -> str:
        if not isinstance(symbol, str):
            raise ValueError("symbol must be text")
        value = symbol.strip().upper()
        if not _SYMBOL.fullmatch(value):
            raise ValueError("symbol inválido")
        return value

    def subscribe(self, symbol: str, timeframe: str, *, context: TenantContext | None = None, now: float | None = None) -> dict[str, Any]:
        trusted = self._context(context)
        normalized_symbol = self._validate_symbol(symbol)
        normalized_timeframe = normalize_timeframe(timeframe)
        current = time.time() if now is None else float(now)
        with self._lock, self._connect() as db:
            existing = db.execute(
                """
                SELECT enabled FROM market_timeframe_watch_v2
                WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=?
                """,
                (trusted.tenant_id, trusted.subject_id, normalized_symbol, normalized_timeframe),
            ).fetchone()
            active_count = db.execute(
                """
                SELECT COUNT(*) FROM market_timeframe_watch_v2
                WHERE tenant_id=? AND subject_id=? AND enabled=1
                """,
                (trusted.tenant_id, trusted.subject_id),
            ).fetchone()[0]
            if (existing is None or not bool(existing["enabled"])) and active_count >= 100:
                raise ValueError("limite de 100 assinaturas ativas atingido")
            db.execute(
                """
                INSERT INTO market_timeframe_watch_v2
                (tenant_id, subject_id, symbol, timeframe, enabled, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(tenant_id, subject_id, symbol, timeframe)
                DO UPDATE SET enabled=1, last_error=NULL
                """,
                (trusted.tenant_id, trusted.subject_id, normalized_symbol, normalized_timeframe, current),
            )
        return {"symbol": normalized_symbol, "timeframe": normalized_timeframe, "enabled": True}

    def unsubscribe(self, symbol: str, timeframe: str, *, context: TenantContext | None = None) -> bool:
        trusted = self._context(context)
        normalized_symbol = self._validate_symbol(symbol)
        normalized_timeframe = normalize_timeframe(timeframe)
        with self._lock, self._connect() as db:
            cursor = db.execute(
                """
                UPDATE market_timeframe_watch_v2 SET enabled=0
                WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=? AND enabled=1
                """,
                (trusted.tenant_id, trusted.subject_id, normalized_symbol, normalized_timeframe),
            )
        return cursor.rowcount == 1

    def subscriptions(self, context: TenantContext | None = None) -> list[dict[str, Any]]:
        trusted = self._context(context)
        with self._lock, self._connect() as db:
            rows = db.execute(
                """
                SELECT symbol, timeframe, enabled, last_processed_candle,
                       last_signal, last_status, last_error
                FROM market_timeframe_watch_v2
                WHERE tenant_id=? AND subject_id=?
                ORDER BY symbol, timeframe
                """,
                (trusted.tenant_id, trusted.subject_id),
            ).fetchall()
        return [
            {
                "symbol": row["symbol"],
                "timeframe": row["timeframe"],
                "enabled": bool(row["enabled"]),
                "last_processed_candle": row["last_processed_candle"],
                "last_signal": row["last_signal"],
                "status": row["last_status"],
                "last_error": row["last_error"],
            }
            for row in rows
        ]

    def latest_results(self, limit: int = 50, *, context: TenantContext | None = None) -> list[dict[str, Any]]:
        trusted = self._context(context)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be an integer from 1 to 200")
        with self._lock, self._connect() as db:
            rows = db.execute(
                """
                SELECT symbol, timeframe, candle_at, result_json, recorded_at
                FROM market_timeframe_results_v2
                WHERE tenant_id=? AND subject_id=?
                ORDER BY recorded_at DESC, symbol, timeframe
                LIMIT ?
                """,
                (trusted.tenant_id, trusted.subject_id, limit),
            ).fetchall()
        return [
            {
                "symbol": row["symbol"],
                "timeframe": row["timeframe"],
                "candle_at": row["candle_at"],
                "result": json.loads(row["result_json"]),
                "recorded_at": row["recorded_at"],
            }
            for row in rows
        ]

    @staticmethod
    def _bucket_start(now: datetime, interval_seconds: int) -> datetime:
        epoch = int(now.timestamp())
        if interval_seconds % 604800 == 0:
            offset = 3 * 86400  # Monday 00:00 UTC
            bucket = ((epoch + offset) // interval_seconds) * interval_seconds - offset
        else:
            bucket = (epoch // interval_seconds) * interval_seconds
        return datetime.fromtimestamp(bucket, tz=timezone.utc)

    def expected_last_closed_candle(
        self,
        timeframe: str,
        *,
        now: datetime | None = None,
        context: TenantContext | None = None,
        symbol: str | None = None,
    ) -> datetime:
        normalized = normalize_timeframe(timeframe)
        interval = int(get_timeframe_interval(normalized).total_seconds())
        if normalized.endswith(("d", "w")):
            if context is None or not symbol or self.session_boundary_provider is None:
                raise ValueError(
                    "D1/W1 require a verified provider session calendar; UTC fallback is disabled"
                )
            expected = self.session_boundary_provider(
                context, self._validate_symbol(symbol), normalized
            )
            if not isinstance(expected, datetime) or expected.tzinfo is None or expected.utcoffset() is None:
                raise ValueError("provider session calendar must return an aware candle-open timestamp")
            return expected.astimezone(timezone.utc)
        if self.provider_clock is not None:
            if context is None or not symbol:
                raise ValueError("provider clock requires tenant context and symbol")
            provider_now = self.provider_clock(context, self._validate_symbol(symbol))
            return provider_expected_last_closed_candle(
                normalized,
                provider_now=provider_now,
                close_grace_seconds=self.close_grace_seconds,
            )
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        eligible = current.astimezone(timezone.utc) - timedelta(seconds=self.close_grace_seconds)
        return self._bucket_start(eligible, interval) - timedelta(seconds=interval)

    def _record_error(self, context: TenantContext, symbol: str, timeframe: str, error: Exception) -> None:
        with self._lock, self._connect() as db:
            db.execute(
                """
                UPDATE market_timeframe_watch_v2 SET last_status='DATA_UNAVAILABLE',
                    last_error=? WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=?
                """,
                (str(error)[:500], context.tenant_id, context.subject_id, symbol, timeframe),
            )

    def _is_enabled(self, context: TenantContext, symbol: str, timeframe: str) -> bool:
        with self._lock, self._connect() as db:
            row = db.execute(
                """
                SELECT enabled FROM market_timeframe_watch_v2
                WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=?
                """,
                (context.tenant_id, context.subject_id, symbol, timeframe),
            ).fetchone()
        return bool(row and row["enabled"])

    @staticmethod
    def _processing_lease_key(context: TenantContext, symbol: str, timeframe: str) -> str:
        return json.dumps(
            [context.tenant_id, context.subject_id, symbol, timeframe],
            ensure_ascii=False, separators=(",", ":"),
        )

    def _acquire_processing_lease(
        self, context: TenantContext, symbol: str, timeframe: str,
        *, lease_seconds: float = 300.0,
    ) -> tuple[str, str, str, str] | None:
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float)):
            raise ValueError("lease_seconds must be a finite positive number")
        if not math.isfinite(lease_seconds) or lease_seconds <= 0:
            raise ValueError("lease_seconds must be a finite positive number")
        key = self._processing_lease_key(context, symbol, timeframe)
        token = uuid.uuid4().hex
        now = time.time()
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            claimed = db.execute(
                """
                INSERT INTO market_timeframe_processing_lease
                    (tenant_id, subject_id, lease_key, owner_token, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(lease_key) DO UPDATE SET
                    owner_token=excluded.owner_token,
                    expires_at=excluded.expires_at
                WHERE market_timeframe_processing_lease.tenant_id = excluded.tenant_id
                  AND market_timeframe_processing_lease.subject_id = excluded.subject_id
                  AND market_timeframe_processing_lease.expires_at <= ?
                """,
                (
                    context.tenant_id, context.subject_id, key, token,
                    now + lease_seconds, now,
                ),
            ).rowcount
            db.commit()
        return (context.tenant_id, context.subject_id, key, token) if claimed == 1 else None

    def _release_processing_lease(self, lease: tuple[str, str, str, str]) -> None:
        tenant_id, subject_id, key, token = lease
        with self._lock, self._connect() as db:
            db.execute(
                """
                DELETE FROM market_timeframe_processing_lease
                WHERE tenant_id=? AND subject_id=? AND lease_key=? AND owner_token=?
                """,
                (tenant_id, subject_id, key, token),
            )

    def _process(self, subscription: dict[str, Any], now: datetime) -> dict[str, Any] | None:
        context = TenantContext(tenant_id=subscription["tenant_id"], subject_id=subscription["subject_id"])
        symbol = subscription["symbol"]
        timeframe = subscription["timeframe"]
        lease = None
        try:
            expected = self.expected_last_closed_candle(
                timeframe, now=now, context=context, symbol=symbol
            )
            previous = subscription.get("last_processed_candle")
            if previous == expected.isoformat() or not self._is_enabled(context, symbol, timeframe):
                return None
            lease = self._acquire_processing_lease(context, symbol, timeframe)
            if lease is None:
                return None
            result = self.analyzer.analyze(
                symbol=symbol,
                timeframe=timeframe,
                limit=120,
                confirmed=True,
                filters_ok=True,
                decision_context=context,
            )
            market_data = result.get("market_data", {})
            last_candle = market_data.get("last_candle_at")
            if not isinstance(last_candle, str):
                raise ValueError("analyzer did not return last_candle_at")
            parsed_last = datetime.fromisoformat(last_candle.replace("Z", "+00:00"))
            if parsed_last.tzinfo is None or parsed_last.astimezone(timezone.utc) != expected:
                with self._lock, self._connect() as db:
                    db.execute(
                        """
                        UPDATE market_timeframe_watch_v2
                        SET last_status='WAITING_FOR_CLOSED_CANDLE', last_error=NULL
                        WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=?
                        """,
                        (context.tenant_id, context.subject_id, symbol, timeframe),
                    )
                return None

            signal = str(result.get("signal", "AGUARDAR"))
            enriched = {
                "symbol": symbol,
                "timeframe": timeframe,
                "candle_at": expected.isoformat(),
                "previous_signal": subscription.get("last_signal"),
                "tenant_context": context,
                "result": result,
            }
            # Respect unsubscribe requests that arrive while market data is
            # being fetched; do not emit a post-consent notification.
            if not self._is_enabled(context, symbol, timeframe):
                return None
            # A worker whose lease expired or was replaced cannot publish a
            # result. Stable notification IDs remain an additional dedupe layer.
            lease_tenant, lease_subject, lease_key, lease_token = lease
            with self._lock, self._connect() as lease_db:
                held = lease_db.execute(
                    """
                    SELECT 1 FROM market_timeframe_processing_lease
                    WHERE tenant_id=? AND subject_id=? AND lease_key=? AND owner_token=? AND expires_at>?
                    """,
                    (lease_tenant, lease_subject, lease_key, lease_token, time.time()),
                ).fetchone()
            if held is None:
                return None
            # Publish side effects before marking the candle processed. If
            # notification persistence fails, the next poll retries this
            # candle; stable notification IDs make that retry idempotent.
            if self.on_result is not None:
                self.on_result(enriched)
            serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
            with self._lock, self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                held = db.execute(
                    """
                    SELECT 1 FROM market_timeframe_processing_lease
                    WHERE tenant_id=? AND subject_id=? AND lease_key=? AND owner_token=? AND expires_at>?
                    """,
                    (lease_tenant, lease_subject, lease_key, lease_token, time.time()),
                ).fetchone()
                if held is None:
                    db.rollback()
                    return None
                db.execute(
                    """
                    INSERT OR IGNORE INTO market_timeframe_results_v2
                        (tenant_id, subject_id, symbol, timeframe, candle_at, result_json, recorded_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (context.tenant_id, context.subject_id, symbol, timeframe, expected.isoformat(), serialized, time.time()),
                )
                db.execute(
                    """
                    UPDATE market_timeframe_watch_v2
                    SET last_processed_candle=?, last_signal=?, last_status=?, last_error=NULL
                    WHERE tenant_id=? AND subject_id=? AND symbol=? AND timeframe=?
                    """,
                    (
                        expected.isoformat(),
                        signal,
                        str(result.get("status", "ANALYZED")),
                        context.tenant_id,
                        context.subject_id,
                        symbol,
                        timeframe,
                    ),
                )
            return enriched
        except Exception as exc:
            self._record_error(context, symbol, timeframe, exc)
            return None
        finally:
            if lease is not None:
                try:
                    self._release_processing_lease(lease)
                except Exception:
                    # Expired/replaced leases are intentionally left to their
                    # expiry; a stale owner must never delete a successor's lease.
                    pass

    def run_once(self, *, now: datetime | None = None) -> list[dict[str, Any]]:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        worker_claims = (
            self.storage is not None
            and getattr(self.storage, "worker_lease_isolation_verified", False) is True
        )
        if worker_claims:
            active = [
                (dict(item), item["tenant_assertion"])
                for item in self.storage.claim_market_timeframe_work(limit=500)
            ]
        else:
            with self._lock, self._connect() as db:
                active = [
                    (dict(row), None) for row in db.execute(
                        """
                        SELECT tenant_id, subject_id, symbol, timeframe, last_processed_candle, last_signal
                        FROM market_timeframe_watch_v2 WHERE enabled=1
                        ORDER BY tenant_id, subject_id, symbol, timeframe
                        """
                    ).fetchall()
                ]
        processed = []
        for item, assertion in active:
            if assertion is not None:
                item.pop("tenant_assertion", None)
                with postgres_tenant_assertion_scope(assertion), postgres_worker_data_connection_scope():
                    result = self._process(item, current.astimezone(timezone.utc))
            else:
                result = self._process(item, current.astimezone(timezone.utc))
            if result is not None:
                processed.append(result)
        return processed

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="controlador-market-timeframe-monitor",
                daemon=True,
            )
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
                self._worker_error = None
            except Exception as exc:
                self._worker_error = type(exc).__name__
            self._stop.wait(self.poll_interval_seconds)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=max(0.0, timeout))
            # A provider call may still be blocked after the join timeout.
            # Keep the thread reference so status remains truthful and start()
            # cannot create a second monitor worker alongside the first one.
            if not thread.is_alive():
                self._thread = None

    def status(self, context: TenantContext | None = None) -> dict[str, Any]:
        subscriptions = self.subscriptions(context)
        return {
            "enabled": sum(1 for item in subscriptions if item["enabled"]),
            "total": len(subscriptions),
            "worker_running": bool(self._thread is not None and self._thread.is_alive()),
            "poll_interval_seconds": self.poll_interval_seconds,
            "close_grace_seconds": self.close_grace_seconds,
            "provider_clock_configured": self.provider_clock is not None,
            "session_calendar_status": (
                "VERIFIED_PROVIDER_CALLBACK_CONFIGURED"
                if self.session_boundary_provider is not None
                else "D1_W1_FAIL_CLOSED"
            ),
            "worker_error_class": self._worker_error,
            "scope": "TENANT_AND_SUBJECT",
            "execution_authorized": False,
            "subscriptions": subscriptions,
        }
