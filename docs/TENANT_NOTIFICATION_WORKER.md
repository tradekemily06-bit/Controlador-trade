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
from integration.tenant_notification_worker_service import run_tenant_notification_worker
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

run_tenant_notification_worker(
    owner_provider=trusted_owner_provider,
    owner_validator=verified_owner_validator,
    outbox_factory=outbox_for_owner,
    sink=existing_tenant_web_push_sink,
)
```

The deployment must not set `CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL=1` until the independent worker process is actually running and monitored. This repository change provides the foreground runner and HTTP-side switch; it does not create cloud resources, a service unit, a container deployment, an owner registry, or production credentials.


## Independent receipt-maintenance process

The receipt-retention worker has its own foreground runner and can be kept out of the HTTP process independently:

```text
CONTROLADOR_TENANT_PUSH_RECEIPT_MAINTENANCE_EXTERNAL=1
```

When enabled, the HTTP runtime still constructs the maintenance worker if the deployment injects its receipt service, trusted owner-context provider and validator, but does not start its thread. The dedicated service host must construct the same worker with those trusted dependencies and call `run_forever()`; its supervisor owns restart and shutdown. Do not enable this flag until that separate process is deployed and monitored. The repository does not invent an owner provider, identity validator, signing key, secret manager, or deployment service.



## Runtime authorization and owner worker selection

When `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`, the HTTP authorization boundary now requires all of the following:
- verified tenant and subject injected by trusted OIDC middleware;
- the verified OIDC issuer injected as `environ["controlador.identity_issuer"]` (never copied from a client HTTP header);
- an initialized PostgreSQL membership resolver whose `is_active(issuer, tenant_id, subject_id)` check succeeds.

A missing resolver, inactive/revoked membership, malformed issuer, or database lookup failure denies the request. Authentication alone does not override tenant membership.

If the remote HTTP runtime is configured with a delivery sink, it must also receive the trusted owner provider, owner validator and owner-bound outbox factory. It refuses to fall back to the legacy single-outbox worker. The worker is required to be external/supervised for remote delivery. Local single-user SIMULAÇÃO retains its existing worker path when no owner-scoped dependencies are injected.

The new `integration/tenant_notification_worker_service.py` entrypoint installs graceful SIGINT/SIGTERM handling and runs the owner-scoped worker in the foreground. The host still supplies the OIDC middleware, membership database, assertion signer, connection factories, encrypted subscription store and secret-manager callback. The service entrypoint is deployable code, not evidence that a production service or provider credentials have already been configured.


## OIDC authentication and PostgreSQL assertion boundary

When `CONTROLADOR_REMOTE_ACCESS_REQUIRED=1`, `create_application()` installs the canonical `OIDCPostgresTenantBoundary`. Do not wrap it in a second OIDC middleware: the canonical boundary already verifies the token, checks active PostgreSQL membership and scopes the request with a signed PostgreSQL tenant assertion.

Configure these non-secret deployment values for the chosen identity provider:

```text
CONTROLADOR_OIDC_ISSUER=https://your-identity-provider.example/issuer
CONTROLADOR_OIDC_AUDIENCE=your-api-audience
CONTROLADOR_OIDC_JWKS_URL=https://your-identity-provider.example/.well-known/jwks.json
CONTROLADOR_OIDC_TENANT_CLAIM=tenant_id
CONTROLADOR_REMOTE_ACCESS_REQUIRED=1
```

The issuer, audience, JWKS URL and tenant claim name are deployment configuration, not user input. The issuer and JWKS URL must use HTTPS. The verifier accepts RS256 and ES256 signatures and requires `exp`, `iat`, `iss`, `sub` and `aud`. A valid token without an active membership for the exact issuer + tenant + subject is denied.

The PostgreSQL RLS assertion signer is injected by the host through `postgres_assertion_signer_factory` on `StandaloneRuntime`. The factory must return a signer whose issuer and audience match the configured trust contract and whose `issue` method signs short-lived assertions. The host factory can use the selected secret manager/KMS and implement key rotation; `CONTROLADOR_POSTGRES_RLS_SECRET_HEX` is not accepted as a secret source. If the factory is missing or invalid, remote application startup fails closed. See [REMOTE_OIDC_AND_SECRET_MANAGER_INTEGRATION.md](REMOTE_OIDC_AND_SECRET_MANAGER_INTEGRATION.md).

This repository does not configure a provider account. Before remote launch, the operator must supply the correct issuer, audience, JWKS endpoint and tenant claim mapping, then validate them against real signing keys and a real token. Repository tests use fake JWKS clients/signers and do not prove a live provider handshake or real secret-manager rotation.


## Prova de recuperação após encerramento abrupto

O teste live PostgreSQL `test_worker_process_crash_recovers_expired_postgres_lease` inicia um processo filho independente, faz esse processo adquirir e confirmar uma lease, encerra o processo abruptamente e usa uma segunda conexão para recuperar a notificação após a expiração. O teste verifica que o token da lease muda, que o worker antigo não consegue confirmar com o token vencido e que o worker recuperador consegue registrar a aceitação do provedor.

Esse teste demonstra recuperação da lease no PostgreSQL de integração; não demonstra que um serviço systemd, Windows Service ou orquestrador de containers esteja implantado ou supervisionado em produção. Também não prova exibição em dispositivo. A implantação real e o ACK do dispositivo continuam sendo verificações externas obrigatórias.


## Barreira de entrega real em dispositivo

A flag `CONTROLADOR_PUSH_DELIVERY_REQUIRED` (e também o modo remoto) exige que o host injete: sink de entrega, provider/validator de proprietário, factory de outbox, registry de subscriptions durável, provider da chave pública, receipt service, provider/validator de contexto do ACK e uma origem HTTPS exata. O receipt service expõe `verify_readiness()`, que consulta a chave de 256 bits pelo resolver secreto e confirma que o backend de recibos declara durabilidade.

Isso valida as dependências de inicialização, não prova que um navegador/celular recebeu e exibiu a notificação. A comprovação final exige um subscription real, envio ao endpoint real, callback de ACK do service worker no dispositivo e consulta do recibo persistido com a identidade tenant/subject correta. A aplicação continua sem declarar entrega humana ou leitura com base apenas na aceitação do provedor.


## Mounting the browser subscription and ACK routes

The existing \`integration/tenant_web_push_wsgi.py\` implements the three routes already called by \`web/push-subscription.js\` and \`web/service-worker.js\`:

- \`GET /api/push/public-key\`
- \`POST /api/push/subscriptions\` and \`GET /api/push/subscriptions\`
- \`DELETE /api/push/subscriptions/{device_id}\`
- \`POST /api/push/receipts/ack\`

Use \`mount_tenant_push_routes(existing_wsgi_application, push_routes)\` to mount the routes before the existing application. The host must construct \`TenantPushSubscriptionWSGI\` with the durable tenant-owned registry, the same durable receipt service used by the delivery sink, trusted context resolver, mutation authorization callback, VAPID public-key provider and exact HTTPS frontend origin.

The ACK endpoint is a narrow bearer-capability endpoint: the receipt token is encrypted/authenticated by the receipt service and identifies its owner; tenant IDs from request JSON or headers are never trusted. The endpoint accepts only JSON POSTs from the exact configured Origin, returns no-store responses, and never accepts cookie credentials as proof of owner identity. Subscription creation/deletion still require the host's authenticated tenant context and mutation authorization callback.

The existing standalone WSGI dispatch, optional mount helper and route tests prove dispatch, origin/content-type checks and fail-closed behavior with test doubles. They do not prove a real browser subscription, operating-system delivery, user visibility, or a persisted acknowledgement in the production PostgreSQL backend. Those require the host to mount this component and an actual browser/device to receive a push and complete the ACK round trip.


## Worker lifecycle, lease sizing and recovery

The owner worker accepts two bounded operational settings:
- `lease_seconds` (default 60, maximum 3600): PostgreSQL claim lease passed to the existing `PostgresTenantNotificationOutbox.dispatch_due`; it does not create a new lease table or queue.
- `failure_backoff_max_seconds` (default 300): consecutive worker-level failures use interruptible exponential polling backoff, reset after a successful owner cycle. Item-level delivery failures continue to use the outbox's existing attempt counter, retry schedule and DEAD state.

The PostgreSQL outbox uses `FOR UPDATE SKIP LOCKED`, a fresh random lease token on every claim, and conditional completion/failure updates requiring the current token and an unexpired lease. A worker that resumes after its lease expired cannot complete the row using its stale token. Delivery remains **at least once**: if a provider accepted a push but the worker died before recording that acceptance, a later worker may send again. The sink/provider must deduplicate using the deterministic idempotency key.

The existing PostgreSQL outbox now renews each in-flight item's lease while its synchronous sink call is running. The heartbeat runs on a separate daemon thread, at roughly one third of the configured lease (capped at 30 seconds), and uses a fresh PostgreSQL connection. Renewal is fenced by tenant, subject, notification ID, current lease token, IN_FLIGHT state and an unexpired current lease. It cannot resurrect an expired lease or renew a row reclaimed by another worker. A heartbeat database error stops that item's renewal; final acceptance/failure remains conditional on the original live token and therefore fails closed. The heartbeat is stopped and joined after the sink call. Configure a finite provider/network timeout anyway: a stuck provider call occupies a worker slot and can delay shutdown even while its lease remains protected. Lease renewal reduces duplicate overlap but does not provide exactly-once delivery; provider idempotency remains mandatory.

The foreground runner handles SIGINT/SIGTERM by requesting stop, waits up to its shutdown grace period, restores prior signal handlers and returns worker status. A synchronous provider call cannot be interrupted by the Python stop event. The host supervisor must therefore enforce a process termination grace period longer than the provider's configured request timeout, then force-kill only after that grace expires. The next process recovers the expired PostgreSQL lease; it must not acknowledge with the old token.

### Host supervisor acceptance checklist

Before enabling external delivery, the deployment owner must verify:
1. Exactly one intended service command starts the foreground runner; the HTTP runtime has `CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL=1` and does not start a duplicate remote worker.
2. The service account can access only the approved secret manager and tenant-bound PostgreSQL path; it cannot assume an administrative database role.
3. Startup failure prevents the service from being marked healthy. Repeated owner-provider/database failures are visible as a degraded worker status and are alerted; a live PID alone is not health.
4. SIGTERM requests graceful stop; the supervisor waits the documented grace period and records forced termination separately.
5. A kill/restart drill proves lease expiry, new lease token, stale-token rejection and successful recovery using two independent processes.
6. A real device subscription proves provider acceptance, service-worker ACK and durable receipt separately. Provider acceptance is not device display or human reading.

This repository provides the foreground runner and worker status object, but does not include a selected host supervisor unit/task definition or an external health/alert adapter for the separately hosted worker. Those are deployment-specific integration gates, not completed by unit tests.


### Supervisor health reporting contract

`TenantNotificationOwnerOutboxWorker.status()` now exposes:
- `healthy`: true only while the worker thread is running, the latest cycle succeeded, and the cycle age is within the stale threshold;
- `state`: `STARTING`, `RUNNING`, `DEGRADED`, `STOPPING` or `STOPPED`;
- `consecutive_failures`, `last_error`, `last_cycle_at`, `last_cycle_age_seconds` and `stale_after_seconds`.

The foreground service accepts an optional `health_reporter(snapshot)` callback and polls it at a configurable interval (0.5–300 seconds). The deployment host should implement this callback using its approved monitoring channel (for example, an atomic heartbeat file with restrictive OS ACLs, a local authenticated health endpoint, or the organization's metrics agent). The callback must be bounded and must not block: if it raises, the service requests worker shutdown and returns the exception class as `health_reporter_error`. Do not publish notification payloads, recipient identifiers, tokens, credentials or exception messages in health telemetry.

The worker status is a process-local observation, not by itself a host-level health check. The external supervisor/monitor must mark the service unhealthy when the heartbeat becomes stale or `healthy=false`, restart according to an explicit bounded policy, and alert after repeated failures. A process being alive is insufficient.

## Windows deployment adapter

The repository now includes a Windows Task Scheduler adapter, reusing the existing foreground worker and its injected dependencies rather than creating another queue or delivery implementation:

- `integration/windows_tenant_notification_worker_host.py` loads one explicit host factory (`module.path:callable`) and supplies the existing owner-scoped worker dependencies. The factory must return `owner_provider`, `owner_validator`, `outbox_factory` and `sink`; it must reuse the same shared durable PostgreSQL outbox, tenant assertion signer, encrypted subscription registry, secret resolver and Web Push sink already approved by the host. There is no fallback to SQLite or a local queue.
- `deployment/install_windows_tenant_notification_worker.ps1` registers `ControladorTrading-NotificationWorker` at Windows startup, with bounded Task Scheduler restart policy, and `ControladorTrading-NotificationWorker-Health` as an independent monitor running as SYSTEM every minute.
- The worker defaults to `NT AUTHORITY\LOCAL SERVICE` with a limited token. The installer restricts write access to the dedicated ProgramData runtime directory and deliberately does not grant recursive access to the whole repository. The project code and Python installation must already reside in a protected shared location readable/executable by the service identity; do not store secrets or developer `.env` files there. A domain gMSA or another approved service identity can be supplied only after its access to the secret provider and PostgreSQL has been validated.
- The host bridge atomically publishes a minimal heartbeat without payloads, recipient IDs, credentials or exception messages. The independent monitor checks state and staleness and records transitions in Windows Application Event Log: 7101 unhealthy/stale, 7102 recovered. A host Event Log forwarder/monitoring agent must collect these events for off-machine alerting; no remote alert destination is configured by this repository.
- `deployment/stop_windows_tenant_notification_worker.ps1` requests cooperative stop through a protected marker and waits a bounded grace period before asking Task Scheduler to stop the task. A synchronous provider call can still delay graceful shutdown; configure a finite provider timeout.
- `deployment/validate_windows_tenant_notification_worker.ps1` checks the registered tasks, startup triggers, least-privilege principal, restart policy and live heartbeat. Its optional `-ForceRestartDrill` deliberately kills the worker PID and verifies that Task Scheduler starts a new healthy PID; run it only in an approved maintenance window.

Example installation (run only on the actual Windows host after the host factory and protected code/Python paths exist):

```powershell
.\deployment\install_windows_tenant_notification_worker.ps1 `
  -ProjectRoot 'C:\Program Files\ControladorTrade' `
  -PythonExe 'C:\Program Files\Python312\python.exe' `
  -HostFactory 'deployment_host.notification_worker:build_dependencies'
```

