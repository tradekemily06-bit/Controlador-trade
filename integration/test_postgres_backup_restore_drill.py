from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from integration.postgres_backup_restore_drill import (
    PostgresBackupRestoreDrill,
    PostgresBackupRestoreDrillError,
)


SOURCE_DSN = "postgresql://backup:source-secret@db.example.test/controlador?sslmode=verify-full"
RESTORE_DSN = "postgresql://restore:restore-secret@restore.db.example.test/controlador_restore_drill?sslmode=verify-full"


def _probe_from(probes):
    def probe(dsn):
        value = dict(next(probes))
        value.setdefault(
            "system_identifier",
            "100" if urlsplit(dsn).hostname == "db.example.test" else "200",
        )
        value.setdefault("security_inventory_sha256", "c" * 64)
        return value
    return probe


def test_pg_dump_and_actual_pg_restore_run_against_separate_empty_database(tmp_path):
    commands = []
    probes = iter([
        {"table_count": 3, "object_count": 8, "row_count": 8, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 3, "object_count": 8, "row_count": 8, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 3, "object_count": 8, "row_count": 8, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    ])

    def runner(command, **kwargs):
        commands.append((command, kwargs))
        if command[0] == "pg_dump":
            archive = Path(command[command.index("--file") + 1])
            archive.write_bytes(b"custom-format-postgres-backup")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path / "backups",
        command_runner=runner,
        database_probe=_probe_from(probes),
    )
    report = drill.run(backup_id="drill-001")

    assert report["status"] == "RESTORE_DRILL_PASSED"
    assert report["backup_sha256"]
    assert report["source_table_count"] == report["restored_table_count"] == 3
    assert report["restored_row_count"] == 8
    assert report["offsite_verified"] is False
    assert report["production_durable_claim_trusted"] is False
    assert [item[0][0] for item in commands] == ["pg_dump", "pg_restore"]
    assert "--format=custom" in commands[0][0]
    assert "--exit-on-error" in commands[1][0]
    assert "--single-transaction" in commands[1][0]
    assert "--clean" not in commands[1][0]
    assert SOURCE_DSN not in commands[0][0]
    assert RESTORE_DSN not in commands[1][0]
    assert commands[0][1]["env"]["PGPASSFILE"]
    assert commands[1][1]["env"]["PGPASSFILE"]


def test_restore_drill_refuses_non_empty_target_before_dump(tmp_path):
    commands = []
    probes = iter([
        {"table_count": 3, "object_count": 8, "row_count": 8, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 1, "object_count": 1, "row_count": 1, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    ])
    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        command_runner=lambda command, **kwargs: commands.append(command),
        database_probe=_probe_from(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="not empty"):
        drill.run(backup_id="drill-002")
    assert commands == []


def test_restore_drill_rejects_source_database_as_restore_target(tmp_path):
    with pytest.raises(ValueError, match="different database"):
        PostgresBackupRestoreDrill(
            SOURCE_DSN,
            SOURCE_DSN,
            backup_directory=tmp_path,
        )


def test_restore_drill_fails_closed_when_pg_restore_fails(tmp_path):
    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=1)

    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 2, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 1, "object_count": 2, "row_count": 2, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    ])
    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        command_runner=runner,
        database_probe=_probe_from(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="exit code 1"):
        drill.run(backup_id="drill-003")


def test_restore_drill_rejects_invalid_backup_identifier(tmp_path):
    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        database_probe=lambda dsn: {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    )
    with pytest.raises(ValueError, match="backup_id"):
        drill.run(backup_id="../unsafe")


def test_restore_drill_rejects_same_host_even_with_different_database(tmp_path):
    same_host_restore = "postgresql://restore:secret@db.example.test/isolated?sslmode=verify-full"
    with pytest.raises(ValueError, match="different PostgreSQL host"):
        PostgresBackupRestoreDrill(
            SOURCE_DSN,
            same_host_restore,
            backup_directory=tmp_path,
        )


def test_restore_drill_rejects_row_count_mismatch_after_restore(tmp_path):
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 10, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 1, "object_count": 2, "row_count": 10, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 1, "object_count": 2, "row_count": 9, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    ])

    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
        return SimpleNamespace(returncode=0)

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        command_runner=runner,
        database_probe=_probe_from(probes),
    )
    with pytest.raises(PostgresBackupRestoreDrillError, match="row-count"):
        drill.run(backup_id="drill-row-mismatch")



