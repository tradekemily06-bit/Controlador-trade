# PostgreSQL storage readiness and durability

## Separate capabilities

A successful PostgreSQL connection proves connectivity, not production durability.
The adapter therefore tracks these independently:

- `shared_database`: the configured connection targets the explicitly attested shared PostgreSQL deployment.
- `production_durable`: the deployment has separately demonstrated its required backup, restore, recovery and operational controls.

The environment connection factory intentionally reports `production_durable = False`
until those controls have been validated. Tenant storage adapters may now be
constructed against that database without inventing a durability attestation.
Their `ready_for_production` property remains false until schema initialization
and a true durability attestation are both present.

## Schema connections versus request connections

Tenant storage can receive a separate `schema_connection_factory` for
operator-controlled migrations. This permits future request-scoped connection
wrappers to fail closed outside authenticated request context while keeping
schema migrations on a separately controlled connection.

The schema factory must be a trusted deployment component. It must never be
derived from request headers, JWT claims, tenant IDs supplied by clients, or a
tenant-scoped connection wrapper.

## What this change does not prove

- No production database was connected.
- No backup/restore or disaster-recovery test was run.
- No production durability status is asserted.
- No RLS or identity integration is implied by successful adapter construction.
- No worker, broker, order-execution or REAL capability is enabled.

Do not treat `shared_database = True` as proof of tenant isolation or
`production_durable = True`.
