from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable

from security.postgres_tenant_storage import PostgresTenantStorage


_VALUE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_ALLOWED_ROLES = frozenset({"admin", "member", "viewer", "operator"})


class PostgresTenantMembershipStore:
    """Operator-provisioned OIDC issuer/tenant/subject membership directory."""

    trusted_membership = True

    def __init__(
        self,
        identity_connection_factory: Callable[[], Any],
        *,
        administration_connection_factory: Callable[[], Any] | None = None,
        schema_connection_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not callable(identity_connection_factory):
            raise ValueError("identity_connection_factory is required")
        if getattr(identity_connection_factory, "shared_database", False) is not True:
            raise RuntimeError("shared PostgreSQL identity provider attestation is required")
        if administration_connection_factory is not None:
            if not callable(administration_connection_factory):
                raise ValueError("administration_connection_factory must be callable")
            if getattr(administration_connection_factory, "shared_database", False) is not True:
                raise RuntimeError("shared PostgreSQL administration provider attestation is required")
        if schema_connection_factory is not None and not callable(schema_connection_factory):
            raise ValueError("schema_connection_factory must be callable")
        self.connection_factory = identity_connection_factory
        self.administration_connection_factory = administration_connection_factory
        self.schema_connection_factory = schema_connection_factory or identity_connection_factory
        self._ready = False

    @staticmethod
    def _value(value: Any, field: str, *, https: bool = False) -> str:
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError(f"{field} must be a canonical non-empty string")
        if len(value) > 512 or not _VALUE.fullmatch(value):
            raise ValueError(f"{field} is invalid")
        if https and not value.startswith("https://"):
            raise ValueError(f"{field} must use HTTPS")
        return value

    @classmethod
    def _scope(cls, issuer: Any, tenant_id: Any, subject_id: Any | None = None):
        normalized_issuer = cls._value(issuer, "issuer", https=True)
        normalized_tenant = cls._value(tenant_id, "tenant_id")
        normalized_subject = (
            None if subject_id is None else cls._value(subject_id, "subject_id")
        )
        return normalized_issuer, normalized_tenant, normalized_subject

    @staticmethod
    def _actor(value: Any) -> str:
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ValueError("actor_subject is required")
        return PostgresTenantMembershipStore._value(value, "actor_subject")

    def initialize_schema(self) -> None:
        storage = PostgresTenantStorage(
            self.connection_factory,
            schema_connection_factory=self.schema_connection_factory,
        )
        # A separately designated schema-migration identity may apply the
        # versioned migrations. Runtime identity logins remain verification-only
        # and must prove the deployed schema using their own restricted login.
        if getattr(self.schema_connection_factory, "schema_migrations_allowed", False) is True:
            storage.initialize_schema()
        else:
            storage.verify_schema(
                connection_factory=self.connection_factory,
                expected_role="controlador_identity_reader",
            )
        self._ready = True

    @property
    def trusted_membership(self) -> bool:
        # The resolver is trusted only after its restricted identity has
        # verified the deployed membership schema. A configured DSN alone is
        # not evidence that membership checks are usable.
        return (
            self._ready is True
            and getattr(self.connection_factory, "shared_database", False) is True
            and getattr(self.connection_factory, "production_durable", False) is True
            and getattr(self.connection_factory, "backup_restore_verified", False) is True
        )

    def _connect(self):
        if not self._ready:
            raise RuntimeError("tenant membership schema has not been initialized")
        return self.connection_factory()

    def _connect_admin(self):
        if not self._ready:
            raise RuntimeError("tenant membership schema has not been initialized")
        if self.administration_connection_factory is None:
            raise RuntimeError(
                "membership administration requires a separate privileged connection factory"
            )
        return self.administration_connection_factory()

    def provision_tenant(self, issuer: str, tenant_id: str, *, actor_subject: str) -> bool:
        issuer, tenant_id, _ = self._scope(issuer, tenant_id)
        actor = self._actor(actor_subject)
        connection = self._connect_admin()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO controlador_tenant_directory (issuer, tenant_id, status)
                VALUES (%s, %s, 'ACTIVE')
                ON CONFLICT (issuer, tenant_id) DO NOTHING
                """,
                (issuer, tenant_id),
            )
            created = cursor.rowcount == 1
            if created:
                cursor.execute(
                    """
                    INSERT INTO controlador_tenant_membership_audit
                        (issuer, tenant_id, subject_id, action, actor_subject, details_json)
                    VALUES (%s, %s, NULL, 'TENANT_PROVISIONED', %s, %s::jsonb)
                    """,
                    (issuer, tenant_id, actor, json.dumps({"status": "ACTIVE"})),
                )
            connection.commit()
            return created
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def add_member(
        self,
        issuer: str,
        tenant_id: str,
        subject_id: str,
        *,
        roles: tuple[str, ...] | list[str] = ("member",),
        actor_subject: str,
    ) -> bool:
        issuer, tenant_id, subject_id = self._scope(issuer, tenant_id, subject_id)
        actor = self._actor(actor_subject)
        if not isinstance(roles, (tuple, list)) or not roles or len(roles) > 8:
            raise ValueError("roles must contain between 1 and 8 values")
        normalized_roles = sorted(set(roles))
        if any(not isinstance(role, str) or role not in _ALLOWED_ROLES for role in normalized_roles):
            raise ValueError("unsupported membership role")
        encoded_roles = json.dumps(normalized_roles, separators=(",", ":"), allow_nan=False)
        connection = self._connect_admin()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                SELECT status FROM controlador_tenant_directory
                WHERE issuer=%s AND tenant_id=%s FOR UPDATE
                """,
                (issuer, tenant_id),
            )
            tenant = cursor.fetchone()
            if tenant is None or tenant[0] != "ACTIVE":
                raise PermissionError("tenant is not active or provisioned")
            cursor.execute(
                """
                INSERT INTO controlador_tenant_memberships
                    (issuer, tenant_id, subject_id, status, roles_json)
                VALUES (%s, %s, %s, 'ACTIVE', %s::jsonb)
                ON CONFLICT (issuer, tenant_id, subject_id)
                DO UPDATE SET status='ACTIVE', roles_json=EXCLUDED.roles_json,
                              updated_at=CURRENT_TIMESTAMP
                """,
                (issuer, tenant_id, subject_id, encoded_roles),
            )
            cursor.execute(
                """
                INSERT INTO controlador_tenant_membership_audit
                    (issuer, tenant_id, subject_id, action, actor_subject, details_json)
                VALUES (%s, %s, %s, 'MEMBER_ACTIVATED', %s, %s::jsonb)
                """,
                (issuer, tenant_id, subject_id, actor, json.dumps({"roles": normalized_roles})),
            )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def revoke_member(
        self, issuer: str, tenant_id: str, subject_id: str, *, actor_subject: str
    ) -> bool:
        issuer, tenant_id, subject_id = self._scope(issuer, tenant_id, subject_id)
        actor = self._actor(actor_subject)
        connection = self._connect_admin()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE controlador_tenant_memberships
                SET status='REVOKED', updated_at=CURRENT_TIMESTAMP
                WHERE issuer=%s AND tenant_id=%s AND subject_id=%s AND status='ACTIVE'
                """,
                (issuer, tenant_id, subject_id),
            )
            changed = cursor.rowcount == 1
            if changed:
                cursor.execute(
                    """
                    INSERT INTO controlador_tenant_membership_audit
                        (issuer, tenant_id, subject_id, action, actor_subject, details_json)
                    VALUES (%s, %s, %s, 'MEMBER_REVOKED', %s, %s::jsonb)
                    """,
                    (issuer, tenant_id, subject_id, actor, json.dumps({"status": "REVOKED"})),
                )
            connection.commit()
            return changed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def suspend_tenant(self, issuer: str, tenant_id: str, *, actor_subject: str) -> bool:
        issuer, tenant_id, _ = self._scope(issuer, tenant_id)
        actor = self._actor(actor_subject)
        connection = self._connect_admin()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE controlador_tenant_directory
                SET status='SUSPENDED', updated_at=CURRENT_TIMESTAMP
                WHERE issuer=%s AND tenant_id=%s AND status='ACTIVE'
                """,
                (issuer, tenant_id),
            )
            changed = cursor.rowcount == 1
            if changed:
                cursor.execute(
                    """
                    INSERT INTO controlador_tenant_membership_audit
                        (issuer, tenant_id, subject_id, action, actor_subject, details_json)
                    VALUES (%s, %s, NULL, 'TENANT_SUSPENDED', %s, %s::jsonb)
                    """,
                    (issuer, tenant_id, actor, json.dumps({"status": "SUSPENDED"})),
                )
            connection.commit()
            return changed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def activate_tenant(self, issuer: str, tenant_id: str, *, actor_subject: str) -> bool:
        issuer, tenant_id, _ = self._scope(issuer, tenant_id)
        actor = self._actor(actor_subject)
        connection = self._connect_admin()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE controlador_tenant_directory
                SET status='ACTIVE', updated_at=CURRENT_TIMESTAMP
                WHERE issuer=%s AND tenant_id=%s AND status='SUSPENDED'
                """,
                (issuer, tenant_id),
            )
            changed = cursor.rowcount == 1
            if changed:
                cursor.execute(
                    """
                    INSERT INTO controlador_tenant_membership_audit
                        (issuer, tenant_id, subject_id, action, actor_subject, details_json)
                    VALUES (%s, %s, NULL, 'TENANT_REACTIVATED', %s, %s::jsonb)
                    """,
                    (issuer, tenant_id, actor, json.dumps({"status": "ACTIVE"})),
                )
            connection.commit()
            return changed
        except Exception:
            connection.rollback()
            raise
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()

    def is_active(self, *, issuer: str, tenant_id: str, subject_id: str) -> bool:
        issuer, tenant_id, subject_id = self._scope(issuer, tenant_id, subject_id)
        connection = self._connect()
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute(
                "SELECT is_active_membership(%s, %s, %s)",
                (issuer, tenant_id, subject_id),
            )
            row = cursor.fetchone()
            return bool(row and row[0] is True)
        finally:
            if cursor is not None:
                cursor.close()
            connection.close()
