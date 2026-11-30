# PostgreSQL off-site backup worker

The worker is deliberately a one-shot process. Schedule it outside the analyst
application so backups continue when the web process is stopped.

## Required runtime configuration

Provide these values through the deployment secret manager or protected
environment file; never commit credentials:

- `CONTROLADOR_BACKUP_WORKER_STATE_DIR`: private directory for the exclusive worker lock.
- `CONTROLADOR_BACKUP_WORK_DIR`: private temporary dump directory.
- `CONTROLADOR_POSTGRES_BACKUP_SERVICE`: libpq service section for the source.
- `CONTROLADOR_POSTGRES_SERVICE_FILE`: private libpq service file; source section must use `sslmode=verify-full`.
- `CONTROLADOR_POSTGRES_PASSFILE`: private libpq passfile.
- `CONTROLADOR_POSTGRES_BACKUP_DATABASE_ID`: stable safe identifier, not a connection credential.
- `CONTROLADOR_BACKUP_S3_BUCKET`, `CONTROLADOR_BACKUP_KMS_KEY_ID`,
  `CONTROLADOR_BACKUP_OBJECT_LOCK_RETENTION_DAYS`, and optional
  `CONTROLADOR_AWS_REGION`.
- AWS workload identity must grant only the required KMS data-key and S3
  multipart/object-lock operations.

Optional utility overrides: `CONTROLADOR_PG_DUMP_BIN`,
`CONTROLADOR_PG_RESTORE_BIN`, `CONTROLADOR_PSQL_BIN`, and
`CONTROLADOR_POSTGRES_BACKUP_TIMEOUT_SECONDS`.

Run one cycle with:

```sh
python -m integration.postgres_backup_worker
```

The command returns non-zero on failure and emits a JSON receipt on success.
It writes a temporary PostgreSQL custom-format dump, validates it with
`pg_restore --list`, encrypts it with AES-256-GCM using a KMS-wrapped data
key, uploads it conditionally to S3 with Object Lock COMPLIANCE retention,
then removes the local plaintext dump and manifest. The worker does not
perform a restore drill.

## External scheduling

Example systemd timer (adapt paths and service account to deployment):

```ini
# /etc/systemd/system/controlador-postgres-backup.service
[Unit]
Description=Controlador PostgreSQL encrypted off-site backup
[Service]
Type=oneshot
User=controlador-backup
Group=controlador-backup
WorkingDirectory=/opt/controlador-trade
EnvironmentFile=/etc/controlador/postgres-backup.env
ExecStart=/opt/controlador-trade/.venv/bin/python -m integration.postgres_backup_worker
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/controlador-backup /var/tmp/controlador-backup
```

```ini
# /etc/systemd/system/controlador-postgres-backup.timer
[Unit]
Description=Daily Controlador PostgreSQL backup
[Timer]
OnCalendar=*-*-* 02:15:00 UTC
Persistent=true
RandomizedDelaySec=5m
[Install]
WantedBy=timers.target
```

Enable with `systemctl enable --now controlador-postgres-backup.timer`.
Confirm installation and operation using `systemctl list-timers` and
`journalctl -u controlador-postgres-backup.service`. Creating these files in
the repository does not install or activate the timer.

## Isolated restore

Provision a dedicated empty PostgreSQL database and a separate libpq service
entry. The restore API requires explicit source and target names, validates
TLS `verify-full`, checks that the target service resolves to the named
target, and refuses a target containing any non-system catalog objects.
It never creates, drops, truncates, or cleans a database.

Use `core.postgres_isolated_restore.restore_dump_to_isolated_database` only
with a verified staged dump and a separately provisioned restore target.
After restore, run application-level reconciliation and domain-specific
checks before treating the drill as passed. A successful `pg_restore` alone
is not a production recovery certification.

## Current operational boundary

The repository worker and systemd example are code/configuration only until
deployed with real AWS workload identity, an Object-Lock-enabled bucket, KMS
key, PostgreSQL TLS certificates, and an isolated restore target. No AWS
backup, external schedule, or production restore is claimed by a passing CI.
