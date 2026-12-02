from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any, Callable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from security.tenant_context import TenantContext, require_tenant_context


_NAMESPACE = "push-delivery-receipt:v1:"
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,256}$")


class TenantPushDeliveryReceiptService:
    """Durable, owner-scoped capability receipts for service-worker acknowledgements.

    The token is a short-lived bearer capability scoped to one tenant, subject,
    notification and device. It is not an authenticated user session and must
    never authorize any other application action.
    """

    def __init__(self, backend: Any, encryption_key_provider: Callable[[], bytes],
                 *, ttl_seconds: int = 7 * 24 * 60 * 60) -> None:
        if backend is None or getattr(backend, "production_durable", False) is not True:
            raise RuntimeError("production-durable tenant receipt storage is required")
        for method in ("get", "put"):
            if not callable(getattr(backend, method, None)):
                raise ValueError(f"receipt backend must implement {method}")
        if not callable(encryption_key_provider):
            raise ValueError("receipt encryption key provider is required")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 60 <= ttl_seconds <= 30 * 86400:
            raise ValueError("receipt TTL must be between 60 seconds and 30 days")
        self.backend = backend
        self._encryption_key_provider = encryption_key_provider
        self.ttl_seconds = ttl_seconds

    def _key(self) -> bytes:
        key = self._encryption_key_provider()
        if not isinstance(key, bytes) or len(key) != 32:
            raise RuntimeError("receipt encryption key must be exactly 256 secret-managed bits")
        return key

    @staticmethod
    def _record_key(notification_id: str, device_id: str) -> str:
        if not isinstance(notification_id, str) or not _ID.fullmatch(notification_id):
            raise ValueError("notification_id is invalid")
        if not isinstance(device_id, str) or not _ID.fullmatch(device_id):
            raise ValueError("device_id is invalid")
        digest = hashlib.sha256(
            json.dumps([notification_id, device_id], separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return _NAMESPACE + digest

    @staticmethod
    def _encode(value: dict[str, Any]) -> bytes:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"), allow_nan=False).encode("utf-8")

    @staticmethod
    def _b64(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")

    @staticmethod
    def _unb64(value: str) -> bytes:
        if not isinstance(value, str) or len(value) > 4096:
            raise ValueError("receipt token is invalid")
        return base64.urlsafe_b64decode(value + "=" * ((4 - len(value) % 4) % 4))

    def _token(self, claims: dict[str, Any]) -> str:
        key = self._key()
        plaintext = self._encode(claims)
        nonce = hmac.new(key, b"receipt-token-nonce:" + plaintext, hashlib.sha256).digest()[:12]
        ciphertext = AESGCM(key).encrypt(
            nonce, plaintext, b"controlador-push-receipt:v1"
        )
        return self._b64(nonce + ciphertext)

    def prepare(self, context: TenantContext, notification_id: str, device_id: str,
                *, created_at: float | None = None, now: float | None = None) -> str | None:
        owner = require_tenant_context(context)
        key = self._record_key(notification_id, device_id)
        current = time.time() if now is None else float(now)
        record = self.backend.get(owner, key)
        if isinstance(record, dict):
            if record.get("notification_id") != notification_id or record.get("device_id") != device_id:
                raise RuntimeError("stored push receipt is invalid")
            if record.get("status") == "SERVICE_WORKER_ACKNOWLEDGED":
                return None
        if created_at is None and isinstance(record, dict):
            issued_at = float(record.get("created_at", current))
        else:
            issued_at = current if created_at is None else float(created_at)
        if not (issued_at >= 0 and issued_at <= current + 60):
            raise ValueError("notification publication time is invalid")
        expires_at = int(issued_at + self.ttl_seconds)
        if current >= expires_at:
            raise ValueError("push receipt capability expired before dispatch")
        nonce_material = self._encode({
            "tenant_id": owner.tenant_id,
            "subject_id": owner.subject_id,
            "notification_id": notification_id,
            "device_id": device_id,
            "expires_at": expires_at,
        })
        nonce = self._b64(hmac.new(
            self._key(), b"receipt-nonce:" + nonce_material, hashlib.sha256
        ).digest())
        if record is None:
            record = {
                "version": 1,
                "notification_id": notification_id,
                "device_id": device_id,
                "nonce": nonce,
                "status": "PENDING",
                "created_at": issued_at,
                "expires_at": expires_at,
                "provider_accepted_at": None,
                "service_worker_acknowledged_at": None,
            }
            self.backend.put(owner, key, record)
        if not isinstance(record, dict) or record.get("notification_id") != notification_id or record.get("device_id") != device_id:
            raise RuntimeError("stored push receipt is invalid")
        if record.get("expires_at") != expires_at or not hmac.compare_digest(str(record.get("nonce", "")), nonce):
            raise ValueError("push receipt capability expired or publication identity changed")
        claims = {
            "v": 1,
            "tenant_id": owner.tenant_id,
            "subject_id": owner.subject_id,
            "notification_id": notification_id,
            "device_id": device_id,
            "nonce": record.get("nonce"),
            "exp": int(record.get("expires_at", 0)),
        }
        return self._token(claims)

    def mark_provider_accepted(self, context: TenantContext, notification_id: str,
                               device_id: str, *, now: float | None = None) -> bool:
        owner = require_tenant_context(context)
        key = self._record_key(notification_id, device_id)
        record = self.backend.get(owner, key)
        if not isinstance(record, dict):
            raise ValueError("push receipt was not prepared")
        if record.get("status") == "SERVICE_WORKER_ACKNOWLEDGED":
            return False
        if record.get("status") == "PROVIDER_ACCEPTED":
            return False
        if record.get("status") != "PENDING":
            raise ValueError("push receipt has an invalid state")
        record["status"] = "PROVIDER_ACCEPTED"
        record["provider_accepted_at"] = time.time() if now is None else float(now)
        self.backend.put(owner, key, record)
        return True

    def acknowledge(self, token: str, *, now: float | None = None) -> dict[str, Any]:
        if not isinstance(token, str) or not token or len(token) > 4096:
            raise ValueError("receipt token is invalid")
        try:
            encrypted = self._unb64(token)
            if len(encrypted) < 12 + 16:
                raise ValueError("receipt token is invalid")
            nonce, ciphertext = encrypted[:12], encrypted[12:]
            plaintext = AESGCM(self._key()).decrypt(
                nonce, ciphertext, b"controlador-push-receipt:v1"
            )
            claims = json.loads(plaintext.decode("utf-8"))
        except Exception as exc:
            raise PermissionError("receipt token is invalid or expired") from exc
        if not isinstance(claims, dict) or isinstance(claims.get("v"), bool) or claims.get("v") != 1:
            raise ValueError("receipt token is invalid")
        tenant_id, subject_id = claims.get("tenant_id"), claims.get("subject_id")
        notification_id, device_id = claims.get("notification_id"), claims.get("device_id")
        nonce, expires_at = claims.get("nonce"), claims.get("exp")
        if not all(isinstance(value, str) and value for value in
                   (tenant_id, subject_id, notification_id, device_id, nonce)):
            raise ValueError("receipt token claims are invalid")
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise ValueError("receipt token expiry is invalid")
        current = time.time() if now is None else float(now)
        if current >= expires_at:
            raise PermissionError("receipt token has expired")
        owner = TenantContext(tenant_id, subject_id)
        key = self._record_key(notification_id, device_id)
        record = self.backend.get(owner, key)
        if (
            not isinstance(record, dict)
            or not hmac.compare_digest(str(record.get("nonce", "")), nonce)
            or record.get("expires_at") != expires_at
        ):
            raise PermissionError("receipt does not match a pending device delivery")
        if record.get("status") == "SERVICE_WORKER_ACKNOWLEDGED":
            return {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": False}
        if record.get("status") not in {"PENDING", "PROVIDER_ACCEPTED"}:
            raise PermissionError("receipt is not eligible for acknowledgement")
        record["status"] = "SERVICE_WORKER_ACKNOWLEDGED"
        record["service_worker_acknowledged_at"] = current
        self.backend.put(owner, key, record)
        return {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": True}
