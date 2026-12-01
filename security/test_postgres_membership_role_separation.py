from __future__ import annotations

from security.postgres_tenant_membership import PostgresTenantMembershipStore


class _Cursor:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, statement, params=None):
        self.connection.statements.append((statement, params))

    def fetchall(self):
        return []

    def close(self):
        pass


class _Connection:
    def __init__(self, name):
        self.name = name
        self.statements = []
        self.commits = 0
        self.rollbacks = 0

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class _Factory:
    shared_database = True
    production_durable = False

    def __init__(self, name):
        self.name = name
        self.connections = []

    def __call__(self):
        connection = _Connection(self.name)
        self.connections.append(connection)
        return connection


def test_membership_schema_identity_and_admin_factories_are_separate():
    identity = _Factory("identity")
    schema = _Factory("schema")
    admin = _Factory("admin")

    store = PostgresTenantMembershipStore(
        identity,
        schema_connection_factory=schema,
        admin_connection_factory=admin,
    )

    # Schema DDL must use only the schema factory, never the read-only identity role.
    store.initialize_schema()
    assert identity.connections == []
    assert len(schema.connections) == 1
    assert schema.connections[0].commits == 1

    # The ordinary resolver path uses the read-only identity connection.
    assert store._connect().name == "identity"

    # Operator membership mutations have a separate admin connection.
    assert store._admin_connect().name == "admin"


def test_membership_store_preserves_single_factory_compatibility():
    shared = _Factory("shared")
    store = PostgresTenantMembershipStore(shared)
    store._ready = True
    assert store._connect().name == "shared"
    assert store._admin_connect().name == "shared"