def test_successful_restore_emits_separate_attestation_receipt(tmp_path):
    commands = []
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 4, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 1, "object_count": 2, "row_count": 4, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        {"table_count": 1, "object_count": 2, "row_count": 4, "inventory_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
    ])
    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
        return SimpleNamespace(returncode=0)

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN, RESTORE_DSN, backup_directory=tmp_path,
        command_runner=runner,
        database_probe=_probe_from(probes),
        restore_attestor=lambda report: {
            "key_arn": "arn:aws:kms:region:account:key/restore-attestor",
            "payload_sha256": report["backup_sha256"],
            "signature_b64": "c2lnbmF0dXJl",
        },
    )
    result = drill.run(backup_id="attested-drill")
    assert result["attestation"]["key_arn"].endswith("restore-attestor")


def test_restore_drill_rejects_same_counts_with_different_table_inventory(tmp_path):
    probes = iter([
        {"table_count": 2, "object_count": 4, "row_count": 10, "inventory_sha256": "a" * 64},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "0" * 64},
        {"table_count": 2, "object_count": 4, "row_count": 10, "inventory_sha256": "a" * 64},
        {"table_count": 2, "object_count": 4, "row_count": 10, "inventory_sha256": "b" * 64},
    ])

    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
        return SimpleNamespace(returncode=0)

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN, RESTORE_DSN, backup_directory=tmp_path,
        command_runner=runner, database_probe=_probe_from(probes),
    )
    with pytest.raises(PostgresBackupRestoreDrillError, match="inventory"):
        drill.run(backup_id="inventory-mismatch")


def test_restore_drill_rejects_dns_alias_to_same_postgresql_cluster(tmp_path):
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "987654321"},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "b" * 64, "system_identifier": "987654321"},
    ])
    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        database_probe=_probe_from(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="source PostgreSQL cluster"):
        drill.run(backup_id="dns-alias-same-cluster")


def test_restore_drill_fails_closed_when_cluster_identity_is_missing(tmp_path):
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "b" * 64},
    ])
    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        database_probe=lambda _dsn: next(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="system identifier is unavailable"):
        drill.run(backup_id="missing-cluster-id")


def test_restore_drill_rejects_source_cluster_identity_change_during_dump(tmp_path):
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "100"},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "b" * 64, "system_identifier": "200"},
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "101"},
    ])

    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
        return SimpleNamespace(returncode=0)

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        command_runner=runner,
        database_probe=_probe_from(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="source database changed"):
        drill.run(backup_id="source-cluster-changed")


def test_restore_drill_rejects_changed_rls_or_policy_inventory(tmp_path):
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "100", "security_inventory_sha256": "c" * 64},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "b" * 64, "system_identifier": "200", "security_inventory_sha256": "d" * 64},
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "100", "security_inventory_sha256": "c" * 64},
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "200", "security_inventory_sha256": "d" * 64},
    ])

    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
        return SimpleNamespace(returncode=0)

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        command_runner=runner,
        database_probe=_probe_from(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="RLS, or security-policy inventory"):
        drill.run(backup_id="rls-policy-mismatch")


def test_restore_drill_fails_closed_when_security_inventory_is_missing(tmp_path):
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "100"},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "b" * 64, "system_identifier": "200"},
    ])
    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        database_probe=lambda _dsn: next(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="RLS and security-policy inventory evidence"):
        drill.run(backup_id="missing-security-inventory")


def test_restore_drill_rejects_different_application_role_membership_contract(tmp_path):
    probes = iter([
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "100", "security_inventory_sha256": "c" * 64},
        {"table_count": 0, "object_count": 0, "row_count": 0, "inventory_sha256": "b" * 64, "system_identifier": "200"},
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "100", "security_inventory_sha256": "c" * 64},
        {"table_count": 1, "object_count": 2, "row_count": 1, "inventory_sha256": "a" * 64, "system_identifier": "200", "security_inventory_sha256": "d" * 64},
    ])

    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
        return SimpleNamespace(returncode=0)

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN,
        RESTORE_DSN,
        backup_directory=tmp_path,
        command_runner=runner,
        database_probe=_probe_from(probes),
    )

    with pytest.raises(PostgresBackupRestoreDrillError, match="RLS, or security-policy inventory"):
        drill.run(backup_id="role-membership-mismatch")


