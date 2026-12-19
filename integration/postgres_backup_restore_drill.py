from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlsplit


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$")


class PostgresBackupRestoreDrillError(RuntimeError):
    """Raised when a PostgreSQL backup/restore drill cannot be proven."""


def _pgpass_escape(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("PostgreSQL pgpass fields must not contain line breaks")
    return value.replace("\\", "\\\\").replace(":", "\\:")
def _connection_environment(dsn: str, passfile: Path) -> dict[str, str]:
    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("PostgreSQL DSN is required")
    parsed = urlsplit(dsn)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname:
        raise ValueError("backup drill requires a PostgreSQL URI DSN")
    if parsed.query.count("sslmode=") != 1:
        raise ValueError("backup drill DSN must specify sslmode exactly once")
    from urllib.parse import parse_qs
    query = parse_qs(parsed.query, keep_blank_values=True)
    if query.get("sslmode") != ["verify-full"]:
        raise ValueError("backup drill DSN must require sslmode=verify-full")
    database = unquote(parsed.path.lstrip("/"))
    username = unquote(parsed.username or "")
    if not database or not username:
        raise ValueError("backup drill DSN must include database and user")
    host = parsed.hostname
    port = str(parsed.port or 5432)
    password = unquote(parsed.password or "")
    if not password:
        raise ValueError("backup drill DSN must include a password for pg_dump/pg_restore")
    passfile.write_text(
        ":".join(_pgpass_escape(item) for item in (host, port, database, username, password)),
        encoding="utf-8",
    )
    os.chmod(passfile, 0o600)
    env = dict(os.environ)
    env.update({
        "PGHOST": host,
        "PGPORT": port,
        "PGDATABASE": database,
        "PGUSER": username,
        "PGPASSFILE": str(passfile),
        "PGSSLMODE": "verify-full",
    })
    root_cert = query.get("sslrootcert", [None])[0]
    if root_cert:
        env["PGSSLROOTCERT"] = root_cert
    return env


class PostgresBackupRestoreDrill:
    """Create a custom-format pg_dump and actually restore it into an empty isolated DB.

    This operator-invoked drill never drops a database, never uses --clean, never
    restores over the source, and does not sign production durability evidence.
    Off-site upload/retention/KMS verification and external signing are separate.
    """

    def __init__(
        self,
        source_dsn: str,
        restore_dsn: str,
        *,
        backup_directory: str | Path,
        command_runner: Callable[..., Any] = subprocess.run,
        database_probe: Callable[[str], dict[str, Any]] | None = None,
        restore_attestor: Callable[[dict[str, Any]], dict[str, str]] | None = None,
        timeout_seconds: int = 1800,
    ) -> None:
        self.source_dsn = source_dsn
        self.restore_dsn = restore_dsn
        self.backup_directory = Path(backup_directory).expanduser()
        self.command_runner = command_runner
        self.database_probe = database_probe or self._probe_database
        self.restore_attestor = restore_attestor
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 30 <= timeout_seconds <= 7200:
            raise ValueError("backup drill timeout must be between 30 and 7200 seconds")
        self.timeout_seconds = timeout_seconds
        source = urlsplit(source_dsn)
        restore = urlsplit(restore_dsn)
        if unquote(source.path.lstrip("/")) == unquote(restore.path.lstrip("/")):
            raise ValueError("restore target must be a different database from the source")
        if source.scheme not in {"postgres", "postgresql"} or restore.scheme not in {"postgres", "postgresql"}:
            raise ValueError("source and restore DSNs must be PostgreSQL URIs")
        if source.hostname == restore.hostname:
            raise ValueError("restore target must use a different PostgreSQL host for isolated recovery")

    @staticmethod
    def _probe_database(dsn: str) -> dict[str, Any]:
        try:
            import psycopg
        except ImportError as exc:
            raise PostgresBackupRestoreDrillError("psycopg is required for restore validation") from exc
        connection = psycopg.connect(dsn, connect_timeout=10)
        try:
            with connection.cursor() as cursor:
                # A different DNS name is not proof of a different PostgreSQL
                # cluster. Bind restore evidence to PostgreSQL's cluster-wide
                # system_identifier; missing privilege/data must fail closed.
                cursor.execute(
                    "SELECT system_identifier::text FROM pg_catalog.pg_control_system()"
                )
                identity_row = cursor.fetchone()
                system_identifier = identity_row[0] if identity_row else None
                if (
                    not isinstance(system_identifier, (str, int))
                    or isinstance(system_identifier, bool)
                    or not str(system_identifier).isdigit()
                    or int(system_identifier) <= 0
                ):
                    raise PostgresBackupRestoreDrillError(
                        "PostgreSQL cluster system identifier is unavailable or invalid"
                    )
                cursor.execute("""
                    SELECT n.nspname, c.relname
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                      AND n.nspname NOT LIKE 'pg_toast%%'
                      AND c.relkind IN ('r', 'p')
                      AND NOT EXISTS (
                          SELECT 1 FROM pg_catalog.pg_inherits i WHERE i.inhrelid = c.oid
                      )
                    ORDER BY n.nspname, c.relname
                """)
                tables = cursor.fetchall()
                cursor.execute("""
                    SELECT count(*)
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                      AND n.nspname NOT LIKE 'pg_toast%%'
                      AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                """)
                relation_count = int(cursor.fetchone()[0])
                cursor.execute("""
                    SELECT
                        (SELECT count(*) FROM pg_catalog.pg_proc p
                         JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                         WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                           AND n.nspname NOT LIKE 'pg_%%')
                        +
                        (SELECT count(*) FROM pg_catalog.pg_type t
                         JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
                         WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                           AND n.nspname NOT LIKE 'pg_%%'
                           AND t.typtype IN ('e', 'd', 'c', 'r', 'm'))
                        +
                        (SELECT count(*) FROM pg_catalog.pg_namespace n
                         WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'public')
                           AND n.nspname NOT LIKE 'pg_%%')
                """)
                auxiliary_count = int(cursor.fetchone()[0])
                object_count = relation_count + auxiliary_count
                # Security-sensitive schema state must match after restore:
                # RLS enable/force flags and every policy definition, role binding,
                # command, permissive mode, USING and WITH CHECK expression.
                cursor.execute("""
                    SELECT n.nspname, c.relname, c.relrowsecurity, c.relforcerowsecurity
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                      AND n.nspname NOT LIKE 'pg_toast%%'
                      AND c.relkind IN ('r', 'p')
                    ORDER BY n.nspname, c.relname
                """)
                rls_tables = [
                    [schema_name, table_name, bool(rls_enabled), bool(rls_forced)]
                    for schema_name, table_name, rls_enabled, rls_forced in cursor.fetchall()
                ]
                cursor.execute("""
                    SELECT n.nspname, c.relname, p.polname, p.polcmd,
                           p.polpermissive,
                           ARRAY(
                               SELECT CASE
                                   WHEN role_entry.role_oid = 0 THEN 'PUBLIC'
                                   ELSE r.rolname
                               END
                               FROM unnest(p.polroles) AS role_entry(role_oid)
                               LEFT JOIN pg_catalog.pg_roles r ON r.oid = role_entry.role_oid
                               ORDER BY 1
                           ),
                           pg_catalog.pg_get_expr(p.polqual, p.polrelid),
                           pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid)
                    FROM pg_catalog.pg_policy p
                    JOIN pg_catalog.pg_class c ON c.oid = p.polrelid
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                      AND n.nspname NOT LIKE 'pg_toast%%'
                    ORDER BY n.nspname, c.relname, p.polname
                """)
                policies = [
                    [
                        schema_name, table_name, policy_name, command,
                        bool(permissive), list(roles or []), using_expression,
                        check_expression,
                    ]
                    for (
                        schema_name, table_name, policy_name, command,
                        permissive, roles, using_expression, check_expression,
                    ) in cursor.fetchall()
                ]
                # Cluster-global application roles are not included by pg_dump.
                # Require the pre-provisioned controlador_* role contract and
                # membership graph to match on the isolated restore cluster.
                cursor.execute("""
                    SELECT rolname, rolcanlogin, rolsuper, rolinherit,
                           rolcreaterole, rolcreatedb, rolreplication,
                           rolbypassrls, rolconnlimit, rolvaliduntil::text
                    FROM pg_catalog.pg_roles
                    WHERE left(rolname, 12) = 'controlador_'
                    ORDER BY rolname
                """)
                application_roles = [
                    [
                        name, bool(can_login), bool(is_superuser), bool(inherit),
                        bool(create_role), bool(create_db), bool(replication),
                        bool(bypass_rls), int(connection_limit), valid_until,
                    ]
                    for (
                        name, can_login, is_superuser, inherit, create_role,
                        create_db, replication, bypass_rls, connection_limit,
                        valid_until,
                    ) in cursor.fetchall()
                ]
                cursor.execute("""
                    SELECT granted.rolname, member.rolname,
                           membership.admin_option,
                           membership.inherit_option,
                           membership.set_option
                    FROM pg_catalog.pg_auth_members membership
                    JOIN pg_catalog.pg_roles granted ON granted.oid = membership.roleid
                    JOIN pg_catalog.pg_roles member ON member.oid = membership.member
                    WHERE left(granted.rolname, 12) = 'controlador_'
                       OR left(member.rolname, 12) = 'controlador_'
                    ORDER BY granted.rolname, member.rolname
                """)
                application_role_memberships = [
                    [granted, member, bool(admin), bool(inherit), bool(set_role)]
                    for granted, member, admin, inherit, set_role in cursor.fetchall()
                ]
                # Extensions are database-local prerequisites. Include the
                # installed version, target schema, owner and configured-data
                # relation identities/filters; never persist catalog OIDs.
                cursor.execute("""
                    SELECT extension_entry.extname, extension_entry.extversion,
                           namespace.nspname, owner_role.rolname,
                           extension_entry.extrelocatable,
                           COALESCE(
                               array_agg(
                                   format('%I.%I', data_namespace.nspname, data_relation.relname)
                                   ORDER BY config.ordinality
                               ) FILTER (WHERE config.relation_oid IS NOT NULL),
                               ARRAY[]::text[]
                           ),
                           COALESCE(extension_entry.extcondition, ARRAY[]::text[])
                    FROM pg_catalog.pg_extension extension_entry
                    JOIN pg_catalog.pg_namespace namespace
                      ON namespace.oid = extension_entry.extnamespace
                    JOIN pg_catalog.pg_roles owner_role
                      ON owner_role.oid = extension_entry.extowner
                    LEFT JOIN LATERAL unnest(extension_entry.extconfig)
                      WITH ORDINALITY AS config(relation_oid, ordinality) ON true
                    LEFT JOIN pg_catalog.pg_class data_relation
                      ON data_relation.oid = config.relation_oid
                    LEFT JOIN pg_catalog.pg_namespace data_namespace
                      ON data_namespace.oid = data_relation.relnamespace
                    GROUP BY extension_entry.extname, extension_entry.extversion,
                             namespace.nspname, owner_role.rolname,
                             extension_entry.extrelocatable, extension_entry.extcondition
                    ORDER BY extension_entry.extname
                """)
                extensions = [
                    [
                        name, version, schema_name, owner, bool(relocatable),
                        list(config_tables or []), list(config_conditions or []),
                    ]
                    for name, version, schema_name, owner, relocatable,
                        config_tables, config_conditions in cursor.fetchall()
                ]
                # Role/database GUC settings may contain credentials or other
                # secrets. Hash the complete normalized rows; never put values
                # in the report, logs, or KMS receipt.
                cursor.execute("""
                    SELECT CASE WHEN setting_entry.setrole = 0 THEN 'ALL_ROLES'
                                ELSE role_entry.rolname END,
                           CASE WHEN setting_entry.setdatabase = 0 THEN 'ALL_DATABASES'
                                ELSE db_entry.datname END,
                           setting_entry.setconfig
                    FROM pg_catalog.pg_db_role_setting setting_entry
                    LEFT JOIN pg_catalog.pg_roles role_entry ON role_entry.oid = setting_entry.setrole
                    LEFT JOIN pg_catalog.pg_database db_entry ON db_entry.oid = setting_entry.setdatabase
                    ORDER BY role_entry.rolname NULLS FIRST, db_entry.datname NULLS FIRST,
                             setting_entry.setconfig
                """)
                role_setting_rows = [
                    [role_name, database_name, list(config or [])]
                    for role_name, database_name, config in cursor.fetchall()
                ]
                role_settings_sha256 = hashlib.sha256(
                    json.dumps(
                        role_setting_rows, ensure_ascii=False,
                        separators=(",", ":"), allow_nan=False,
                    ).encode("utf-8")
                ).hexdigest()
                # Tablespace placement can differ while object ACLs still match.
                # Record the effective placement by stable tablespace name.
                cursor.execute("""
                    SELECT 'DATABASE_DEFAULT', db_entry.datname,
                           tablespace.spcname
                    FROM pg_catalog.pg_database db_entry
                    LEFT JOIN pg_catalog.pg_tablespace tablespace
                      ON tablespace.oid = db_entry.dattablespace
                    WHERE db_entry.datname = current_database()
                    UNION ALL
                    SELECT 'RELATION', namespace.nspname || '.' || relation_entry.relname,
                           CASE WHEN relation_entry.reltablespace = 0 THEN database_tablespace.spcname
                                ELSE explicit_tablespace.spcname END
                    FROM pg_catalog.pg_class relation_entry
                    JOIN pg_catalog.pg_namespace namespace ON namespace.oid = relation_entry.relnamespace
                    JOIN pg_catalog.pg_database db_entry ON db_entry.datname = current_database()
                    LEFT JOIN pg_catalog.pg_tablespace database_tablespace
                      ON database_tablespace.oid = db_entry.dattablespace
                    LEFT JOIN pg_catalog.pg_tablespace explicit_tablespace
                      ON explicit_tablespace.oid = relation_entry.reltablespace
                    WHERE namespace.nspname NOT IN ('pg_catalog', 'information_schema')
                      AND namespace.nspname NOT LIKE 'pg_toast%%'
                      AND relation_entry.relkind IN ('r', 'p', 'i', 'I', 'm', 'S')
                    ORDER BY 1, 2
                """)
                tablespace_placements = [
                    [kind, identity, tablespace]
                    for kind, identity, tablespace in cursor.fetchall()
                ]
                # Logical replication definitions are part of recovery
                # topology. Never select pg_subscription.subconninfo: it can
                # contain plaintext credentials. Capture only safe metadata.
                cursor.execute("""
                    SELECT publication.pubname, owner_role.rolname,
                           publication.puballtables, publication.pubinsert,
                           publication.pubupdate, publication.pubdelete,
                           publication.pubtruncate, publication.pubviaroot,
                           COALESCE(
                               (
                                   SELECT jsonb_agg(
                                       jsonb_build_array(
                                           publication_table.schemaname,
                                           publication_table.tablename,
                                           publication_table.attnames,
                                           publication_table.rowfilter
                                       )
                                       ORDER BY publication_table.schemaname,
                                                publication_table.tablename
                                   )
                                   FROM pg_catalog.pg_publication_tables publication_table
                                   WHERE publication_table.pubname = publication.pubname
                               ),
                               '[]'::jsonb
                           )
                    FROM pg_catalog.pg_publication publication
                    JOIN pg_catalog.pg_roles owner_role
                      ON owner_role.oid = publication.pubowner
                    ORDER BY publication.pubname
                """)
                publications = [
                    [
                        name, owner, bool(all_tables), bool(insert_enabled),
                        bool(update_enabled), bool(delete_enabled),
                        bool(truncate_enabled), bool(via_root),
                        table_config if table_config is not None else [],
                    ]
                    for name, owner, all_tables, insert_enabled, update_enabled,
                        delete_enabled, truncate_enabled, via_root, table_config
                    in cursor.fetchall()
                ]
                cursor.execute("""
                    SELECT database.datname, subscription.subname,
                           owner_role.rolname, subscription.subenabled,
                           subscription.subslotname, subscription.subsynccommit,
                           subscription.subpublications, subscription.suborigin,
                           subscription.subbinary, subscription.substream,
                           subscription.subtwophasestate, subscription.subdisableonerr,
                           subscription.subpasswordrequired, subscription.subrunasowner,
                           subscription.subskiplsn::text,
                           'DIRECT_CONNINFO'
                    FROM pg_catalog.pg_subscription subscription
                    JOIN pg_catalog.pg_database database
                      ON database.oid = subscription.subdbid
                    JOIN pg_catalog.pg_roles owner_role
                      ON owner_role.oid = subscription.subowner
                    ORDER BY database.datname, subscription.subname
                """)
                subscriptions = [
                    [
                        database_name, name, owner, bool(enabled), slot_name,
                        sync_commit, list(publication_names or []), origin,
                        bool(binary), str(stream), two_phase_state, bool(disable_on_error),
                        bool(password_required), bool(run_as_owner), skip_lsn,
                        connection_mode,
                    ]
                    for database_name, name, owner, enabled, slot_name,
                        sync_commit, publication_names, origin, binary, stream,
                        two_phase_state, disable_on_error, password_required,
                        run_as_owner, skip_lsn, connection_mode in cursor.fetchall()
                ]
                cursor.execute("""
                    SELECT database.datname, subscription.subname,
                           namespace.nspname, relation.relname,
                           subscription_relation.srsubstate
                    FROM pg_catalog.pg_subscription_rel subscription_relation
                    JOIN pg_catalog.pg_subscription subscription
                      ON subscription.oid = subscription_relation.srsubid
                    JOIN pg_catalog.pg_database database
                      ON database.oid = subscription.subdbid
                    JOIN pg_catalog.pg_class relation
                      ON relation.oid = subscription_relation.srrelid
                    JOIN pg_catalog.pg_namespace namespace
                      ON namespace.oid = relation.relnamespace
                    ORDER BY database.datname, subscription.subname,
                             namespace.nspname, relation.relname
                """)
                subscription_relations = [
                    [database_name, subscription_name, schema_name, relation_name, state]
                    for database_name, subscription_name, schema_name, relation_name, state
                    in cursor.fetchall()
                ]
                cursor.execute("""
                    SELECT slot.slot_name, slot.plugin, slot.slot_type,
                           database.datname, slot.temporary, slot.two_phase
                    FROM pg_catalog.pg_replication_slots slot
                    LEFT JOIN pg_catalog.pg_database database
                      ON database.oid = slot.datoid
                    ORDER BY slot.slot_name
                """)
                replication_slots = [
                    [name, plugin, slot_type, database_name, bool(temporary), bool(two_phase)]
                    for name, plugin, slot_type, database_name, temporary, two_phase
                    in cursor.fetchall()
                ]
                # Slot identity/configuration is stable recovery metadata.
                # Active PID, xmin and WAL LSN positions are intentionally
                # excluded because they are volatile and require separate
                # continuity/retention validation.
                # Keep relation synchronization state, but not its moving LSN:
                # the state code is the recovery-relevant readiness signal.
                # Replication slot state, physical standbys, WAL/archive
                # configuration and upstream credentials remain external
                # recovery prerequisites; this database-local fingerprint
                # must not claim to reconstruct them.
                # Ownership and object ACLs are database-local, while role
                # membership is cluster-global. Fingerprint normalized names,
                # never OIDs, and include default privileges without exporting
                # password verifiers; role settings are fingerprinted separately as a digest without disclosing their values.
                cursor.execute("""
                    SELECT object_kind, object_identity, owner_name,
                           grantee_name, grantor_name, privilege_type,
                           is_grantable
                    FROM (
                        SELECT 'DATABASE'::text AS object_kind,
                               db_entry.datname::text AS object_identity,
                               owner_role.rolname::text AS owner_name,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC'
                                    ELSE grantee_role.rolname END::text AS grantee_name,
                               grantor_role.rolname::text AS grantor_name,
                               acl.privilege_type::text AS privilege_type,
                               acl.is_grantable
                        FROM pg_catalog.pg_database db_entry
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = db_entry.datdba
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(db_entry.datacl, acldefault('d', db_entry.datdba))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        WHERE db_entry.datname = current_database()
                        UNION ALL
                        SELECT 'SCHEMA'::text AS object_kind,
                               n.nspname::text AS object_identity,
                               owner_role.rolname::text AS owner_name,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC'
                                    ELSE grantee_role.rolname END::text AS grantee_name,
                               grantor_role.rolname::text AS grantor_name,
                               acl.privilege_type::text AS privilege_type,
                               acl.is_grantable
                        FROM pg_catalog.pg_namespace n
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = n.nspowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(n.nspacl, acldefault('n', n.nspowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                          AND n.nspname NOT LIKE 'pg_toast%%'
                        UNION ALL
                        SELECT CASE WHEN c.relkind = 'S' THEN 'SEQUENCE' ELSE 'RELATION' END,
                               n.nspname || '.' || c.relname,
                               owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname,
                               acl.privilege_type,
                               acl.is_grantable
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = c.relowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(c.relacl, acldefault(
                                CASE WHEN c.relkind = 'S' THEN 's' ELSE 'r' END,
                                c.relowner
                            ))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                          AND n.nspname NOT LIKE 'pg_toast%%'
                          AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                        UNION ALL
                        SELECT 'COLUMN',
                               n.nspname || '.' || c.relname || '.' || a.attname,
                               owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname,
                               acl.privilege_type,
                               acl.is_grantable
                        FROM pg_catalog.pg_attribute a
                        JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = c.relowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(a.attacl, acldefault('c', c.relowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        WHERE a.attnum > 0
                          AND NOT a.attisdropped
                          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                          AND n.nspname NOT LIKE 'pg_toast%%'
                        UNION ALL
                        SELECT 'PARAMETER', parameter.parname, 'SYSTEM',
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname, acl.privilege_type, acl.is_grantable
                        FROM pg_catalog.pg_parameter_acl parameter
                        CROSS JOIN LATERAL aclexplode(parameter.paracl) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        UNION ALL
                        SELECT 'ROUTINE',
                               n.nspname || '.' || p.proname || '(' ||
                                   pg_catalog.pg_get_function_identity_arguments(p.oid) || ')',
                               owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname,
                               acl.privilege_type,
                               acl.is_grantable
                        FROM pg_catalog.pg_proc p
                        JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = p.proowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(p.proacl, acldefault('f', p.proowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                          AND n.nspname NOT LIKE 'pg_%%'
                        UNION ALL
                        SELECT 'TYPE',
                               n.nspname || '.' || t.typname,
                               owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname,
                               acl.privilege_type,
                               acl.is_grantable
                        FROM pg_catalog.pg_type t
                        JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = t.typowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(t.typacl, acldefault('T', t.typowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
                          AND n.nspname NOT LIKE 'pg_%%'
                          AND t.typtype IN ('e', 'd', 'c', 'r', 'm')
                        UNION ALL
                        SELECT 'LANGUAGE', lang_entry.lanname, owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname, acl.privilege_type, acl.is_grantable
                        FROM pg_catalog.pg_language lang_entry
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = lang_entry.lanowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(lang_entry.lanacl, acldefault('l', lang_entry.lanowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        UNION ALL
                        SELECT 'FOREIGN_DATA_WRAPPER', fdw_entry.fdwname, owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname, acl.privilege_type, acl.is_grantable
                        FROM pg_catalog.pg_foreign_data_wrapper fdw_entry
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = fdw_entry.fdwowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(fdw_entry.fdwacl, acldefault('F', fdw_entry.fdwowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        UNION ALL
                        SELECT 'FOREIGN_SERVER', foreign_server_entry.srvname, owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname, acl.privilege_type, acl.is_grantable
                        FROM pg_catalog.pg_foreign_server foreign_server_entry
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = foreign_server_entry.srvowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(foreign_server_entry.srvacl, acldefault('S', foreign_server_entry.srvowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        UNION ALL
                        SELECT 'LARGE_OBJECT', lo_entry.oid::text, owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname, acl.privilege_type, acl.is_grantable
                        FROM pg_catalog.pg_largeobject_metadata lo_entry
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = lo_entry.lomowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(lo_entry.lomacl, acldefault('L', lo_entry.lomowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                        UNION ALL
                        SELECT 'TABLESPACE', ts_entry.spcname, owner_role.rolname,
                               CASE WHEN acl.grantee = 0 THEN 'PUBLIC' ELSE grantee_role.rolname END,
                               grantor_role.rolname, acl.privilege_type, acl.is_grantable
                        FROM pg_catalog.pg_tablespace ts_entry
                        JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = ts_entry.spcowner
                        CROSS JOIN LATERAL aclexplode(
                            COALESCE(ts_entry.spcacl, acldefault('t', ts_entry.spcowner))
                        ) acl
                        LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                        LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                    ) privilege_rows
                    ORDER BY object_kind, object_identity, grantee_name,
                             grantor_name, privilege_type, is_grantable
                """)
                object_privileges = [
                    [
                        kind, identity, owner, grantee, grantor,
                        privilege, bool(grantable),
                    ]
                    for kind, identity, owner, grantee, grantor, privilege, grantable
                    in cursor.fetchall()
                ]
                cursor.execute("""
                    SELECT owner_role.rolname, namespace.nspname,
                           defaults.defaclobjtype,
                           CASE WHEN acl.grantee = 0 THEN 'PUBLIC'
                                ELSE grantee_role.rolname END,
                           grantor_role.rolname,
                           acl.privilege_type, acl.is_grantable
                    FROM pg_catalog.pg_default_acl defaults
                    JOIN pg_catalog.pg_roles owner_role ON owner_role.oid = defaults.defaclrole
                    LEFT JOIN pg_catalog.pg_namespace namespace ON namespace.oid = defaults.defaclnamespace
                    CROSS JOIN LATERAL aclexplode(defaults.defaclacl) acl
                    LEFT JOIN pg_catalog.pg_roles grantee_role ON grantee_role.oid = acl.grantee
                    LEFT JOIN pg_catalog.pg_roles grantor_role ON grantor_role.oid = acl.grantor
                    ORDER BY owner_role.rolname, namespace.nspname,
                             defaults.defaclobjtype, grantee_role.rolname,
                             grantor_role.rolname, acl.privilege_type,
                             acl.is_grantable
                """)
                default_privileges = [
                    [
                        owner, schema_name, object_type, grantee, grantor,
                        privilege, bool(grantable),
                    ]
                    for owner, schema_name, object_type, grantee, grantor,
                        privilege, grantable in cursor.fetchall()
                ]
                total_rows = 0
                for schema_name, table_name in tables:
                    from psycopg import sql
                    cursor.execute(
                        sql.SQL("SELECT count(*) FROM {}.{}").format(
                            sql.Identifier(schema_name), sql.Identifier(table_name)
                        )
                    )
                    total_rows += int(cursor.fetchone()[0])
            inventory = [f"{schema_name}.{table_name}" for schema_name, table_name in tables]
            inventory_sha256 = hashlib.sha256(
                json.dumps(inventory, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            security_inventory_sha256 = hashlib.sha256(
                json.dumps(
                    {
                        "rls_tables": rls_tables,
                        "policies": policies,
                        "application_roles": application_roles,
                        "application_role_memberships": application_role_memberships,
                        "object_privileges": object_privileges,
                        "default_privileges": default_privileges,
                        "extensions": extensions,
                        "role_settings_sha256": role_settings_sha256,
                        "tablespace_placements": tablespace_placements,
                        "logical_publications": publications,
                        "logical_subscriptions": subscriptions,
                        "logical_subscription_relations": subscription_relations,
                        "replication_slots": replication_slots,
                    },
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest()
            return {
                "system_identifier": str(system_identifier),
                "security_inventory_sha256": security_inventory_sha256,
                "table_count": len(tables),
                "object_count": object_count,
                "row_count": total_rows,
                "inventory_sha256": inventory_sha256,
            }
        finally:
            connection.close()

    def _run(self, command: list[str], env: dict[str, str]) -> None:
        try:
            result = self.command_runner(
                command,
                env=env,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except FileNotFoundError as exc:
            raise PostgresBackupRestoreDrillError("pg_dump/pg_restore binary is unavailable") from exc
        except subprocess.TimeoutExpired as exc:
            raise PostgresBackupRestoreDrillError("PostgreSQL backup/restore drill timed out") from exc
        if getattr(result, "returncode", 1) != 0:
            # Do not propagate raw stderr; client tools may echo connection details.
            raise PostgresBackupRestoreDrillError(
                f"PostgreSQL backup/restore command failed with exit code {getattr(result, 'returncode', 'unknown')}"
            )

    def run(self, *, backup_id: str | None = None) -> dict[str, Any]:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        selected_id = backup_id or stamp
        if not isinstance(selected_id, str) or not _SAFE_ID.fullmatch(selected_id):
            raise ValueError("backup_id must be a safe 1-63 character identifier")
        if self.backup_directory.is_symlink():
            raise PostgresBackupRestoreDrillError("backup directory must not be a symlink")
        self.backup_directory.mkdir(parents=True, exist_ok=True)
        if self.backup_directory.is_symlink():
            raise PostgresBackupRestoreDrillError("backup directory must not be a symlink")
        self.backup_directory = self.backup_directory.resolve()
        os.chmod(self.backup_directory, 0o700)
        archive = self.backup_directory / f"postgres-{selected_id}.dump"
        if archive.exists() or archive.is_symlink():
            raise FileExistsError("backup artifact already exists; refusing to overwrite")

        with tempfile.TemporaryDirectory(prefix="controlador-pg-drill-") as secrets_dir:
            source_passfile = Path(secrets_dir) / "source.pgpass"
            restore_passfile = Path(secrets_dir) / "restore.pgpass"
            source_env = _connection_environment(self.source_dsn, source_passfile)
            restore_env = _connection_environment(self.restore_dsn, restore_passfile)
            source_state = self.database_probe(self.source_dsn)
            if not isinstance(source_state, dict) or source_state.get("table_count", 0) <= 0:
                raise PostgresBackupRestoreDrillError("source database has no user tables to protect")
            target_state = self.database_probe(self.restore_dsn)
            if (
                not isinstance(target_state, dict)
                or target_state.get("table_count") != 0
                or target_state.get("object_count") != 0
            ):
                raise PostgresBackupRestoreDrillError("restore target database is not empty")

            def require_system_identifier(state: Any, label: str) -> str:
                value = state.get("system_identifier") if isinstance(state, dict) else None
                if (
                    isinstance(value, bool)
                    or not isinstance(value, (str, int))
                    or not str(value).isdigit()
                    or int(value) <= 0
                ):
                    raise PostgresBackupRestoreDrillError(
                        f"{label} PostgreSQL cluster system identifier is unavailable or invalid"
                    )
                return str(int(value))

            source_system_identifier = require_system_identifier(source_state, "source")
            restore_system_identifier = require_system_identifier(target_state, "restore target")

            def require_security_inventory(state: Any, label: str) -> str:
                value = state.get("security_inventory_sha256") if isinstance(state, dict) else None
                if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                    raise PostgresBackupRestoreDrillError(
                        f"{label} RLS and security-policy inventory evidence is unavailable or invalid"
                    )
                return value

            source_security_inventory = require_security_inventory(source_state, "source")
            if source_system_identifier == restore_system_identifier:
                raise PostgresBackupRestoreDrillError(
                    "restore target resolves to the source PostgreSQL cluster; independent restore is not proven"
                )
            self._run(
                ["pg_dump", "--format=custom", "--no-owner", "--no-acl", "--file", str(archive)],
                source_env,
            )
            if archive.is_symlink() or not archive.is_file() or archive.stat().st_size <= 0:
                raise PostgresBackupRestoreDrillError("pg_dump did not produce a regular non-empty archive")
            os.chmod(archive, 0o600)
            digest = hashlib.sha256()
            with archive.open("rb") as backup_file:
                while chunk := backup_file.read(8 * 1024 * 1024):
                    digest.update(chunk)
            source_state_after_dump = self.database_probe(self.source_dsn)
            if (
                not isinstance(source_state_after_dump, dict)
                or source_state_after_dump.get("table_count") != source_state.get("table_count")
                or source_state_after_dump.get("row_count") != source_state.get("row_count")
                or source_state_after_dump.get("object_count") != source_state.get("object_count")
                or source_state_after_dump.get("inventory_sha256") != source_state.get("inventory_sha256")
                or require_security_inventory(source_state_after_dump, "source after dump") != source_security_inventory
                or require_system_identifier(source_state_after_dump, "source after dump")
                != source_system_identifier
            ):
                raise PostgresBackupRestoreDrillError(
                    "source database changed during backup; refusing an unverified restore comparison"
                )
            self._run(
                [
                    "pg_restore", "--exit-on-error", "--single-transaction",
                    "--no-owner", "--no-acl", "--dbname", unquote(urlsplit(self.restore_dsn).path.lstrip("/")),
                    str(archive),
                ],
                restore_env,
            )
            restored_state = self.database_probe(self.restore_dsn)
            if (
                not isinstance(restored_state, dict)
                or restored_state.get("table_count", 0) != source_state.get("table_count")
                or restored_state.get("row_count", -1) != source_state.get("row_count")
                or restored_state.get("object_count") != source_state.get("object_count")
                or restored_state.get("inventory_sha256") != source_state.get("inventory_sha256")
                or require_security_inventory(restored_state, "restored database") != source_security_inventory
                or require_system_identifier(restored_state, "restored database")
                != restore_system_identifier
            ):
                raise PostgresBackupRestoreDrillError("restored database table, row-count, RLS, or security-policy inventory does not match source")
            restore_completed_at = datetime.now(timezone.utc).isoformat()
            report = {
                "status": "RESTORE_DRILL_PASSED",
                "restore_completed_at": restore_completed_at,
                "provider": "POSTGRESQL",
                "source_host": urlsplit(self.source_dsn).hostname,
                "source_system_identifier": source_system_identifier,
                "restore_system_identifier": restore_system_identifier,
                "source_database": unquote(urlsplit(self.source_dsn).path.lstrip("/")),
                "backup_file": str(archive),
                "backup_id": selected_id,
                "backup_size": archive.stat().st_size,
                "backup_sha256": digest.hexdigest(),
                "source_table_count": source_state["table_count"],
                "source_row_count": source_state["row_count"],
                "restored_table_count": restored_state["table_count"],
                "restored_row_count": restored_state["row_count"],
                "source_inventory_sha256": source_state["inventory_sha256"],
                "restored_inventory_sha256": restored_state["inventory_sha256"],
                "source_security_inventory_sha256": source_security_inventory,
                "restored_security_inventory_sha256": require_security_inventory(restored_state, "restored database"),
                "restore_target_database": unquote(urlsplit(self.restore_dsn).path.lstrip("/")),
                "restore_target_host": urlsplit(self.restore_dsn).hostname,
                "restore_target_isolated": True,
                "offsite_verified": False,
                "kms_encryption_verified": False,
                "production_durable_claim_trusted": False,
                "execution_authorized": False,
            }
            if self.restore_attestor is not None:
                report["attestation"] = self.restore_attestor(report)
            return report
