"""Secret-safe export/import tooling for the three provider credential vaults.

The archive contains only OAuth state digests, already-encrypted OAuth token
envelopes, and MT5 relay token digests. It never resolves or exports plaintext
credentials. Import is owner-scoped through PostgreSQL RLS and defaults to a
transactional dry run.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

_FORMAT = "controlador-provider-credential-vault-export-v1"
_MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
_TABLES = ("oauth_states", "oauth_tokens", "mt5_relay_tokens")
_HASH = re.compile(r"^[0-9a-f]{64}$")
_CONNECTION = re.compile(r"^[a-f0-9]{32}$")
_SOURCE = re.compile(r"^mt5_[a-f0-9]{32}$")


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _timestamp(value: Any, *, nullable: bool = False, assume_utc: bool = False) -> datetime | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError("timestamp ausente ou inválido no cofre SQLite")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        if not assume_utc:
            raise ValueError("timestamp SQLite sem fuso horário; exportação interrompida")
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class _DryRunRollback(Exception):
    """Internal sentinel used to roll back a validated dry-run transaction."""


def _snapshot(source_path: str | Path, target_path: Path) -> str:
    source = Path(source_path)
    if source.is_symlink() or not source.is_file():
        raise ValueError("arquivo SQLite ausente, não regular ou link simbólico")
    source_uri = source.resolve(strict=True).as_uri() + "?mode=ro"
    src = sqlite3.connect(source_uri, uri=True, timeout=10)
    dst = sqlite3.connect(target_path)
    try:
        result = src.execute("PRAGMA quick_check").fetchone()
        if not result or result[0] != "ok":
            raise RuntimeError("integridade SQLite falhou; exportação bloqueada")
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    return _sha256(target_path.read_bytes())


def _rows(snapshot: Path, table: str) -> list[dict[str, Any]]:
    db = sqlite3.connect(f"{snapshot.resolve().as_uri()}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        source_tables = {
            "oauth_states": "tenant_oauth_states",
            "oauth_tokens": "tenant_oauth_tokens",
            "mt5_relay_tokens": "tenant_mt5_relay_tokens",
        }
        source_table = source_tables[table]
        columns = {row[1] for row in db.execute(f"PRAGMA table_info({source_table})")}
        expected = {
            "oauth_states": {"state_hash", "tenant_id", "subject_id", "connection_id",
                             "provider_id", "expires_at", "consumed_at"},
            "oauth_tokens": {"tenant_id", "subject_id", "connection_id", "provider_id",
                             "key_id", "ciphertext_b64", "expires_at", "scopes_json",
                             "updated_at", "revoked_at"},
            "mt5_relay_tokens": {"token_hash", "tenant_id", "subject_id", "connection_id",
                                 "source_id", "created_at", "revoked"},
        }[table]
        if not expected.issubset(columns):
            raise RuntimeError(f"schema SQLite incompleto: {source_table}")
        return [dict(row) for row in db.execute(f"SELECT * FROM {source_table}")]
    finally:
        db.close()


def export_provider_credential_vaults(
    *, oauth_state_db: str | Path, oauth_token_db: str | Path,
    mt5_relay_db: str | Path, output_archive: str | Path,
    signing_key: bytes, signing_key_id: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create a new exclusive ZIP archive with immutable SQLite snapshot hashes."""
    if not isinstance(signing_key, bytes) or len(signing_key) < 32:
        raise ValueError("chave HMAC de assinatura deve ter pelo menos 32 bytes")
    if not isinstance(signing_key_id, str) or not signing_key_id or len(signing_key_id) > 128:
        raise ValueError("identificador da chave de assinatura inválido")
    output = Path(output_archive)
    if output.exists() or output.is_symlink():
        raise FileExistsError("o arquivo de exportação já existe ou é link simbólico")
    output.parent.mkdir(parents=True, exist_ok=True)
    observed_at = now or datetime.now(timezone.utc)
    if observed_at.tzinfo is None:
        raise ValueError("now deve conter fuso horário")
    observed_at = observed_at.astimezone(timezone.utc)
    records: list[dict[str, Any]] = []
    sources = {}
    skipped = {"oauth_states_consumed": 0, "oauth_states_expired": 0}
    with tempfile.TemporaryDirectory(prefix="credential-vault-export-") as temp:
        root = Path(temp)
        paths = {
            "oauth_states": Path(oauth_state_db),
            "oauth_tokens": Path(oauth_token_db),
            "mt5_relay_tokens": Path(mt5_relay_db),
        }
        for table, source in paths.items():
            snap = root / f"{table}.sqlite3"
            snapshot_hash = _snapshot(source, snap)
            with sqlite3.connect(snap) as snapshot_db:
                schema_version = snapshot_db.execute("PRAGMA user_version").fetchone()[0]
            sources[table] = {
                "snapshot_sha256": snapshot_hash,
                "snapshot_size_bytes": snap.stat().st_size,
                "schema_version": schema_version,
            }
            for raw in _rows(snap, table):
                if (not isinstance(raw.get("tenant_id"), str) or not raw["tenant_id"]
                        or not isinstance(raw.get("subject_id"), str) or not raw["subject_id"]):
                    raise ValueError(f"owner inválido em {table}; exportação interrompida")
                if table == "oauth_states":
                    if raw["consumed_at"] is not None:
                        skipped["oauth_states_consumed"] += 1
                        continue
                    expires = _timestamp(raw["expires_at"])
                    if expires <= observed_at:
                        skipped["oauth_states_expired"] += 1
                        continue
                    if not _HASH.fullmatch(raw["state_hash"]):
                        raise ValueError("digest OAuth state inválido")
                    if not _CONNECTION.fullmatch(raw["connection_id"]):
                        raise ValueError("connection_id inválido no OAuth state")
                    record = {
                        "table": table, "state_hash": raw["state_hash"],
                        "tenant_id": raw["tenant_id"], "subject_id": raw["subject_id"],
                        "connection_id": raw["connection_id"], "provider_id": raw["provider_id"],
                        "expires_at": expires.isoformat(), "consumed_at": None,
                    }
                elif table == "oauth_tokens":
                    if not _CONNECTION.fullmatch(raw["connection_id"]):
                        raise ValueError("connection_id inválido no OAuth token")
                    if not isinstance(raw["key_id"], str) or not raw["key_id"]:
                        raise ValueError("KMS key_id ausente no OAuth token")
                    ciphertext = base64.b64decode(raw["ciphertext_b64"], validate=True)
                    if not ciphertext:
                        raise ValueError("ciphertext vazio no OAuth token")
                    scopes = json.loads(raw["scopes_json"])
                    if not isinstance(scopes, list) or any(not isinstance(s, str) for s in scopes):
                        raise ValueError("scopes inválidos no OAuth token")
                    record = {
                        "table": table, "tenant_id": raw["tenant_id"],
                        "subject_id": raw["subject_id"], "connection_id": raw["connection_id"],
                        "provider_id": raw["provider_id"], "key_id": raw["key_id"],
                        "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
                        "expires_at": _timestamp(raw["expires_at"], nullable=True).isoformat()
                            if raw["expires_at"] is not None else None,
                        "scopes": scopes, "updated_at": _timestamp(raw["updated_at"]).isoformat(),
                        "revoked_at": _timestamp(raw["revoked_at"], nullable=True).isoformat()
                            if raw["revoked_at"] is not None else None,
                    }
                else:
                    if not _HASH.fullmatch(raw["token_hash"]):
                        raise ValueError("hash do relay MT5 inválido")
                    if not _CONNECTION.fullmatch(raw["connection_id"]):
                        raise ValueError("connection_id inválido no relay MT5")
                    if not _SOURCE.fullmatch(raw["source_id"]):
                        raise ValueError("source_id inválido no relay MT5")
                    record = {
                        "table": table, "token_hash": raw["token_hash"],
                        "tenant_id": raw["tenant_id"], "subject_id": raw["subject_id"],
                        "connection_id": raw["connection_id"], "source_id": raw["source_id"],
                        "created_at": _timestamp(raw["created_at"], assume_utc=True).isoformat(),
                        # Legacy SQLite stores only a boolean, not a revocation timestamp.
                        # Preserve revoked state using the archive observation time.
                        "revoked_at": observed_at.isoformat() if bool(raw["revoked"]) else None,
                    }
                records.append(record)

    records.sort(key=lambda row: (row["table"], row.get("tenant_id", ""),
                                  row.get("subject_id", ""), row.get("connection_id", ""),
                                  row.get("state_hash", row.get("token_hash", ""))))
    owner_summary: dict[str, dict[str, Any]] = {}
    table_counts = {table: 0 for table in _TABLES}
    for record in records:
        table_counts[record["table"]] += 1
        owner_key = json.dumps([record.get("tenant_id"), record.get("subject_id")], separators=(",", ":"))
        owner_summary.setdefault(owner_key, {table: 0 for table in _TABLES})
        owner_summary[owner_key][record["table"]] += 1
    owner_checksums = {}
    for owner, _counts in sorted(owner_summary.items()):
        owner_records = [r for r in records
                         if json.dumps([r.get("tenant_id"), r.get("subject_id")], separators=(",", ":")) == owner]
        owner_checksums[owner] = _sha256(_canonical(owner_records))
    payload = _canonical(records)
    manifest = {
        "format": _FORMAT, "created_at": observed_at.isoformat(),
        "source_snapshots": sources, "table_row_counts": table_counts,
        "skipped": skipped, "owner_row_counts": owner_summary,
        "owner_payload_sha256": owner_checksums,
        "records_sha256": _sha256(payload), "records_size_bytes": len(payload),
        "secret_policy": {
            "oauth_state": "SHA256_DIGEST_ONLY",
            "oauth_tokens": "CIPHERTEXT_AND_KEY_ID_ONLY",
            "mt5_relay": "SHA256_DIGEST_ONLY",
            "plaintext_credentials_exported": False,
        },
    }
    manifest["signature_key_id"] = signing_key_id
    signature_payload = _canonical(manifest) + b"\\0" + payload
    manifest["signature_hmac_sha256"] = hmac.new(
        signing_key, signature_payload, hashlib.sha256
    ).hexdigest()
    manifest_bytes = _canonical(manifest)
    with zipfile.ZipFile(output, mode="x", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", manifest_bytes)
        archive.writestr("records.json", payload)
    try:
        os.chmod(output, 0o600)
    except OSError:
        pass
    return {
        "archive_path": str(output), "archive_sha256": _sha256(output.read_bytes()),
        "archive_size_bytes": output.stat().st_size, "table_row_counts": table_counts,
        "skipped": skipped, "owner_count": len(owner_summary),
        "plaintext_credentials_exported": False,
    }


def import_provider_credential_archive(
    *, archive_path: str | Path, connection_factory: Callable[[], Any],
    dry_run: bool = True, key_id_validator: Callable[[str], bool] | None = None,
    verification_keys: Mapping[str, bytes] | None = None,
) -> dict[str, Any]:
    """Import encrypted/digest-only rows under owner RLS; dry-run is the default."""
    archive_path = Path(archive_path)
    if archive_path.is_symlink() or not archive_path.is_file():
        raise ValueError("arquivo de importação ausente ou não regular")
    if archive_path.stat().st_size > _MAX_ARCHIVE_BYTES:
        raise ValueError("arquivo de importação excede o limite")
    if not callable(connection_factory):
        raise ValueError("connection_factory inválida")
    with zipfile.ZipFile(archive_path, "r") as archive:
        if set(archive.namelist()) != {"manifest.json", "records.json"}:
            raise ValueError("conteúdo inesperado no arquivo de migração")
        if any(archive.getinfo(name).file_size > _MAX_ARCHIVE_BYTES
               for name in ("manifest.json", "records.json")):
            raise ValueError("conteúdo descompactado excede o limite")
        manifest_bytes = archive.read("manifest.json")
        records_bytes = archive.read("records.json")
    manifest = json.loads(manifest_bytes)
    records = json.loads(records_bytes)
    if not isinstance(manifest, dict) or not isinstance(records, list):
        raise ValueError("manifest ou lista de registros inválidos")
    signature = manifest.get("signature_hmac_sha256")
    signature_key_id = manifest.get("signature_key_id")
    if not isinstance(signature_key_id, str) or not signature_key_id:
        raise ValueError("identificador da chave de assinatura inválido")
    verification_key = verification_keys.get(signature_key_id) if isinstance(verification_keys, Mapping) else None
    if not isinstance(verification_key, bytes) or len(verification_key) < 32:
        raise ValueError("chave de verificação da assinatura do arquivo não fornecida")
    unsigned_manifest = dict(manifest)
    unsigned_manifest.pop("signature_hmac_sha256", None)
    expected_signature = hmac.new(
        verification_key, _canonical(unsigned_manifest) + b"\\0" + records_bytes,
        hashlib.sha256,
    ).hexdigest()
    if not isinstance(signature, str) or not hmac.compare_digest(signature, expected_signature):
        raise ValueError("assinatura do arquivo de migração inválida")
    if manifest.get("format") != _FORMAT or not isinstance(records, list):
        raise ValueError("formato de migração não suportado")
    if _sha256(records_bytes) != manifest.get("records_sha256"):
        raise ValueError("checksum do payload não confere")
    if len(records_bytes) != manifest.get("records_size_bytes"):
        raise ValueError("tamanho do payload não confere")
    if manifest.get("secret_policy", {}).get("plaintext_credentials_exported") is not False:
        raise ValueError("política de segredos inválida")
    expected_counts = {table: 0 for table in _TABLES}
    owner_groups: dict[str, list[dict[str, Any]]] = {}
    for item in records:
        if not isinstance(item, dict) or item.get("table") not in _TABLES:
            raise ValueError("registro inválido no arquivo")
        owner_key = json.dumps([item.get("tenant_id"), item.get("subject_id")], separators=(",", ":"))
        owner_groups.setdefault(owner_key, []).append(item)
        expected_counts[item["table"]] += 1
    if expected_counts != manifest.get("table_row_counts"):
        raise ValueError("contagem de registros não confere com o manifesto")
    expected_owner_counts = {}
    expected_owner_hashes = {}
    for owner_key, owner_records in owner_groups.items():
        expected_owner_counts[owner_key] = {table: sum(1 for row in owner_records if row["table"] == table)
                                            for table in _TABLES}
        expected_owner_hashes[owner_key] = _sha256(_canonical(owner_records))
    if expected_owner_counts != manifest.get("owner_row_counts"):
        raise ValueError("contagem por owner não confere com o manifesto")
    if expected_owner_hashes != manifest.get("owner_payload_sha256"):
        raise ValueError("checksum por owner não confere com o manifesto")
    key_ids = sorted({r["key_id"] for r in records if r.get("table") == "oauth_tokens"})
    if not dry_run and not callable(key_id_validator):
        raise RuntimeError("importação efetiva exige validação KMS de todas as versões de chave")
    if key_id_validator is not None:
        for key_id in key_ids:
            if key_id_validator(key_id) is not True:
                raise RuntimeError("KMS não confirmou disponibilidade de uma versão de chave")
    counts = {table: 0 for table in _TABLES}
    inserted = {table: 0 for table in _TABLES}
    existing = {table: 0 for table in _TABLES}
    connection = connection_factory()
    try:
        try:
            with connection.transaction():
                for record in records:
                    table = record.get("table")
                    if table not in _TABLES:
                        raise ValueError("tabela desconhecida no arquivo")
                    owner_tenant, owner_subject = record.get("tenant_id"), record.get("subject_id")
                    if not isinstance(owner_tenant, str) or not owner_tenant or not isinstance(owner_subject, str) or not owner_subject:
                        raise ValueError("owner inválido no arquivo")
                    connection.execute(
                        "SELECT set_config('app.tenant_id', %s, true), "
                        "set_config('app.subject_id', %s, true)",
                        (owner_tenant, owner_subject),
                    )
                    if table == "oauth_states":
                        params = (record["state_hash"], owner_tenant, owner_subject,
                                  record["connection_id"], record["provider_id"],
                                  _timestamp(record["expires_at"]))
                        result = connection.execute(
                            """INSERT INTO controlador_oauth_states
                               (state_hash,tenant_id,subject_id,connection_id,provider_id,expires_at,consumed_at)
                               VALUES (%s,%s,%s,%s,%s,%s,NULL) ON CONFLICT DO NOTHING""", params)
                        key = record["state_hash"]
                        select_sql = ("SELECT state_hash,tenant_id,subject_id,connection_id,provider_id,expires_at,consumed_at "
                                      "FROM controlador_oauth_states WHERE state_hash=%s")
                        expected = params + (None,)
                    elif table == "oauth_tokens":
                        ciphertext = base64.b64decode(record["ciphertext_b64"], validate=True)
                        params = (owner_tenant, owner_subject, record["connection_id"],
                                  record["provider_id"], record["key_id"], ciphertext,
                                  _timestamp(record["expires_at"], nullable=True),
                                  json.dumps(record["scopes"]), _timestamp(record["updated_at"]),
                                  _timestamp(record["revoked_at"], nullable=True))
                        result = connection.execute(
                            """INSERT INTO controlador_oauth_tokens
                               (tenant_id,subject_id,connection_id,provider_id,key_id,ciphertext,
                                expires_at,scopes,updated_at,revoked_at)
                               VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s)
                               ON CONFLICT DO NOTHING""", params)
                        key = record["connection_id"]
                        select_sql = ("SELECT tenant_id,subject_id,connection_id,provider_id,key_id,"
                                      "ciphertext,expires_at,scopes,updated_at,revoked_at "
                                      "FROM controlador_oauth_tokens WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s")
                        expected = params
                    else:
                        params = (record["token_hash"], owner_tenant, owner_subject,
                                  record["connection_id"], record["source_id"],
                                  _timestamp(record["created_at"]), _timestamp(record["revoked_at"], nullable=True))
                        result = connection.execute(
                            """INSERT INTO controlador_mt5_relay_tokens
                               (token_hash,tenant_id,subject_id,connection_id,source_id,created_at,revoked_at)
                               VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""", params)
                        key = record["token_hash"]
                        select_sql = ("SELECT token_hash,tenant_id,subject_id,connection_id,source_id,created_at,revoked_at "
                                      "FROM controlador_mt5_relay_tokens WHERE token_hash=%s")
                        expected = params
                    counts[table] += 1
                    if result.rowcount == 1:
                        inserted[table] += 1
                    else:
                        lookup_params = (owner_tenant, owner_subject, record["connection_id"]) if table == "oauth_tokens" else (key,)
                        existing_row = connection.execute(select_sql, lookup_params).fetchone()
                        if existing_row is None:
                            raise RuntimeError("conflito de chave ou isolamento RLS durante importação")
                        existing[table] += 1
                        normalized = tuple(existing_row)
                        if table == "oauth_tokens":
                            values = list(normalized)
                            values[7] = json.dumps(values[7], sort_keys=True, separators=(",", ":"))
                            expected_values = list(expected)
                            expected_values[7] = json.dumps(record["scopes"], sort_keys=True, separators=(",", ":"))
                            if tuple(values) != tuple(expected_values):
                                raise RuntimeError("conflito de envelope OAuth; importação abortada")
                        elif normalized != expected:
                            raise RuntimeError("conflito de dados no cofre; importação abortada")
                if dry_run:
                    raise _DryRunRollback()
        except _DryRunRollback:
            pass
    finally:
        connection.close()
    return {
        "status": "DRY_RUN_VALIDATED" if dry_run else "IMPORTED",
        "rows_seen": counts, "rows_inserted": inserted, "rows_already_identical": existing,
        "plaintext_credentials_imported": False,
        "kms_key_versions_verified": bool(key_ids) and callable(key_id_validator),
        "archive_sha256": _sha256(archive_path.read_bytes()),
    }