@pytest.mark.parametrize(
    "backup_id,source_digest,restored_digest",
    [
        ("object-acl-mismatch", "c" * 64, "d" * 64),
        ("default-privileges-mismatch", "e" * 64, "f" * 64),
        ("object-owner-mismatch", "1" * 64, "2" * 64),
    ],
)
def test_restore_drill_rejects_acl_owner_or_default_privilege_drift(
    tmp_path, backup_id, source_digest, restored_digest
):
    probes = iter([
        {
            "table_count": 1, "object_count": 2, "row_count": 1,
            "inventory_sha256": "a" * 64, "system_identifier": "100",
            "security_inventory_sha256": source_digest,
        },
        {
            "table_count": 0, "object_count": 0, "row_count": 0,
            "inventory_sha256": "b" * 64, "system_identifier": "200",
        },
        {
            "table_count": 1, "object_count": 2, "row_count": 1,
            "inventory_sha256": "a" * 64, "system_identifier": "100",
            "security_inventory_sha256": source_digest,
        },
        {
            "table_count": 1, "object_count": 2, "row_count": 1,
            "inventory_sha256": "a" * 64, "system_identifier": "200",
            "security_inventory_sha256": restored_digest,
        },
    ])

    def runner(command, **kwargs):
        if command[0] == "pg_dump":
            Path(command[command.index("--file") + 1]).write_bytes(b"archive")
        return SimpleNamespace(returncode=0)

    drill = PostgresBackupRestoreDrill(
        SOURCE_DSN, RESTORE_DSN, backup_directory=tmp_path,
        command_runner=runner, database_probe=_probe_from(probes),
    )
    with pytest.raises(
        PostgresBackupRestoreDrillError,
        match="RLS, or security-policy inventory",
    ):
        drill.run(backup_id=backup_id)


