"""PostgreSQL repositories for tenant-bound provider credential vaults.

The connection factory must target a shared durable PostgreSQL database. Every
owner-scoped transaction sets tenant and subject with transaction-local GUCs.
OAuth state consumption is delegated to a narrowly granted SECURITY DEFINER
function because the callback has only the opaque state, not an authenticated
tenant context. OAuth token envelopes are encrypted by the injected KMS cipher;
relay bearer tokens are never persisted, only SHA-256 digests.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context

_CONNECTION_ID = re.compile(r"^[a-f0-9]{32}$")
_PROVIDER_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


def _factory_ready(factory: Any) -> None:
    if not callable(factory):
        raise ValueError("connection_factory must be callable")
    if getattr(factory, "shared_database", False) is not True:
        raise RuntimeError("shared PostgreSQL provider attestation is required")
    if getattr(factory, "production_durable", False) is not True:
        raise RuntimeError("production durability attestation is required")


def _scope(connection: Any, owner: TenantContext) -> None:
    connection.execute(
        "SELECT set_config('app.tenant_id', %s, true), "
        "set_config('app.subject_id', %s, true)",
        (owner.tenant_id, owner.subject_id),
    )


def _owned_connection(registry: Any, owner: TenantContext, connection_id: str,
                      provider_id: str | None = None, *, allow_disconnected: bool = False):
    if not isinstance(connection_id, str) or not _CONNECTION_ID.fullmatch(connection_id):
        raise ValueError("connection_id inválido")
    account = next((item for item in registry.list_connections(owner)
                    if item.get("connection_id") == connection_id), None)
    if account is None:
        raise PermissionError("conexão não pertence a esta identidade")
    if provider_id is not None and account.get("provider_id") != provider_id:
        raise PermissionError("provedor não corresponde à conexão")
    allowed = {"PENDING", "CONNECTED"}
    if allow_disconnected:
        allowed.add("DISCONNECTED")
    if account.get("status") not in allowed:
        raise PermissionError("conexão não está habilitada para credenciais")
    return account


class PostgresOAuthStateVault:
    def __init__(self, connection_factory: Any, connections: Any, *,
                 allowed_providers: tuple[str, ...] = ("ctrader_open_api",),
                 ttl_seconds: int = 600) -> None:
        _factory_ready(connection_factory)
        if connections is None or not callable(getattr(connections, "list_connections", None)):
            raise ValueError("tenant provider connection registry is required")
        if not isinstance(allowed_providers, tuple) or not allowed_providers:
            raise ValueError("allowed_providers must be a non-empty tuple")
        if any(not isinstance(p, str) or not p for p in allowed_providers):
            raise ValueError("allowed provider identifiers are invalid")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 60 <= ttl_seconds <= 1800:
            raise ValueError("OAuth state TTL must be between 60 and 1800 seconds")
        self.connection_factory = connection_factory
        self.connections = connections
        self.allowed_providers = frozenset(allowed_providers)
        self.ttl_seconds = ttl_seconds

    @staticmethod
    def _digest(state: str) -> str:
        if not isinstance(state, str) or not 40 <= len(state) <= 256:
            raise ValueError("OAuth state inválido")
        return hashlib.sha256(state.encode("utf-8")).hexdigest()

    def issue(self, context: TenantContext, *, connection_id: str,
              provider_id: str) -> dict[str, Any]:
        owner = require_tenant_context(context)
        if provider_id not in self.allowed_providers:
            raise ValueError("OAuth provider não habilitado")
        account = _owned_connection(self.connections, owner, connection_id, provider_id)
        if account.get("status") != "PENDING":
            raise PermissionError("conexão OAuth pendente não pertence a esta identidade")
        state = secrets.token_urlsafe(48)
        digest = self._digest(state)
        now = datetime.now(timezone.utc)
        expires = now + timedelta(seconds=self.ttl_seconds)
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                db.execute(
                    "DELETE FROM controlador_oauth_states "
                    "WHERE expires_at < %s OR consumed_at IS NOT NULL",
                    (now,),
                )
                db.execute(
                    """INSERT INTO controlador_oauth_states
                       (state_hash, tenant_id, subject_id, connection_id, provider_id, expires_at)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (digest, owner.tenant_id, owner.subject_id, connection_id, provider_id, expires),
                )
        return {"state": state, "expires_at": expires.isoformat(), "state_reveal": "ONE_TIME"}

    def consume(self, state: str) -> tuple[TenantContext, str, str] | None:
        try:
            digest = self._digest(state)
        except ValueError:
            return None
        with self.connection_factory() as db:
            with db.transaction():
                row = db.execute(
                    "SELECT tenant_id, subject_id, connection_id, provider_id "
                    "FROM controlador_consume_oauth_state(%s)",
                    (digest,),
                ).fetchone()
        if row is None:
            return None
        return TenantContext(row[0], row[1]), row[2], row[3]


