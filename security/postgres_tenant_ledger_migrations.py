from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


def tenant_ledger_migrations() -> tuple[PostgresMigration, ...]:
    """Additional append-only tenant research ledger migrations."""
    return (
        PostgresMigration(
            version=15,
            name="tenant_strategy_trial_ledger",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_strategy_experiment_locks (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, subject_id, experiment_id)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_strategy_trials (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    trial_id TEXT NOT NULL,
                    phase TEXT NOT NULL CHECK (phase IN ('SELECTION', 'HOLDOUT')),
                    strategy_version TEXT NOT NULL,
                    dataset_id TEXT NOT NULL,
                    dataset_fingerprint TEXT NOT NULL CHECK (dataset_fingerprint ~ '^[a-f0-9]{64}$'),
                    window_start TEXT NOT NULL,
                    window_end TEXT NOT NULL,
                    evaluated_at TEXT NOT NULL,
                    metrics_json TEXT NOT NULL,
                    record_hash TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, subject_id, experiment_id, trial_id)
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_strategy_trials_experiment
                ON controlador_tenant_strategy_trials
                    (tenant_id, subject_id, experiment_id, phase, evaluated_at)
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_strategy_robustness_assessments (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    experiment_id TEXT NOT NULL,
                    assessment_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    record_hash TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, subject_id, experiment_id, assessment_id)
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_strategy_robustness_experiment
                ON controlador_tenant_strategy_robustness_assessments
                    (tenant_id, subject_id, experiment_id, recorded_at)
                """,
                """
                CREATE OR REPLACE FUNCTION controlador_reject_strategy_ledger_mutation()
                RETURNS trigger LANGUAGE plpgsql
                AS 'BEGIN RAISE EXCEPTION ''strategy research ledger is append-only''; END;'
                """,
                """
                DROP TRIGGER IF EXISTS trg_controlador_strategy_trials_immutable
                ON controlador_tenant_strategy_trials
                """,
                """
                CREATE TRIGGER trg_controlador_strategy_trials_immutable
                BEFORE UPDATE OR DELETE ON controlador_tenant_strategy_trials
                FOR EACH ROW EXECUTE FUNCTION controlador_reject_strategy_ledger_mutation()
                """,
                """
                DROP TRIGGER IF EXISTS trg_controlador_strategy_robustness_immutable
                ON controlador_tenant_strategy_robustness_assessments
                """,
                """
                CREATE TRIGGER trg_controlador_strategy_robustness_immutable
                BEFORE UPDATE OR DELETE ON controlador_tenant_strategy_robustness_assessments
                FOR EACH ROW EXECUTE FUNCTION controlador_reject_strategy_ledger_mutation()
                """,
            ),
        ),
    )
