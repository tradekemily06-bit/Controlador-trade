from __future__ import annotations

from typing import Any, Callable


SCHEMA = "backup_control"
OWNER_ROLE = "controlador_backup_scheduler_owner"
GROUP_ROLES = (
    "controlador_backup_worker",
    "controlador_backup_schedule_admin",
    "controlador_backup_attestation_verifier",
)
TABLES = ("backup_policy", "backup_runs", "backup_schedule_audit", "backup_schedules", "schema_migrations")
TABLE_COLUMNS = {
    "backup_schedules": {
        "schedule_id": ("uuid", "NO"),
        "enabled": ("bool", "NO"),
        "schedule_kind": ("text", "NO"),
        "interval_seconds": ("int8", "NO"),
        "next_run_at": ("timestamptz", "NO"),
        "last_materialized_at": ("timestamptz", "YES"),
        "policy_version": ("text", "NO"),
        "created_at": ("timestamptz", "NO"),
        "updated_at": ("timestamptz", "NO"),
        "created_by": ("text", "NO"),
    },
    "backup_schedule_audit": {
        "audit_id": ("uuid", "NO"),
        "schedule_id": ("uuid", "NO"),
        "action": ("text", "NO"),
        "enabled": ("bool", "NO"),
        "interval_seconds": ("int8", "NO"),
        "policy_version": ("text", "NO"),
        "changed_at": ("timestamptz", "NO"),
        "changed_by": ("text", "NO"),
    },
    "backup_policy": {
        "singleton": ("bool", "NO"),
        "max_materialize_batch": ("int4", "NO"),
        "max_catchup_occurrences": ("int4", "NO"),
        "max_schedule_interval_seconds": ("int8", "NO"),
        "lease_duration_seconds": ("int8", "NO"),
        "max_attempts": ("int4", "NO"),
        "retry_base_seconds": ("int8", "NO"),
        "retry_max_seconds": ("int8", "NO"),
        "retryable_error_codes": ("_text", "NO"),
        "updated_at": ("timestamptz", "NO"),
        "updated_by": ("text", "NO"),
    },
    "schema_migrations": {
        "version": ("int4", "NO"),
        "name": ("text", "NO"),
        "checksum": ("text", "NO"),
        "applied_at": ("timestamptz", "NO"),
    },
    "backup_runs": {
        "run_id": ("uuid", "NO"),
        "schedule_id": ("uuid", "NO"),
        "scheduled_for": ("timestamptz", "NO"),
        "status": ("text", "NO"),
        "attempt_count": ("int4", "NO"),
        "available_at": ("timestamptz", "NO"),
        "lease_owner": ("text", "YES"),
        "lease_token_hash": ("bytea", "YES"),
        "lease_expires_at": ("timestamptz", "YES"),
        "fencing_token": ("int8", "NO"),
        "created_at": ("timestamptz", "NO"),
        "started_at": ("timestamptz", "YES"),
        "finished_at": ("timestamptz", "YES"),
        "error_code": ("text", "YES"),
        "artifact_sha256": ("text", "YES"),
        "object_ref": ("text", "YES"),
        "object_version": ("text", "YES"),
        "restore_verified_at": ("timestamptz", "YES"),
        "restore_evidence_sha256": ("text", "YES"),
        "attestation_ref": ("text", "YES"),
        "attestation_object_version": ("text", "YES"),
    },
}
REQUIRED_INDEXES = {
    "backup_schedules_due_idx",
    "backup_runs_available_idx",
    "backup_runs_expired_lease_idx",
    "backup_schedule_audit_schedule_idx",
}


class PostgresBackupControlSchemaVerificationError(RuntimeError):
    """Raised when the global backup-control schema differs from its contract."""