class PostgresOAuthTokenVault:
    def __init__(
        self, connection_factory: Any, connections: Any, cipher: Any,
        *, refresh_worker_connection_factory: Any | None = None,
    ) -> None:
        _factory_ready(connection_factory)
        if refresh_worker_connection_factory is not None:
            _factory_ready(refresh_worker_connection_factory)
        if connections is None or not callable(getattr(connections, "list_connections", None)):
            raise ValueError("tenant provider connection registry is required")
        if cipher is None or not callable(getattr(cipher, "encrypt", None)) or not callable(getattr(cipher, "decrypt", None)):
            raise ValueError("production KMS cipher with encrypt/decrypt is required")
        self.connection_factory = connection_factory
        self.refresh_worker_connection_factory = refresh_worker_connection_factory
        self.connections = connections
        self.cipher = cipher

    @staticmethod
    def _aad(owner: TenantContext, connection_id: str, provider_id: str) -> bytes:
        return json.dumps({
            "tenant_id": owner.tenant_id, "subject_id": owner.subject_id,
            "connection_id": connection_id, "provider_id": provider_id,
            "purpose": "broker-oauth-token-v1",
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")

    @staticmethod
    def _validate_tokens(token_set: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(token_set, Mapping):
            raise ValueError("token_set deve ser um objeto")
        access, refresh = token_set.get("access_token"), token_set.get("refresh_token")
        token_type = token_set.get("token_type", "Bearer")
        if not isinstance(access, str) or not access or len(access) > 16384:
            raise ValueError("access_token inválido")
        if refresh is not None and (not isinstance(refresh, str) or not refresh or len(refresh) > 16384):
            raise ValueError("refresh_token inválido")
        if not isinstance(token_type, str) or token_type.lower() != "bearer":
            raise ValueError("token_type não suportado")
        result = {"access_token": access, "token_type": "Bearer"}
        if refresh is not None:
            result["refresh_token"] = refresh
        return result

    def store(self, context: TenantContext, *, connection_id: str, provider_id: str,
              token_set: Mapping[str, Any], expires_at: str | None = None,
              scopes: tuple[str, ...] = ()) -> dict[str, Any]:
        owner = require_tenant_context(context)
        if not isinstance(provider_id, str) or not _PROVIDER_ID.fullmatch(provider_id):
            raise ValueError("provider_id inválido")
        _owned_connection(self.connections, owner, connection_id, provider_id)
        tokens = self._validate_tokens(token_set)
        expiry = None
        if expires_at is not None:
            if not isinstance(expires_at, str):
                raise ValueError("expires_at inválido")
            parsed = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("expires_at deve conter fuso horário")
            expiry = parsed.astimezone(timezone.utc)
        if not isinstance(scopes, (tuple, list)) or len(scopes) > 50:
            raise ValueError("scopes inválidos")
        clean_scopes = []
        for item in scopes:
            if not isinstance(item, str) or not item.strip() or len(item) > 128:
                raise ValueError("scope inválido")
            if item not in clean_scopes:
                clean_scopes.append(item)
        envelope = self.cipher.encrypt(
            json.dumps(tokens, separators=(",", ":"), sort_keys=True).encode("utf-8"),
            associated_data=self._aad(owner, connection_id, provider_id),
        )
        if not isinstance(envelope, Mapping):
            raise RuntimeError("KMS cipher returned an invalid envelope")
        key_id, ciphertext = envelope.get("key_id"), envelope.get("ciphertext")
        if not isinstance(key_id, str) or not key_id or len(key_id) > 256:
            raise RuntimeError("KMS key identifier missing")
        if not isinstance(ciphertext, bytes) or not ciphertext:
            raise RuntimeError("KMS ciphertext missing")
        now = datetime.now(timezone.utc)
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                db.execute(
                    """INSERT INTO controlador_oauth_tokens
                       (tenant_id,subject_id,connection_id,provider_id,key_id,ciphertext,
                        expires_at,scopes,updated_at,revoked_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,NULL)
                       ON CONFLICT (tenant_id,subject_id,connection_id) DO UPDATE SET
                         provider_id=EXCLUDED.provider_id,key_id=EXCLUDED.key_id,
                         ciphertext=EXCLUDED.ciphertext,expires_at=EXCLUDED.expires_at,
                         scopes=EXCLUDED.scopes,updated_at=EXCLUDED.updated_at,revoked_at=NULL""",
                    (owner.tenant_id, owner.subject_id, connection_id, provider_id,
                     key_id, ciphertext, expiry, json.dumps(clean_scopes), now),
                )
        return {"connection_id": connection_id, "provider_id": provider_id,
                "status": "STORED_ENCRYPTED", "expires_at": expiry.isoformat() if expiry else None,
                "scopes": clean_scopes, "updated_at": now.isoformat(),
                "secret_material_returned": False, "execution_authorized": False}

    def _load(self, owner: TenantContext, connection_id: str):
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                return db.execute(
                    """SELECT provider_id,key_id,ciphertext,expires_at,scopes,revoked_at
                       FROM controlador_oauth_tokens
                       WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s""",
                    (owner.tenant_id, owner.subject_id, connection_id),
                ).fetchone()

    def resolve(self, context: TenantContext, connection_id: str, *,
                allow_expired_access_for_refresh: bool = False) -> dict[str, Any] | None:
        owner = require_tenant_context(context)
        account = _owned_connection(self.connections, owner, connection_id, allow_disconnected=True)
        if account.get("status") == "DISCONNECTED":
            return None
        row = self._load(owner, connection_id)
        if row is None or row[5] is not None or row[0] != account.get("provider_id"):
            return None
        expiry = row[3]
        if expiry is not None:
            if expiry.tzinfo is None or (expiry <= datetime.now(timezone.utc) and not allow_expired_access_for_refresh):
                return None
        try:
            plaintext = self.cipher.decrypt(
                bytes(row[2]), key_id=row[1],
                associated_data=self._aad(owner, connection_id, row[0]),
            )
            tokens = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise RuntimeError("OAuth token envelope could not be authenticated/decrypted") from exc
        if not isinstance(tokens, dict):
            raise RuntimeError("decrypted OAuth token payload is malformed")
        return {**tokens, "provider_id": row[0], "connection_id": connection_id,
                "scopes": row[4], "expires_at": expiry.isoformat() if expiry else None}

    def list_refresh_owners(self, *, limit: int = 100) -> list[TenantContext]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        # This internal worker enumeration needs a dedicated narrowly scoped
        # database grant; it never returns credential material.
        worker_factory = self.refresh_worker_connection_factory
        if not callable(worker_factory):
            raise RuntimeError(
                "OAuth refresh-owner enumeration requires a dedicated worker connection factory"
            )
        with worker_factory() as db:
            rows = db.execute(
                """SELECT tenant_id,subject_id FROM controlador_list_oauth_refresh_owners(%s)""", (limit,)
            ).fetchall()
        if len(rows) > limit:
            raise RuntimeError("OAuth refresh owner capacity exceeded; refusing partial startup")
        owners = []
        for tenant_id, subject_id in rows:
            owner = TenantContext(tenant_id, subject_id)
            accounts = self.connections.list_connections(owner)
            with self.connection_factory() as db:
                with db.transaction():
                    _scope(db, owner)
                    token_ids = {r[0] for r in db.execute(
                        """SELECT connection_id FROM controlador_oauth_tokens
                           WHERE tenant_id=%s AND subject_id=%s AND provider_id='ctrader_open_api'
                           AND revoked_at IS NULL""", (tenant_id, subject_id)
                    ).fetchall()}
            if any(a.get("connection_id") in token_ids and
                   a.get("provider_id") == "ctrader_open_api" and
                   a.get("status") in {"PENDING", "CONNECTED"} for a in accounts):
                owners.append(owner)
        return owners

    def refresh_candidates(self, context: TenantContext, *, within_seconds: int = 900,
                           limit: int = 100) -> list[dict[str, Any]]:
        owner = require_tenant_context(context)
        if isinstance(within_seconds, bool) or not isinstance(within_seconds, int) or not 1 <= within_seconds <= 86400:
            raise ValueError("within_seconds must be between 1 and 86400")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        cutoff = datetime.now(timezone.utc) + timedelta(seconds=within_seconds)
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                rows = db.execute(
                    """SELECT connection_id,provider_id,expires_at
                       FROM controlador_oauth_tokens
                       WHERE tenant_id=%s AND subject_id=%s AND revoked_at IS NULL
                         AND expires_at IS NOT NULL AND expires_at <= %s
                       ORDER BY expires_at LIMIT %s""",
                    (owner.tenant_id, owner.subject_id, cutoff, limit),
                ).fetchall()
        owned = {a.get("connection_id"): a for a in self.connections.list_connections(owner)}
        return [{"connection_id": r[0], "provider_id": r[1],
                 "expires_at": r[2].isoformat()} for r in rows
                if r[0] in owned and owned[r[0]].get("provider_id") == r[1]
                and owned[r[0]].get("status") in {"PENDING", "CONNECTED"}]

    def revoke(self, context: TenantContext, connection_id: str) -> bool:
        owner = require_tenant_context(context)
        _owned_connection(self.connections, owner, connection_id, allow_disconnected=True)
        now = datetime.now(timezone.utc)
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                cur = db.execute(
                    """UPDATE controlador_oauth_tokens
                       SET revoked_at=%s,ciphertext=decode('00','hex'),updated_at=%s
                       WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                         AND revoked_at IS NULL""",
                    (now, now, owner.tenant_id, owner.subject_id, connection_id),
                )
                return cur.rowcount == 1


class PostgresMT5RelayTokenVault:
    def __init__(self, connection_factory: Any, connections: Any) -> None:
        _factory_ready(connection_factory)
        if connections is None or not callable(getattr(connections, "list_connections", None)):
            raise ValueError("tenant provider connection registry is required")
        self.connection_factory = connection_factory
        self.connections = connections

    @staticmethod
    def _hash(token: str) -> str:
        if not isinstance(token, str) or not 40 <= len(token) <= 256:
            raise ValueError("token MT5 inválido")
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(self, context: TenantContext, connection_id: str) -> dict[str, str]:
        owner = require_tenant_context(context)
        account = _owned_connection(self.connections, owner, connection_id, "mt5_relay")
        if account.get("status") != "PENDING":
            raise PermissionError("conexão MT5 pendente não encontrada")
        token, source_id = secrets.token_urlsafe(48), "mt5_" + secrets.token_hex(16)
        digest = self._hash(token)
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                # Serialize rotations for the same owner/connection across processes.
                lock_key = f"{owner.tenant_id}\\0{owner.subject_id}\\0{connection_id}"
                db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (lock_key,),
                )
                db.execute(
                    """UPDATE controlador_mt5_relay_tokens SET revoked_at=CURRENT_TIMESTAMP
                       WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                         AND revoked_at IS NULL""",
                    (owner.tenant_id, owner.subject_id, connection_id),
                )
                db.execute(
                    """INSERT INTO controlador_mt5_relay_tokens
                       (token_hash,tenant_id,subject_id,connection_id,source_id)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (digest, owner.tenant_id, owner.subject_id, connection_id, source_id),
                )
        return {"relay_token": token, "source_id": source_id}

    def resolve(self, token: str):
        digest = self._hash(token)
        # Runtime relay authentication has no tenant context yet. A narrowly
        # scoped query grant or SECURITY DEFINER resolver must be used. This
        # method expects the connection factory's runtime role to have SELECT
        # on this table; RLS intentionally returns no rows without tenant GUCs.
        # Production deployments should replace this path with the resolver
        # function and grant described in the migration contract.
        with self.connection_factory() as db:
            row = db.execute(
                """SELECT tenant_id,subject_id,connection_id
                   FROM controlador_resolve_mt5_relay_token(%s)""", (digest,)
            ).fetchone()
        if row is None:
            return None
        return TenantContext(row[0], row[1]), row[2]

    def source_id(self, context: TenantContext, connection_id: str) -> str:
        owner = require_tenant_context(context)
        _owned_connection(self.connections, owner, connection_id, "mt5_relay")
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                row = db.execute(
                    """SELECT source_id FROM controlador_mt5_relay_tokens
                       WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                         AND revoked_at IS NULL""",
                    (owner.tenant_id, owner.subject_id, connection_id),
                ).fetchone()
        if row is None:
            raise PermissionError("origem MT5 não provisionada para esta conexão")
        return row[0]

    def revoke(self, context: TenantContext, connection_id: str) -> bool:
        owner = require_tenant_context(context)
        _owned_connection(self.connections, owner, connection_id, "mt5_relay")
        with self.connection_factory() as db:
            with db.transaction():
                _scope(db, owner)
                cur = db.execute(
                    """UPDATE controlador_mt5_relay_tokens SET revoked_at=CURRENT_TIMESTAMP
                       WHERE tenant_id=%s AND subject_id=%s AND connection_id=%s
                         AND revoked_at IS NULL""",
                    (owner.tenant_id, owner.subject_id, connection_id),
                )
                return cur.rowcount > 0