def test_database_probe_queries_and_fingerprints_extended_acl_catalogs(monkeypatch):
    import sys
    from types import ModuleType

    class Cursor:
        def __init__(self):
            self.query = ""
            self.queries = []
            self.setting_rows = [
                ("worker_role", "controlador", ["application_name=private-setting-value"])
            ]
            self.publication_rows = [
                ("trade_publication", "replication_owner", True, True, True, False, False, False, [
                    ["public", "market_events", ["symbol", "price"], "symbol IS NOT NULL"]
                ])
            ]
            self.subscription_rows = [
                ("controlador", "trade_subscription", "replication_owner", True,
                 "trade_slot", "remote_apply", ["trade_publication"], "any", False,
                 "t", "d", True, True, True, "0/0", "DIRECT_CONNINFO")
            ]
            self.subscription_relation_rows = [
                ("controlador", "trade_subscription", "public", "market_events", "r")
            ]
            self.replication_slot_rows = [
                ("trade_slot", "pgoutput", "logical", "controlador", False, False)
            ]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, _params=None):
            self.query = query
            self.queries.append(query)

        def fetchone(self):
            if "system_identifier" in self.query:
                return ("123456789",)
            return (0,)

        def fetchall(self):
            if "pg_db_role_setting" in self.query:
                return self.setting_rows
            if "pg_publication" in self.query:
                return self.publication_rows
            if "pg_replication_slots" in self.query:
                return self.replication_slot_rows
            if "pg_subscription_rel" in self.query:
                return self.subscription_relation_rows
            if "pg_subscription" in self.query:
                return self.subscription_rows
            return []

    class Connection:
        def __init__(self):
            self.fake_cursor = Cursor()

        def cursor(self):
            return self.fake_cursor

        def close(self):
            pass

    connection = Connection()
    psycopg = ModuleType("psycopg")
    psycopg.connect = lambda *_args, **_kwargs: connection
    monkeypatch.setitem(sys.modules, "psycopg", psycopg)

    result = PostgresBackupRestoreDrill._probe_database(
        "postgresql://probe:secret@db.example.test/controlador"
    )

    assert result["system_identifier"] == "123456789"
    assert len(result["security_inventory_sha256"]) == 64
    assert "private-setting-value" not in repr(result)
    connection.fake_cursor.setting_rows = [
        ("worker_role", "controlador", ["application_name=changed-private-setting"])
    ]
    changed_settings_result = PostgresBackupRestoreDrill._probe_database(
        "postgresql://probe:secret@db.example.test/controlador"
    )
    assert (
        changed_settings_result["security_inventory_sha256"]
        != result["security_inventory_sha256"]
    )
    assert "changed-private-setting" not in repr(changed_settings_result)
    connection.fake_cursor.publication_rows = [
        ("trade_publication", "replication_owner", True, True, True, True, False, False, [
            ["public", "market_events", ["symbol", "price"], "symbol IS NOT NULL"]
        ])
    ]
    changed_publication_result = PostgresBackupRestoreDrill._probe_database(
        "postgresql://probe:secret@db.example.test/controlador"
    )
    assert (
        changed_publication_result["security_inventory_sha256"]
        != changed_settings_result["security_inventory_sha256"]
    )
    connection.fake_cursor.subscription_rows = [
        ("controlador", "trade_subscription", "replication_owner", False,
         "trade_slot", "remote_apply", ["trade_publication"], "any", False,
         "t", "d", True, True, True, "0/0", "DIRECT_CONNINFO")
    ]
    changed_subscription_result = PostgresBackupRestoreDrill._probe_database(
        "postgresql://probe:secret@db.example.test/controlador"
    )
    assert (
        changed_subscription_result["security_inventory_sha256"]
        != changed_publication_result["security_inventory_sha256"]
    )
    connection.fake_cursor.subscription_rows = [
        ("controlador", "trade_subscription", "replication_owner", False,
         "trade_slot", "remote_apply", ["trade_publication"], "any", False,
         "p", "d", True, True, True, "0/0", "DIRECT_CONNINFO")
    ]
    changed_stream_mode_result = PostgresBackupRestoreDrill._probe_database(
        "postgresql://probe:secret@db.example.test/controlador"
    )
    assert (
        changed_stream_mode_result["security_inventory_sha256"]
        != changed_subscription_result["security_inventory_sha256"]
    )
    connection.fake_cursor.subscription_relation_rows = [
        ("controlador", "trade_subscription", "public", "market_events", "d")
    ]
    changed_relation_state_result = PostgresBackupRestoreDrill._probe_database(
        "postgresql://probe:secret@db.example.test/controlador"
    )
    assert (
        changed_relation_state_result["security_inventory_sha256"]
        != changed_stream_mode_result["security_inventory_sha256"]
    )
    connection.fake_cursor.replication_slot_rows = [
        ("trade_slot", "pgoutput", "logical", "controlador", False, True)
    ]
    changed_replication_slot_result = PostgresBackupRestoreDrill._probe_database(
        "postgresql://probe:secret@db.example.test/controlador"
    )
    assert (
        changed_replication_slot_result["security_inventory_sha256"]
        != changed_relation_state_result["security_inventory_sha256"]
    )
    assert "subconninfo" not in repr(connection.fake_cursor.queries).lower()
    acl_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_parameter_acl" in query
    )
    assert "pg_largeobject_metadata" in acl_query
    assert "pg_foreign_data_wrapper" in acl_query
    assert "pg_foreign_server" in acl_query
    assert "pg_tablespace" in acl_query
    assert "attacl" in acl_query
    assert "THEN 's' ELSE 'r' END" in acl_query
    assert "acldefault('S'" in acl_query
    assert "acldefault('d'" in acl_query
    default_acl_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_default_acl" in query
    )
    assert "defaclnamespace" in default_acl_query
    extension_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_extension" in query
    )
    assert "extversion" in extension_query
    assert "extconfig" in extension_query
    assert "extcondition" in extension_query
    settings_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_db_role_setting" in query
    )
    assert "setconfig" in settings_query
    publication_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_publication" in query
    )
    assert "puballtables" in publication_query
    assert "pg_publication_tables" in publication_query
    assert "rowfilter" in publication_query
    subscription_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_subscription" in query
    )
    assert "subpublications" in subscription_query
    assert "subslotname" in subscription_query
    assert "subconninfo" not in subscription_query
    assert "subenabled" in subscription_query
    assert "subserver" not in subscription_query
    subscription_relation_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_subscription_rel" in query
    )
    assert "srsubstate" in subscription_relation_query
    assert "srsublsn" not in subscription_relation_query
    slot_query = next(
        query for query in connection.fake_cursor.queries
        if "pg_replication_slots" in query
    )
    assert "slot_name" in slot_query
    assert "slot_type" in slot_query
    assert "two_phase" in slot_query
    assert "restart_lsn" not in slot_query
    assert "active_pid" not in slot_query
    assert "'DIRECT_CONNINFO'" in subscription_query
    placement_query = next(
        query for query in connection.fake_cursor.queries
        if "DATABASE_DEFAULT" in query
    )
    assert "dattablespace" in placement_query
    assert "reltablespace" in placement_query
    assert all("setconfig" not in str(value) for value in result.values())
