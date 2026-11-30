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
        PostgresMigration(
            version=16,
            name="tenant_operation_learning_journal",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_operation_learning_locks (
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, subject_id)
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS controlador_tenant_operation_learning (
                    journal_sequence BIGINT GENERATED ALWAYS AS IDENTITY,
                    tenant_id TEXT NOT NULL,
                    subject_id TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    note_id TEXT NOT NULL,
                    reconciliation_state TEXT NOT NULL,
                    learning_eligible BOOLEAN NOT NULL,
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT,
                    record_hash TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, subject_id, cycle_id),
                    UNIQUE (tenant_id, subject_id, note_id),
                    UNIQUE (journal_sequence)
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_operation_learning_owner_time
                ON controlador_tenant_operation_learning
                    (tenant_id, subject_id, journal_sequence)
                """,
                """
                CREATE OR REPLACE FUNCTION controlador_reject_operation_learning_mutation()
                RETURNS trigger LANGUAGE plpgsql
                AS 'BEGIN RAISE EXCEPTION ''operation learning journal is append-only''; END;'
                """,
                """
                DROP TRIGGER IF EXISTS trg_controlador_operation_learning_immutable
                ON controlador_tenant_operation_learning
                """,
                """
                CREATE TRIGGER trg_controlador_operation_learning_immutable
                BEFORE UPDATE OR DELETE ON controlador_tenant_operation_learning
                FOR EACH ROW EXECUTE FUNCTION controlador_reject_operation_learning_mutation()
                """,
            ),
        PostgresMigration(
            version=17,
            name="economic_calendar_observations_append_only",
            statements=(
                """
                CREATE TABLE IF NOT EXISTS controlador_economic_calendar_observations (
                    source_id TEXT NOT NULL,
                    source_event_id TEXT NOT NULL,
                    observed_at TEXT NOT NULL,
                    scheduled_at TEXT,
                    scheduled_date TEXT,
                    status TEXT NOT NULL,
                    impact TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (source_id, source_event_id, observed_at)
                )
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_economic_calendar_scheduled
                ON controlador_economic_calendar_observations
                    (scheduled_at, scheduled_date, source_id)
                """,
                """
                CREATE OR REPLACE FUNCTION controlador_reject_economic_calendar_mutation()
                RETURNS trigger LANGUAGE plpgsql
                AS 'BEGIN RAISE EXCEPTION ''economic calendar observations are append-only''; END;'
                """,
                """
                DROP TRIGGER IF EXISTS trg_controlador_economic_calendar_immutable
                ON controlador_economic_calendar_observations
                """,
                """
                CREATE TRIGGER trg_controlador_economic_calendar_immutable
                BEFORE UPDATE OR DELETE ON controlador_economic_calendar_observations
                FOR EACH ROW EXECUTE FUNCTION controlador_reject_economic_calendar_mutation()
                """,
            ),
        ),
        ),
    )
