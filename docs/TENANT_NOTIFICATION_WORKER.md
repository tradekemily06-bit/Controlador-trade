# Tenant notification worker as an independent service

The HTTP runtime can continue publishing events to the existing tenant outbox while a separate supervised process performs delivery.

## HTTP process

Set:

```text
CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL=1
```

When this flag is enabled, `StandaloneRuntime` does not start its in-process `TenantNotificationOutboxWorker`. It still uses the configured `tenant_notification_outbox` for event publication. Do not configure the HTTP process with a second or local outbox when operating remotely.

## Worker process

The service host must construct the worker from the same shared PostgreSQL outbox used by the HTTP process and the existing tenant-aware delivery sink, then call `run_forever()` in the foreground. The service manager (for example, systemd or the container orchestrator) owns process restart and shutdown.

For multi-tenant PostgreSQL, do not use one unbound global claim connection. The owner worker iterates only contexts returned by a trusted owner provider, validates each owner, and creates a `PostgresTenantNotificationOutbox` whose `BoundPostgresTenantAssertionConnectionFactory` is bound to that exact tenant/subject. The existing RLS policy then scopes the existing `FOR UPDATE SKIP LOCKED` lease query to that owner. This avoids cross-tenant global claims and avoids a second queue.

The composition must use:
- `PostgresTenantNotificationOutbox` with its existing lease token, retry and dead-letter behavior;
- one bound connection factory per verified owner, with shared database and durable-storage attestations;
- the existing tenant-aware Web Push sink, encrypted subscription store and secret-manager callback;
- no SQLite outbox and no duplicate queue.

Illustrative composition (the owner provider, validator, signer and base connection factory are supplied by the deployment, not by HTTP request data):

```python
from integration.tenant_notification_owner_outbox_worker import TenantNotificationOwnerOutboxWorker
from core.postgres_tenant_notification_outbox import PostgresTenantNotificationOutbox
from security.postgres_tenant_context import (
    BoundPostgresTenantAssertionConnectionFactory,
    PostgresTenantAssertionConnectionFactory,
)

scoped_shared_connection_factory = PostgresTenantAssertionConnectionFactory(
    shared_connection_factory
)

def outbox_for_owner(owner):
    bound = BoundPostgresTenantAssertionConnectionFactory(
        scoped_shared_connection_factory,
        worker_assertion_signer,
        tenant_id=owner.tenant_id,
        subject_id=owner.subject_id,
    )
    return PostgresTenantNotificationOutbox(bound)

worker = TenantNotificationOwnerOutboxWorker(
    trusted_owner_provider,
    verified_owner_validator,
    outbox_for_owner,
    existing_tenant_web_push_sink,
)
worker.run_forever()
```

The deployment must not set `CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL=1` until the independent worker process is actually running and monitored. This repository change provides the foreground runner and HTTP-side switch; it does not create cloud resources, a service unit, a container deployment, an owner registry, or production credentials.


## Independent receipt-maintenance process

The receipt-retention worker has its own foreground runner and can be kept out of the HTTP process independently:

```text
CONTROLADOR_TENANT_PUSH_RECEIPT_MAINTENANCE_EXTERNAL=1
```

When enabled, the HTTP runtime still constructs the maintenance worker if the deployment injects its receipt service, trusted owner-context provider and validator, but does not start its thread. The dedicated service host must construct the same worker with those trusted dependencies and call `run_forever()`; its supervisor owns restart and shutdown. Do not enable this flag until that separate process is deployed and monitored. The repository does not invent an owner provider, identity validator, signing key, secret manager, or deployment service.