Then validate without killing the process:

```powershell
.\deployment\validate_windows_tenant_notification_worker.ps1
```

A destructive restart drill is explicit:

```powershell
.\deployment\validate_windows_tenant_notification_worker.ps1 -ForceRestartDrill
```

The sample factory path above is a contract placeholder, not a module shipped by the repository. The actual host factory is still a required integration: it must wire the real approved providers and prove that the selected service identity can access them. Do not point this worker factory directly at `CONTROLADOR_STANDALONE_RUNTIME_FACTORY`: that existing factory returns the complete `StandaloneRuntime`, whose constructor initializes other runtime components and may start unrelated workers. Extract/reuse the deployment's existing dependency composition in a worker-only factory so this process creates only the owner-scoped notification worker and does not duplicate the HTTP runtime, receipt maintenance, calendar or other workers. The installer rejects project/Python paths inside user profiles and refuses privileged worker accounts; it does not create credentials, OIDC configuration, database roles, secret-manager policies or external infrastructure.

This adapter defines a concrete Windows installation path, but it has not been installed or exercised on the user's deployment host. CI can validate Python behavior and PowerShell syntax; only the host can prove startup after reboot, process-tree termination/restart, ACLs, secret-provider access and Event Log forwarding. Do not enable `CONTROLADOR_TENANT_NOTIFICATION_WORKER_EXTERNAL=1` until the factory is implemented, the worker and monitor are installed, the reboot/kill drills pass, and a real device receipt is verified.
