from __future__ import annotations

import json

from security.postgres_connection_factory import EnvironmentPostgresConnectionFactory
from security.postgres_tenant_storage import PostgresTenantStorage


def main() -> int:
    """Apply reviewed PostgreSQL schema/security migrations using only the schema role."""
    schema_factory = (
        EnvironmentPostgresConnectionFactory.for_schema_migrations_from_environment()
    )
    storage = PostgresTenantStorage(
        schema_factory,
        schema_connection_factory=schema_factory,
    )
    storage.initialize_schema(include_tenant_subject_rls=True)
    print(json.dumps({
        "ok": True,
        "migration_scope": "schema_1_through_21_including_signed_tenant_subject_rls",
        "production_durable": storage.production_durable,
        "ready_for_production": storage.ready_for_production,
        "execution_authorized": False,
        "note": "RLS schema applied; provision role memberships, signing keys and explicit ownership mappings separately",
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
