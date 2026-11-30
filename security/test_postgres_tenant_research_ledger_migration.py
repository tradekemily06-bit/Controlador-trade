from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from uuid import uuid4

_POSTGRES_DSN = os.getenv("CONTROLADOR_TEST_POSTGRES_DSN", "").strip()
try:
    import psycopg
    from psycopg import sql
except ImportError:
    psycopg = None
    sql = None

from analysis.tenant_market_snapshot_store import TenantMarketSnapshotStore
from analysis.tenant_operation_learning_store import TenantOperationLearningStore
from analysis.tenant_research_ledger_sqlite_postgres_migration import TenantResearchLedgerSQLitePostgresMigrator
from analysis.tenant_signal_evidence_store import TenantSignalEvidenceStore
from analysis.tenant_signal_outcome_store import TenantSignalOutcomeStore
from analysis.tenant_strategy_trial_ledger import TenantStrategyTrialLedger
from security.postgres_tenant_storage import PostgresTenantStorage
from security.tenant_context import TenantContext


@unittest.skipUnless(_POSTGRES_DSN and psycopg is not None, "requires live PostgreSQL integration environment")
class PostgreSQLTenantResearchLedgerMigrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin = psycopg.connect(_POSTGRES_DSN, autocommit=True)

    @classmethod
    def tearDownClass(cls):
        cls.admin.close()

    def setUp(self):
        self.schema = "ct_research_migration_" + uuid4().hex
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
        self.addCleanup(self._drop_schema)

        class Factory:
            shared_database = True
            production_durable = True

            def __call__(_self):
                return psycopg.connect(_POSTGRES_DSN, options=f"-c search_path={self.schema}")

        self.factory = Factory()
        PostgresTenantStorage(self.factory).initialize_schema()

    def _drop_schema(self):
        with self.admin.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(self.schema)))

    def test_research_ledgers_import_idempotently_with_owner_isolation(self):
        owner = TenantContext("research-tenant-a", "subject-a")
        other = TenantContext("research-tenant-b", "subject-a")
        with tempfile.TemporaryDirectory() as directory:
            source_path = os.path.join(directory, "research.sqlite3")
            TenantSignalEvidenceStore(source_path)
            TenantSignalOutcomeStore(TenantSignalEvidenceStore(source_path))
            TenantMarketSnapshotStore(source_path)
            TenantStrategyTrialLedger(source_path)
            TenantOperationLearningStore(source_path)

            db = sqlite3.connect(source_path)
            try:
                db.execute(
                    """INSERT INTO tenant_signal_evidence
                    (tenant_id,subject_id,source_id,signal_id,symbol,timeframe,direction,
                     model_version,evidence_score,score_semantics,candle_close_at,observed_at,
                     valid_until,provenance)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (owner.tenant_id,owner.subject_id,"provider-a","signal-1","EURUSD","M5",
                     "COMPRA","model-v1",75.0,"EVIDENCE_STRENGTH_NOT_WIN_PROBABILITY",
                     "2026-11-30T10:00:00+00:00","2026-11-30T10:00:01+00:00",
                     "2026-11-30T10:05:00+00:00","REAL_MARKET_DATA"),
                )
                db.execute(
                    """INSERT INTO tenant_signal_outcomes
                    (tenant_id,subject_id,signal_id,outcome,outcome_status,outcome_definition,
                     candle_open_at,candle_close_at,provenance,net_profit_status)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (owner.tenant_id,owner.subject_id,"signal-1",1,"RESOLVED",
                     "NEXT_CANDLE_DIRECTION","2026-11-30T10:05:00+00:00",
                     "2026-11-30T10:10:00+00:00","REAL_MARKET_DATA","NOT_AVAILABLE"),
                )
                snapshot_payload = json.dumps({"symbol":"EURUSD","candles":[{"close":1.1}]},separators=(",",":"))
                db.execute(
                    """INSERT INTO tenant_market_snapshots
                    (tenant_id,subject_id,snapshot_id,source_id,symbol,timeframe,received_at,
                     first_candle_at,last_candle_at,candle_count,payload_json,payload_sha256,recorded_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (owner.tenant_id,owner.subject_id,"snapshot-1","provider-a","EURUSD","M5",
                     "2026-11-30T10:10:00+00:00","2026-11-30T10:00:00+00:00",
                     "2026-11-30T10:05:00+00:00",1,snapshot_payload,"a"*64,
                     "2026-11-30T10:10:01+00:00"),
                )
                db.execute("INSERT INTO tenant_strategy_experiment_locks VALUES (?,?,?)",
                           (owner.tenant_id,owner.subject_id,"experiment-1"))
                db.execute(
                    """INSERT INTO tenant_strategy_trials
                    (tenant_id,subject_id,experiment_id,trial_id,phase,strategy_version,dataset_id,
                     dataset_fingerprint,window_start,window_end,evaluated_at,metrics_json,record_hash)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (owner.tenant_id,owner.subject_id,"experiment-1","trial-1","SELECTION",
                     "strategy-v1","dataset-1","b"*64,"2026-11-01T00:00:00+00:00",
                     "2026-11-20T00:00:00+00:00","2026-11-21T00:00:00+00:00",
                     '{"sharpe":1.2}',"c"*64),
                )
                db.execute(
                    """INSERT INTO tenant_strategy_robustness_assessments
                    (tenant_id,subject_id,experiment_id,assessment_id,payload_json,record_hash,recorded_at)
                    VALUES (?,?,?,?,?,?,?)""",
                    (owner.tenant_id,owner.subject_id,"experiment-1","assessment-1",
                     '{"status":"REVIEW"}',"d"*64,"2026-11-21T00:00:01+00:00"),
                )
                db.execute("INSERT INTO tenant_operation_learning_locks VALUES (?,?)",
                           (owner.tenant_id,owner.subject_id))
                db.execute(
                    """INSERT INTO tenant_operation_learning
                    (tenant_id,subject_id,cycle_id,note_id,reconciliation_state,learning_eligible,
                     payload_json,previous_hash,record_hash,recorded_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (owner.tenant_id,owner.subject_id,"cycle-1","note-1","RECONCILED",1,
                     '{"record_class":"VERIFIED_LEARNING_EVIDENCE"}',None,"e"*64,
                     "2026-11-22T00:00:00+00:00"),
                )
                db.execute(
                    """INSERT INTO tenant_signal_evidence
                    (tenant_id,subject_id,source_id,signal_id,symbol,timeframe,direction,
                     model_version,evidence_score,score_semantics,candle_close_at,observed_at,
                     valid_until,provenance)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (other.tenant_id,other.subject_id,"provider-b","other-signal","GBPUSD","M5",
                     "VENDA","model-v1",60.0,"EVIDENCE_STRENGTH_NOT_WIN_PROBABILITY",
                     "2026-11-30T10:00:00+00:00","2026-11-30T10:00:01+00:00",
                     "2026-11-30T10:05:00+00:00","REAL_MARKET_DATA"),
                )
                db.commit()
            finally:
                db.close()

            migrator = TenantResearchLedgerSQLitePostgresMigrator(source_path, self.factory)
            snapshot = os.path.join(directory, "research.snapshot.json")
            manifest = migrator.export_snapshot(owner, snapshot)
            self.assertEqual(manifest["row_counts"]["tenant_signal_evidence"], 1)
            self.assertEqual(manifest["row_counts"]["tenant_market_snapshots"], 1)
            first = migrator.import_snapshot(owner, snapshot, manifest)
            second = migrator.import_snapshot(owner, snapshot, manifest)
            self.assertEqual(first["tables"]["tenant_strategy_trials"]["inserted"], 1)
            self.assertEqual(second["tables"]["tenant_strategy_trials"]["inserted"], 0)
            self.assertEqual(second["tables"]["tenant_strategy_trials"]["unchanged"], 1)
            self.assertTrue(second["reconciliation_passed"])
            with self.factory() as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT signal_id FROM controlador_tenant_signal_evidence WHERE tenant_id=%s AND subject_id=%s",
                        (other.tenant_id, other.subject_id),
                    )
                    self.assertEqual(cursor.fetchall(), [])
                    cursor.execute(
                        "SELECT count(*) FROM controlador_tenant_operation_learning WHERE tenant_id=%s AND subject_id=%s",
                        (owner.tenant_id, owner.subject_id),
                    )
                    self.assertEqual(cursor.fetchone()[0], 1)
            self.assertTrue(os.path.isfile(source_path))
            self.assertTrue(os.path.isfile(snapshot))
