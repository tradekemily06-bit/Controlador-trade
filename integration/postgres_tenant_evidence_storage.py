"""Shared PostgreSQL persistence adapters for tenant market snapshots and learning journal."""
from __future__ import annotations
import hashlib
import json
from typing import Any, Callable
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

class _PostgresAdapter:
    def __init__(self,connection_factory:Callable[[],Any]):
        if not callable(connection_factory): raise ValueError("connection_factory must be callable")
        if getattr(connection_factory,"shared_database",False) is not True: raise RuntimeError("shared PostgreSQL provider attestation is required")
        if getattr(connection_factory,"production_durable",False) is not True: raise RuntimeError("production durability attestation is required")
        self.connection_factory=connection_factory
        self._ready=False
    def initialize_schema(self):
        PostgresTenantStorage(self.connection_factory).initialize_schema()
        self._ready=True
    def _connection(self):
        if not self._ready: raise RuntimeError("PostgreSQL evidence schema has not been initialized")
        return self.connection_factory()
    @staticmethod
    def _scope(context):
        owner=require_tenant_context(context)
        return owner.tenant_id,owner.subject_id

class PostgresTenantMarketSnapshotStorage(_PostgresAdapter):
    """Append-only tenant snapshot storage with SHA-256 verification."""
    def record(self,context:TenantContext,identity:tuple[Any,...])->dict[str,Any]:
        tenant,subject=self._scope(context)
        values=identity[2:]
        snapshot_id=values[0]
        connection=self._connection(); cursor=None
        try:
            cursor=connection.cursor()
            cursor.execute("""INSERT INTO controlador_tenant_market_snapshots
            (tenant_id,subject_id,snapshot_id,source_id,symbol,timeframe,received_at,first_candle_at,last_candle_at,candle_count,payload_json,payload_sha256,recorded_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (tenant_id,subject_id,snapshot_id) DO NOTHING""",(tenant,subject,*values))
            inserted=cursor.rowcount==1
            cursor.execute("""SELECT source_id,symbol,timeframe,received_at,first_candle_at,last_candle_at,candle_count,payload_sha256
            FROM controlador_tenant_market_snapshots WHERE tenant_id=%s AND subject_id=%s AND snapshot_id=%s""",(tenant,subject,snapshot_id))
            row=cursor.fetchone()
            if row is None: raise RuntimeError("snapshot insert could not be verified")
            expected=(values[1],values[2],values[3],values[4],values[5],values[6],values[7],values[9])
            actual=tuple(row)
            if actual!=expected: raise ValueError("snapshot_id already exists with different immutable data")
            connection.commit()
            return {"snapshot_id":snapshot_id,"status":"RECORDED" if inserted else "ALREADY_RECORDED","payload_sha256":values[9],"candle_count":values[7]}
        except Exception: connection.rollback(); raise
        finally:
            if cursor is not None: cursor.close()
            connection.close()
    def get(self,context:TenantContext,snapshot_id:str):
        tenant,subject=self._scope(context); connection=self._connection(); cursor=None
        try:
            cursor=connection.cursor()
            cursor.execute("""SELECT snapshot_id,source_id,symbol,timeframe,received_at,first_candle_at,last_candle_at,candle_count,payload_json,payload_sha256,recorded_at
            FROM controlador_tenant_market_snapshots WHERE tenant_id=%s AND subject_id=%s AND snapshot_id=%s""",(tenant,subject,snapshot_id))
            row=cursor.fetchone()
            if row is None: return None
            names=("snapshot_id","source_id","symbol","timeframe","received_at","first_candle_at","last_candle_at","candle_count","payload_json","payload_sha256","recorded_at")
            item=dict(zip(names,row)); encoded=item["payload_json"]
            digest=hashlib.sha256(encoded.encode("utf-8")).hexdigest()
            if digest!=item["payload_sha256"]: raise RuntimeError("stored market snapshot checksum mismatch")
            return {"snapshot_id":item["snapshot_id"],"source_id":item["source_id"],"symbol":item["symbol"],"timeframe":item["timeframe"],"received_at":item["received_at"],"first_candle_at":item["first_candle_at"],"last_candle_at":item["last_candle_at"],"candle_count":item["candle_count"],"payload":json.loads(encoded),"payload_sha256":digest,"recorded_at":item["recorded_at"],"provenance_status":"PROVIDER_BOUNDARY_ASSERTED_NOT_INDEPENDENTLY_VERIFIED"}
        finally:
            if cursor is not None: cursor.close()
            connection.close()

class PostgresTenantOperationLearningStorage(_PostgresAdapter):
    """Append-only hash chain serialized by a tenant/subject advisory transaction lock."""
    def record_post_demo_result(self,context:TenantContext,*,cycle_id:str,note_id:str,reconciliation_state:str,eligible:bool,payload:dict[str,Any],encoded:str,recorded_at:str)->dict[str,Any]:
        tenant,subject=self._scope(context); connection=self._connection(); cursor=None
        try:
            cursor=connection.cursor()
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",(f"{tenant}{chr(31)}{subject}{chr(31)}operation-learning",))
            cursor.execute("SELECT payload_json,record_hash FROM controlador_tenant_operation_learning WHERE tenant_id=%s AND subject_id=%s AND cycle_id=%s",(tenant,subject,cycle_id))
            existing=cursor.fetchone()
            if existing is not None:
                if existing[0]!=encoded: raise ValueError("operation learning cycle is immutable and conflicts with existing record")
                connection.commit()
                return {"status":"IDEMPOTENT_REPLAY","record_hash":existing[1],"learning_eligible":False,"execution_authorized":False}
            cursor.execute("SELECT record_hash FROM controlador_tenant_operation_learning WHERE tenant_id=%s AND subject_id=%s ORDER BY sequence_id DESC LIMIT 1",(tenant,subject))
            previous=cursor.fetchone()
            previous_hash=previous[0] if previous else None
            digest_input=json.dumps({"tenant_id":tenant,"subject_id":subject,"previous_hash":previous_hash,"payload":payload},ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False)
            record_hash=hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
            cursor.execute("""INSERT INTO controlador_tenant_operation_learning
            (tenant_id,subject_id,cycle_id,note_id,reconciliation_state,learning_eligible,payload_json,previous_hash,record_hash,recorded_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",(tenant,subject,cycle_id,note_id,reconciliation_state,eligible,encoded,previous_hash,record_hash,recorded_at))
            connection.commit()
            return {"status":"RECORDED","record_hash":record_hash,"learning_eligible":eligible,"record_class":payload["record_class"],"execution_authorized":False}
        except Exception: connection.rollback(); raise
        finally:
            if cursor is not None: cursor.close()
            connection.close()
    def list_for_owner(self,context:TenantContext):
        tenant,subject=self._scope(context); connection=self._connection(); cursor=None
        try:
            cursor=connection.cursor()
            cursor.execute("""SELECT cycle_id,note_id,reconciliation_state,learning_eligible,payload_json,previous_hash,record_hash,recorded_at
            FROM controlador_tenant_operation_learning WHERE tenant_id=%s AND subject_id=%s ORDER BY sequence_id ASC""",(tenant,subject))
            names=("cycle_id","note_id","reconciliation_state","learning_eligible","payload_json","previous_hash","record_hash","recorded_at")
            return [dict(zip(names,row)) for row in cursor.fetchall()]
        finally:
            if cursor is not None: cursor.close()
            connection.close()
