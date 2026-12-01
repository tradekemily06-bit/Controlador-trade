# External PostgreSQL backup worker deployment

## Purpose and guarantee boundary

The worker is a one-shot process: `python -m integration.postgres_backup_worker`.
It does not run inside the analyst web process. An operating-system scheduler
must invoke it periodically. Closing the analyst application therefore does
not stop an already installed external schedule.

This runbook is a deployment recipe, not proof that a schedule is installed.
Do not mark the worker independent/operational until at least two scheduled
runs, one missed-run alert test, one lock-contention test and one successful
AWS restore drill have evidence.

## Required configuration

Set these values in the worker's protected environment:

- `CONTROLADOR_BACKUP_WORKER_STATE_DIR`: persistent directory for its lock.
- `CONTROLADOR_POSTGRES_BACKUP_SERVICE`: libpq service name.
- `CONTROLADOR_POSTGRES_SERVICE_FILE`: protected pg_service.conf.
- `CONTROLADOR_POSTGRES_PASSFILE`: protected passfile; never put a password in
  a command line or task definition.
- `CONTROLADOR_POSTGRES_BACKUP_DATABASE_ID`: stable non-secret database ID.
- `CONTROLADOR_BACKUP_WORK_DIR`: private temporary dump directory on encrypted
  local storage, accessible only to the worker identity.
- `CONTROLADOR_BACKUP_S3_BUCKET`, `CONTROLADOR_BACKUP_KMS_KEY_ID`,
  `CONTROLADOR_BACKUP_OBJECT_LOCK_RETENTION_DAYS`.
- Optional `CONTROLADOR_AWS_REGION`, `CONTROLADOR_PG_DUMP_BIN`,
  `CONTROLADOR_PG_RESTORE_BIN`, `CONTROLADOR_PSQL_BIN`,
  `CONTROLADOR_POSTGRES_BACKUP_TIMEOUT_SECONDS`.

AWS credentials must come from an attached IAM role/workload identity or the
standard AWS credential provider chain. Do not save long-lived access keys in
the environment file. The role needs only the KMS encrypt/decrypt/data-key
permissions required by the configured key and the S3 multipart upload,
object-read and bucket-retention inspection permissions for the one backup
prefix. Restrict resource ARNs to the one bucket, prefix and KMS key.

The bucket must have versioning and Object Lock enabled at bucket creation.
Use COMPLIANCE retention as configured by the worker, block public access,
require TLS, and use SSE-KMS. Confirm key policy and role policy independently.

## AWS preflight before scheduling\n\nRun `python -m integration.aws_backup_preflight` with the worker identity and the protected environment. It performs read-only KMS, S3 Object Lock/versioning/SSE-KMS and STS identity checks. Accept only `READY_FOR_BACKUP_TEST`; `NOT_READY` or `FAILED` blocks scheduling. The report deliberately keeps `backup_restore_verified=false`: preflight is not a backup or restore drill.\n\n## Linux systemd installation

1. Install the application in a fixed virtual environment and install its
   production dependencies.
2. Create a dedicated non-login service account and private state/work
   directories owned by it.
3. Place the settings in `/etc/controlador/postgres-backup.env`, owned by
   root and readable only by root and the worker group (mode 0640). Keep
   database service/passfile files protected (normally mode 0600).
4. Install a service unit:

```ini
[Unit]
Description=Controlador PostgreSQL encrypted offsite backup
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=controlador-backup
Group=controlador-backup
WorkingDirectory=/opt/controlador-trade
EnvironmentFile=/etc/controlador/postgres-backup.env
ExecStart=/opt/controlador-trade/.venv/bin/python -m integration.postgres_backup_worker
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/controlador-backup /var/tmp/controlador-backup
```

5. Install a timer unit:

```ini
[Unit]
Description=Scheduled Controlador PostgreSQL backup

[Timer]
OnCalendar=*-*-* 02:15:00
Persistent=true
RandomizedDelaySec=10m
Unit=controlador-postgres-backup.service

[Install]
WantedBy=timers.target
```

6. Reload systemd, enable and start the timer, then verify
   `systemctl list-timers controlador-postgres-backup.timer`,
   `systemctl status controlador-postgres-backup.timer`, and the service
   journal. Confirm the schedule survives a host reboot.

## Windows Task Scheduler installation

1. Install the same fixed application environment and a dedicated Windows
   service identity with read access only to the protected configuration,
   PostgreSQL client files and application installation; grant modify access
   only to the worker state and temporary directories.
2. Store environment settings in a protected wrapper script or managed
   machine environment. Never embed passwords or AWS access keys in task
   arguments.
3. Create a scheduled task running:
   `<venv>\\Scripts\\python.exe -m integration.postgres_backup_worker`
   with the application directory as its working directory. Configure the task
   to run whether or not the user is logged in, use the dedicated identity,
   start on a fixed daily cadence, run after missed schedules, and do not start
   a second instance (the worker's OS lock is an additional guard).
4. Enable task history and centralize failure events. Verify last-run result,
   next-run time and reboot persistence.

## Acceptance evidence

Record the host identity, service/task name, schedule, deployed commit, IAM
role ARN (not credentials), S3 bucket ARN, KMS key ARN, retention mode/days,
backup ID, object version ID, SHA-256 and timestamps. Confirm the worker
returns `OFFSITE_BACKUP_CREATED`; that result explicitly says
`restore_drill=NOT_RUN` and is not a restore success.

Run two consecutive scheduled backups while the analyst application is
stopped. Verify two immutable object versions/keys, no plaintext dump remains
in the work directory, a concurrent invocation exits due to the lock, and a
deliberately failed run generates an operational alert. Then decrypt/download
one selected backup to a private staging directory, validate its archive list,
restore it into a separately provisioned empty isolated PostgreSQL database,
and compare required table counts and tenant-scoped sample records.

Do not enable PostgreSQL runtime flags or delete SQLite sources on the basis
of successful worker execution alone.
