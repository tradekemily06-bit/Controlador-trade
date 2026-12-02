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

The composition must use:
- `PostgresTenantNotificationOutbox` with its existing `FOR UPDATE SKIP LOCKED`, lease token and retry/dead-letter behavior;
- the same shared database and durable-storage attestations required by that outbox;
- the existing tenant-aware Web Push sink, encrypted subscription store and secret-manager callback;
- no SQLite outbox and no duplicate queue.

Illustrative composition (the factories are supplied by the deployment, not by HTTP request data):

```python
from integration.tenant_notification_outbox_worker import TenantNotificationOutboxWorker

# outbox: existing PostgresTenantNotificationOutbox using the app's
# shared PostgreSQL connection factory
# sink: existing TenantWebPushNotificationSink using encrypted subscriptions
# and a secret-manager-backed VAPID key provider
worker = TenantNotificationOutboxWorker(outbox, sink)
worker.run_forever()
```

The deployment must not set `CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL=1` until the independent worker process is actually running and monitored. This repository change provides the foreground runner and HTTP-side switch; it does not create cloud resources, a service unit, a container deployment, or production credentials.
