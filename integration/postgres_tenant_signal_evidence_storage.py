"""Shared PostgreSQL persistence for immutable tenant signal evidence and outcomes."""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from analysis.signal_outcome_resolver import resolve_next_candle_direction_safe
from data.timeframes import normalize_timeframe
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_COLS=("source_id","signal_id","symbol","timeframe","direction","model_version","evidence_score","score_semantics","candle_close_at","observed_at","valid_until","provenance")

def _scope(context):
    owner=require_tenant_context(context)
    return owner.tenant_id,owner.subject_id

def _iso(value):
    parsed=value if isinstance(value,datetime) else datetime.fromisoformat(str(value).replace("Z","+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None: raise RuntimeError("timestamp without timezone")
    return parsed.astimezone(timezone.utc).isoformat()

def _record(row):
    result=dict(zip(_COLS,row))
    for key in ("candle_close_at","observed_at","valid_until"): result[key]=_iso(result[key])
    result["evidence_score"]=float(result["evidence_score"])
    result.update(score_type="EVIDENCE_STRENGTH",probability_of_profit=None)
    return result

class PostgresTenantSignalEvidenceStorage:
    """Shared DB adapter. Missing readiness_report deliberately keeps runtime fail-closed."""
    def __init__(
        self,
        connection_factory: Callable[[], Any],
        *,
        schema_connection_factory: Callable[[], Any] | None = None,
    ):
        if not callable(connection_factory):
            raise ValueError("connection_factory must be callable")
        if getattr(connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory, "production_durable", False) is not True:
            raise RuntimeError("production durability attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        self._factory = connection_factory
        self._schema_factory = schema_connection_factory or connection_factory
        self._ready = False
    def initialize_schema(self):
        PostgresTenantStorage(
            self._factory,
            schema_connection_factory=self._schema_factory,
        ).initialize_schema()
        self._ready = True
    def _connect(self):
        if not self._ready: raise RuntimeError("PostgreSQL signal audit schema has not been initialized")
        return self._factory()
    def record_signal(self,context:TenantContext,expected:tuple[Any,...])->bool:
        tenant,subject=_scope(context); con=self._connect(); cur=None
        try:
            cur=con.cursor()
            cur.execute("""INSERT INTO controlador_tenant_signal_evidence
            (tenant_id,subject_id,source_id,signal_id,symbol,timeframe,direction,model_version,evidence_score,score_semantics,candle_close_at,observed_at,valid_until,provenance)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::timestamptz,%s::timestamptz,%s::timestamptz,%s)
            ON CONFLICT (tenant_id,subject_id,signal_id) DO NOTHING""",(tenant,subject,*expected))
            inserted=cur.rowcount==1
            cur.execute("SELECT "+",".join(_COLS)+" FROM controlador_tenant_signal_evidence WHERE tenant_id=%s AND subject_id=%s AND signal_id=%s",(tenant,subject,expected[1]))
            row=cur.fetchone()
            if row is None: raise RuntimeError("signal evidence insert could not be verified")
            actual=_record(tuple(row)); wanted=dict(zip(_COLS,expected))
            for key in ("candle_close_at","observed_at","valid_until"): wanted[key]=_iso(wanted[key])
            if any(actual[k]!=wanted[k] for k in _COLS): raise ValueError("signal_id already exists with different immutable evidence")
            con.commit(); return inserted
        except Exception: con.rollback(); raise
        finally:
            if cur is not None: cur.close()
            con.close()
    def list_signals(self,context:TenantContext,*,symbol=None,timeframe=None):
        tenant,subject=_scope(context); clauses=["tenant_id=%s","subject_id=%s"]; params=[tenant,subject]
        if symbol is not None: clauses.append("symbol=%s"); params.append(symbol)
        if timeframe is not None: clauses.append("timeframe=%s"); params.append(timeframe)
        con=self._connect(); cur=None
        try:
            cur=con.cursor(); cur.execute("SELECT "+",".join(_COLS)+" FROM controlador_tenant_signal_evidence WHERE "+" AND ".join(clauses)+" ORDER BY observed_at ASC",params)
            return [_record(tuple(row)) for row in cur.fetchall()]
        finally:
            if cur is not None: cur.close()
            con.close()
    def resolve(self,context:TenantContext,signal_id:str,candle:Mapping[str,Any],*,provenance:str):
        tenant,subject=_scope(context); con=self._connect(); cur=None
        try:
            cur=con.cursor(); cur.execute("SELECT "+",".join(_COLS)+" FROM controlador_tenant_signal_evidence WHERE tenant_id=%s AND subject_id=%s AND signal_id=%s FOR UPDATE",(tenant,subject,signal_id))
            row=cur.fetchone()
            if row is None: raise LookupError("signal not found in tenant scope")
            cur.execute("SELECT 1 FROM controlador_tenant_signal_outcomes WHERE tenant_id=%s AND subject_id=%s AND signal_id=%s",(tenant,subject,signal_id))
            if cur.fetchone() is not None: raise ValueError("signal outcome is immutable once resolved")
            result=resolve_next_candle_direction_safe(_record(tuple(row)),candle,provenance=provenance)
            cur.execute("""INSERT INTO controlador_tenant_signal_outcomes
            (tenant_id,subject_id,signal_id,outcome,outcome_status,outcome_definition,candle_open_at,candle_close_at,provenance,net_profit_status)
            VALUES (%s,%s,%s,%s,%s,%s,%s::timestamptz,%s::timestamptz,%s,%s)""",
            (tenant,subject,result["signal_id"],result["outcome"],result["outcome_status"],result["outcome_definition"],result["candle_open_at"],result["candle_close_at"],result["provenance"],result["net_profit_status"]))
            con.commit(); return result
        except Exception: con.rollback(); raise
        finally:
            if cur is not None: cur.close()
            con.close()
    def resolve_pending_for_candle(self,context:TenantContext,*,source_id:str,candle:Mapping[str,Any],provenance:str):
        tenant,subject=_scope(context); con=self._connect(); cur=None
        try:
            cur=con.cursor(); cur.execute("""SELECT e.signal_id FROM controlador_tenant_signal_evidence e
            LEFT JOIN controlador_tenant_signal_outcomes o ON o.tenant_id=e.tenant_id AND o.subject_id=e.subject_id AND o.signal_id=e.signal_id
            WHERE e.tenant_id=%s AND e.subject_id=%s AND e.source_id=%s AND e.symbol=%s AND e.timeframe=%s AND e.candle_close_at=%s::timestamptz
            AND e.direction IN ('COMPRA','VENDA') AND o.signal_id IS NULL ORDER BY e.observed_at ASC""",
            (tenant,subject,source_id,str(candle["symbol"]).strip().upper(),normalize_timeframe(candle["timeframe"]),_iso(candle["open_time"])))
            pending=[str(row[0]) for row in cur.fetchall()]
        finally:
            if cur is not None: cur.close()
            con.close()
        resolved=[]
        for sid in pending:
            try: resolved.append(self.resolve(context,sid,candle,provenance=provenance))
            except ValueError as exc:
                if "immutable once resolved" not in str(exc): raise
        return resolved
    def list_outcomes(self,context:TenantContext):
        tenant,subject=_scope(context); con=self._connect(); cur=None
        try:
            cur=con.cursor(); cur.execute("""SELECT signal_id,outcome,outcome_status,outcome_definition,candle_open_at,candle_close_at,provenance,net_profit_status
            FROM controlador_tenant_signal_outcomes WHERE tenant_id=%s AND subject_id=%s ORDER BY candle_close_at ASC""",(tenant,subject))
            return [{"signal_id":str(r[0]),"outcome":None if r[1] is None else bool(r[1]),"outcome_status":r[2],"outcome_definition":r[3],"candle_open_at":None if r[4] is None else _iso(r[4]),"candle_close_at":None if r[5] is None else _iso(r[5]),"provenance":r[6],"net_profit_status":r[7],"probability_of_profit":None,"calibration_eligible":False} for r in cur.fetchall()]
        finally:
            if cur is not None: cur.close()
            con.close()