class PostgresBackupControlSchemaVerifier:
    """Read-only verifier for the version-4 global backup-control schema."""

    def __init__(self, connection_factory: Callable[[], Any]) -> None:
        if not callable(connection_factory):
            raise TypeError("connection_factory must be callable")
        self._connection_factory = connection_factory

    def verify(self) -> dict[str, Any]:
        factory = self._connection_factory
        if getattr(factory, "shared_database", False) is not True:
            raise PostgresBackupControlSchemaVerificationError(
                "shared PostgreSQL provider attestation is required"
            )
        if getattr(factory, "backup_control_schema_verification_allowed", False) is not True:
            raise PostgresBackupControlSchemaVerificationError(
                "backup-control schema verification authority is required"
            )

        connection = factory()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(
                """
                SELECT owner.rolname,
                       EXISTS (
                           SELECT 1
                           FROM aclexplode(COALESCE(nsp.nspacl, acldefault('n', nsp.nspowner))) acl
                           WHERE acl.grantee = 0
                             AND acl.privilege_type IN ('USAGE', 'CREATE')
                       )
                FROM pg_namespace AS nsp
                JOIN pg_roles AS owner ON owner.oid = nsp.nspowner
                WHERE nsp.nspname = %s
                """,
                (SCHEMA,),
            )
            schema_row = cursor.fetchone()
            if not schema_row or schema_row[0] != OWNER_ROLE or schema_row[1]:
                raise PostgresBackupControlSchemaVerificationError(
                    "backup_control schema owner or PUBLIC privileges violate the contract"
                )

            cursor.execute(
                """
                SELECT COALESCE(grantee.rolname, 'PUBLIC'), acl.privilege_type
                FROM pg_namespace AS nsp
                CROSS JOIN LATERAL aclexplode(
                    COALESCE(nsp.nspacl, acldefault('n', nsp.nspowner))
                ) AS acl
                LEFT JOIN pg_roles AS grantee ON grantee.oid = acl.grantee
                WHERE nsp.nspname = %s AND acl.grantee <> nsp.nspowner
                ORDER BY 1, 2
                """,
                (SCHEMA,),
            )
            schema_grants = cursor.fetchall()
            expected_schema_grants = sorted(
                (role_name, "USAGE") for role_name in GROUP_ROLES
            )
            if schema_grants != expected_schema_grants:
                raise PostgresBackupControlSchemaVerificationError(
                    "backup_control schema grants are not restricted to the three dedicated roles"
                )

            cursor.execute(
                """
                SELECT c.relname, owner.rolname
                FROM pg_class AS c
                JOIN pg_namespace AS nsp ON nsp.oid = c.relnamespace
                JOIN pg_roles AS owner ON owner.oid = c.relowner
                WHERE nsp.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                ORDER BY c.relname
                """,
                (SCHEMA,),
            )
            table_rows = cursor.fetchall()
            if table_rows != [(name, OWNER_ROLE) for name in TABLES]:
                raise PostgresBackupControlSchemaVerificationError(
                    "backup_control object set or table ownership differs from the version-1 contract"
                )

            cursor.execute(
                """
                SELECT c.relname, a.attname, t.typname,
                       CASE WHEN a.attnotnull THEN 'NO' ELSE 'YES' END
                FROM pg_class AS c
                JOIN pg_namespace AS nsp ON nsp.oid = c.relnamespace
                JOIN pg_attribute AS a ON a.attrelid = c.oid
                JOIN pg_type AS t ON t.oid = a.atttypid
                WHERE nsp.nspname = %s
                  AND c.relkind IN ('r', 'p')
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                ORDER BY c.relname, a.attname
                """,
                (SCHEMA,),
            )
            actual_columns: dict[str, dict[str, tuple[str, str]]] = {}
            for table_name, column_name, udt_name, is_nullable in cursor.fetchall():
                actual_columns.setdefault(str(table_name), {})[str(column_name)] = (
                    str(udt_name),
                    str(is_nullable),
                )
            if actual_columns != TABLE_COLUMNS:
                raise PostgresBackupControlSchemaVerificationError(
                    "backup_control table columns or nullability differ from the version-4 contract"
                )

            cursor.execute(
                """
                SELECT indexname
                FROM pg_indexes
                WHERE schemaname = %s
                """,
                (SCHEMA,),
            )
            actual_indexes = {str(row[0]) for row in cursor.fetchall()}
            if not REQUIRED_INDEXES.issubset(actual_indexes):
                raise PostgresBackupControlSchemaVerificationError(
                    "backup_control required scheduling indexes are missing"
                )

            cursor.execute(
                """
                SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole,
                       rolinherit, rolbypassrls,
                       has_schema_privilege(rolname, %s, 'USAGE'),
                       has_schema_privilege(rolname, %s, 'CREATE'),
                       has_table_privilege(rolname, %s, 'SELECT'),
                       has_table_privilege(rolname, %s, 'INSERT'),
                       has_table_privilege(rolname, %s, 'UPDATE'),
                       has_table_privilege(rolname, %s, 'DELETE'),
                       has_table_privilege(rolname, %s, 'TRUNCATE'),
                       has_table_privilege(rolname, %s, 'REFERENCES'),
                       has_table_privilege(rolname, %s, 'TRIGGER'),
                       has_table_privilege(rolname, %s, 'SELECT'),
                       has_table_privilege(rolname, %s, 'INSERT'),
                       has_table_privilege(rolname, %s, 'UPDATE'),
                       has_table_privilege(rolname, %s, 'DELETE'),
                       has_table_privilege(rolname, %s, 'TRUNCATE'),
                       has_table_privilege(rolname, %s, 'REFERENCES'),
                       has_table_privilege(rolname, %s, 'TRIGGER'),
                       has_table_privilege(rolname, %s, 'SELECT'),
                       has_table_privilege(rolname, %s, 'INSERT'),
                       has_table_privilege(rolname, %s, 'UPDATE'),
                       has_table_privilege(rolname, %s, 'DELETE'),
                       has_table_privilege(rolname, %s, 'TRUNCATE'),
                       has_table_privilege(rolname, %s, 'REFERENCES'),
                       has_table_privilege(rolname, %s, 'TRIGGER'),
                       has_table_privilege(rolname, %s, 'SELECT'),
                       has_table_privilege(rolname, %s, 'INSERT'),
                       has_table_privilege(rolname, %s, 'UPDATE'),
                       has_table_privilege(rolname, %s, 'DELETE'),
                       has_table_privilege(rolname, %s, 'TRUNCATE'),
                       has_table_privilege(rolname, %s, 'REFERENCES'),
                       has_table_privilege(rolname, %s, 'TRIGGER'),
                       has_table_privilege(rolname, %s, 'SELECT'),
                       has_table_privilege(rolname, %s, 'INSERT'),
                       has_table_privilege(rolname, %s, 'UPDATE'),
                       has_table_privilege(rolname, %s, 'DELETE'),
                       has_table_privilege(rolname, %s, 'TRUNCATE'),
                       has_table_privilege(rolname, %s, 'REFERENCES'),
                       has_table_privilege(rolname, %s, 'TRIGGER')
                FROM pg_roles
                WHERE rolname = ANY(%s)
                ORDER BY rolname
                """,
                (
                    SCHEMA, SCHEMA,
                    *([f"{SCHEMA}.backup_schedules"] * 7),
                    *([f"{SCHEMA}.backup_runs"] * 7),
                    *([f"{SCHEMA}.schema_migrations"] * 7),
                    *([f"{SCHEMA}.backup_policy"] * 7),
                    *([f"{SCHEMA}.backup_schedule_audit"] * 7),
                    [OWNER_ROLE, *GROUP_ROLES],
                ),
            )
            roles = {str(row[0]): row[1:] for row in cursor.fetchall()}
            cursor.execute(
                """
                SELECT member.rolname
                FROM pg_roles AS member
                WHERE member.rolcanlogin
                  AND NOT member.rolsuper
                  AND (
                    (CASE WHEN pg_has_role(member.oid, 'controlador_backup_worker', 'MEMBER') THEN 1 ELSE 0 END
                     + CASE WHEN pg_has_role(member.oid, 'controlador_backup_schedule_admin', 'MEMBER') THEN 1 ELSE 0 END
                     + CASE WHEN pg_has_role(member.oid, 'controlador_backup_attestation_verifier', 'MEMBER') THEN 1 ELSE 0 END) > 1
                  )
                ORDER BY member.rolname
                """
            )
            overlapping_identities = cursor.fetchall()
            if overlapping_identities:
                raise PostgresBackupControlSchemaVerificationError(
                    "backup worker, schedule administrator, and attestation verifier identities must be separate"
                )
            cursor.execute(
                """
                SELECT granted.rolname, member.rolname,
                       membership.inherit_option, membership.set_option
                FROM pg_auth_members AS membership
                JOIN pg_roles AS granted ON granted.oid = membership.roleid
                JOIN pg_roles AS member ON member.oid = membership.member
                WHERE granted.rolname = ANY(%s)
                  AND member.rolcanlogin
                ORDER BY granted.rolname, member.rolname
                """,
                (list(GROUP_ROLES),),
            )
            memberships = cursor.fetchall()
            memberships_by_role = {role_name: [] for role_name in GROUP_ROLES}
            for role_name, member_name, inherit_option, set_option in memberships:
                if inherit_option is not True or set_option is not True:
                    raise PostgresBackupControlSchemaVerificationError(
                        f"backup service login membership must enable INHERIT and SET: {member_name}"
                    )
                memberships_by_role[str(role_name)].append(str(member_name))
            if any(not members for members in memberships_by_role.values()):
                raise PostgresBackupControlSchemaVerificationError(
                    "each backup service role requires a dedicated login identity"
                )
            if set(roles) != {OWNER_ROLE, *GROUP_ROLES}:
                raise PostgresBackupControlSchemaVerificationError(
                    "one or more required backup-control roles are missing"
                )
            for role_name, row in roles.items():
                can_login, superuser, createdb, createrole, inherit, bypassrls = row[:6]
                if any((can_login, superuser, createdb, createrole, inherit, bypassrls)):
                    raise PostgresBackupControlSchemaVerificationError(
                        f"backup-control role attributes are unsafe: {role_name}"
                    )
                if role_name == OWNER_ROLE:
                    continue
                usage, create, *table_privileges = row[6:]
                if usage is not True or create is not False or any(table_privileges):
                    raise PostgresBackupControlSchemaVerificationError(
                        f"backup-control runtime role has excessive schema/table privileges: {role_name}"
                    )

            cursor.execute(
                """
                SELECT
                    EXISTS (
                        SELECT 1 FROM aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) acl
                        WHERE c.relnamespace = nsp.oid
                          AND acl.grantee = 0
                    )
                FROM pg_namespace AS nsp
                JOIN pg_class AS c ON c.relnamespace = nsp.oid
                WHERE nsp.nspname = %s AND c.relkind IN ('r', 'p')
                """,
                (SCHEMA,),
            )
            if any(row[0] for row in cursor.fetchall()):
                raise PostgresBackupControlSchemaVerificationError(
                    "PUBLIC has direct privileges on backup-control tables"
                )

            cursor.execute(
                """
                SELECT c.relname, COALESCE(grantee.rolname, 'PUBLIC'), acl.privilege_type
                FROM pg_class AS c
                JOIN pg_namespace AS nsp ON nsp.oid = c.relnamespace
                CROSS JOIN LATERAL aclexplode(
                    COALESCE(c.relacl, acldefault('r', c.relowner))
                ) AS acl
                LEFT JOIN pg_roles AS grantee ON grantee.oid = acl.grantee
                WHERE nsp.nspname = %s
                  AND c.relkind IN ('r', 'p')
                  AND acl.grantee <> c.relowner
                ORDER BY 1, 2, 3
                """,
                (SCHEMA,),
            )
            if cursor.fetchall():
                raise PostgresBackupControlSchemaVerificationError(
                    "backup-control tables grant privileges outside their owner"
                )

            cursor.execute(
                """
                SELECT p.proname, oidvectortypes(p.proargtypes),
                       owner.rolname, p.prosecdef, p.proconfig
                FROM pg_proc AS p
                JOIN pg_namespace AS nsp ON nsp.oid = p.pronamespace
                JOIN pg_roles AS owner ON owner.oid = p.proowner
                WHERE nsp.nspname = %s
                  AND p.proname = ANY(%s)
                ORDER BY p.proname
                """,
                (
                    SCHEMA,
                    [
                        "configure_backup_policy",
                        "create_backup_schedule",
                        "set_backup_schedule_enabled",
                        "materialize_due_occurrences",
                        "claim_backup_run",
                        "renew_backup_run_lease",
                        "fail_backup_run",
                        "complete_backup_run",
                    ],
                ),
            )
            functions = cursor.fetchall()
            cursor.execute(
                """
                SELECT count(*)
                FROM pg_proc AS p
                JOIN pg_namespace AS nsp ON nsp.oid = p.pronamespace
                WHERE nsp.nspname = %s AND p.prokind = 'f'
                """,
                (SCHEMA,),
            )
            if cursor.fetchone()[0] != 8:
                raise PostgresBackupControlSchemaVerificationError(
                    "unexpected extra or missing backup-control functions"
                )
            expected_signatures = {
                "configure_backup_policy": "integer, integer, bigint, bigint, integer, bigint, bigint, text[]",
                "create_backup_schedule": "bigint, text",
                "set_backup_schedule_enabled": "uuid, boolean",
                "materialize_due_occurrences": "",
                "claim_backup_run": "",
                "renew_backup_run_lease": "uuid, bytea, bigint",
                "fail_backup_run": "uuid, bytea, bigint, text",
                "complete_backup_run": "uuid, bytea, bigint, text, text, text, text, text, text",
            }
            if len(functions) != len(expected_signatures):
                raise PostgresBackupControlSchemaVerificationError(
                    "backup-control SECURITY DEFINER function set is incomplete"
                )
            for name, arguments, owner, security_definer, config in functions:
                if (
                    expected_signatures.get(name) != str(arguments).replace(" ", "").replace(",", ", ")
                    and expected_signatures.get(name) != str(arguments)
                ):
                    raise PostgresBackupControlSchemaVerificationError(
                        f"backup-control function signature is invalid: {name}; "
                        f"expected={expected_signatures.get(name)!r}; actual={arguments!r}"
                    )
                if owner != OWNER_ROLE or security_definer is not True or not config or not any(
                    str(item).replace(" ", "") == "search_path=pg_catalog,backup_control"
                    for item in config
                ):
                    raise PostgresBackupControlSchemaVerificationError(
                        f"backup-control function ownership or safe search_path is invalid: {name}"
                    )

            expected_function_roles = {
                "configure_backup_policy": "controlador_backup_schedule_admin",
                "create_backup_schedule": "controlador_backup_schedule_admin",
                "set_backup_schedule_enabled": "controlador_backup_schedule_admin",
                "materialize_due_occurrences": "controlador_backup_worker",
                "claim_backup_run": "controlador_backup_worker",
                "renew_backup_run_lease": "controlador_backup_worker",
                "fail_backup_run": "controlador_backup_worker",
                "complete_backup_run": "controlador_backup_attestation_verifier",
            }
            for function_name, role_name in expected_function_roles.items():
                other_roles = [candidate for candidate in GROUP_ROLES if candidate != role_name]
                cursor.execute(
                    """
                    SELECT
                        has_function_privilege(%s, p.oid, 'EXECUTE'),
                        has_function_privilege(%s, p.oid, 'EXECUTE'),
                        has_function_privilege(%s, p.oid, 'EXECUTE'),
                        EXISTS (
                            SELECT 1
                            FROM aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) acl
                            WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
                        )
                    FROM pg_proc AS p
                    JOIN pg_namespace AS nsp ON nsp.oid = p.pronamespace
                    WHERE nsp.nspname = %s AND p.proname = %s
                    """,
                    (
                        role_name,
                        other_roles[0],
                        other_roles[1],
                        SCHEMA,
                        function_name,
                    ),
                )
                privilege = cursor.fetchone()
                if not privilege or privilege != (True, False, False, False):
                    raise PostgresBackupControlSchemaVerificationError(
                        f"backup-control function EXECUTE grants are invalid: {function_name}"
                    )
            cursor.execute(
                """
                SELECT p.proname
                FROM pg_proc AS p
                JOIN pg_namespace AS nsp ON nsp.oid = p.pronamespace
                WHERE nsp.nspname = %s
                  AND p.proacl IS NOT NULL
                  AND EXISTS (
                      SELECT 1 FROM aclexplode(p.proacl) acl
                      WHERE acl.grantee = 0 AND acl.privilege_type = 'EXECUTE'
                  )
                """,
                (SCHEMA,),
            )
            if cursor.fetchall():
                raise PostgresBackupControlSchemaVerificationError(
                    "PUBLIC has EXECUTE privileges on backup-control functions"
                )

            cursor.execute(
                """
                SELECT p.proname, COALESCE(grantee.rolname, 'PUBLIC'), acl.privilege_type
                FROM pg_proc AS p
                JOIN pg_namespace AS nsp ON nsp.oid = p.pronamespace
                CROSS JOIN LATERAL aclexplode(
                    COALESCE(p.proacl, acldefault('f', p.proowner))
                ) AS acl
                LEFT JOIN pg_roles AS grantee ON grantee.oid = acl.grantee
                WHERE nsp.nspname = %s
                  AND p.prokind = 'f'
                  AND acl.grantee <> p.proowner
                  AND acl.privilege_type = 'EXECUTE'
                ORDER BY 1, 2
                """,
                (SCHEMA,),
            )
            actual_function_grants = cursor.fetchall()
            expected_function_grants = sorted(
                (function_name, role_name, "EXECUTE")
                for function_name, role_name in expected_function_roles.items()
            )
            if actual_function_grants != expected_function_grants:
                raise PostgresBackupControlSchemaVerificationError(
                    "backup-control function grants include unexpected identities or operations"
                )

            cursor.execute(
                """
                SELECT contype, pg_get_constraintdef(oid)
                FROM pg_constraint
                WHERE connamespace = (SELECT oid FROM pg_namespace WHERE nspname = %s)
                """,
                (SCHEMA,),
            )
            constraints = [(str(kind), str(definition).lower()) for kind, definition in cursor.fetchall()]
            definitions = " ".join(definition for _, definition in constraints)
            required_fragments = (
                "schedule_kind", "interval_seconds", "policy_version", "created_by",
                "scheduled_for", "attempt_count", "lease_token_hash", "fencing_token",
                "finished_at", "completed", "restore_evidence_sha256",
                "max_materialize_batch", "max_catchup_occurrences", "retryable_error_codes",
                "changed_by", "action", "attestation_object_version",
            )
            if not all(fragment in definitions for fragment in required_fragments):
                raise PostgresBackupControlSchemaVerificationError(
                    "backup_control required constraints are missing or altered"
                )
            if not {"p", "f", "u", "c"}.issubset({kind for kind, _ in constraints}):
                raise PostgresBackupControlSchemaVerificationError(
                    "backup_control primary, foreign, unique, or check constraints are missing"
                )

            return {
                "schema_verified": True,
                "schema": SCHEMA,
                "schema_version": 4,
                "tables": list(TABLES),
                "owner_role": OWNER_ROLE,
                "runtime_roles_verified": list(GROUP_ROLES),
                "direct_table_grants": False,
                "public_grants": False,
                "read_only_verification": True,
            }
        except PostgresBackupControlSchemaVerificationError:
            connection.rollback()
            raise
        except Exception as exc:
            connection.rollback()
            raise PostgresBackupControlSchemaVerificationError(
                "backup_control schema verification failed"
            ) from exc
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
