from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from typing import Any, Callable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


_NAMESPACE = "push-delivery-receipt:v1:"
_ID = re.compile(r"^[A-Za-z0-9._:-]{1,256}$")
_EVENT_LIMIT = 3


class TenantPushDeliveryReceiptService:
    """Append-only, owner-scoped receipt events for service-worker acknowledgements.

    Receipt state is stored through the tenant backend's atomic list primitive.
    This prevents concurrent provider/ACK workers from overwriting a later
    acknowledgement with an earlier provider-accepted state.
    """

    def __init__(self, backend: Any, encryption_key_provider: Callable[[], bytes],
                 *, ttl_seconds: int = 7 * 24 * 60 * 60) -> None:
        if backend is None or getattr(backend, "production_durable", False) is not True:
            raise RuntimeError("production-durable tenant receipt storage is required")
        for method in ("get", "append_unique_list_item", "list_keys", "delete"):
            if not callable(getattr(backend, method, None)):
                raise ValueError(f"receipt backend must implement {method}")
        if not callable(encryption_key_provider):
            raise ValueError("receipt encryption key provider is required")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 60 <= ttl_seconds <= 30 * 86400:
            raise ValueError("receipt TTL must be between 60 seconds and 30 days")
        self.backend = backend
        self._encryption_key_provider = encryption_key_provider
        self.ttl_seconds = ttl_seconds

    def verify_readiness(self) -> dict[str, Any]:
        """Fetch the secret-managed key and prove durable receipt storage is available."""
        self._key()
        return {
            "backend_durable": getattr(self.backend, "production_durable", False) is True,
            "encryption_key_available": True,
            "device_ack_storage": "READY",
            "execution_authorized": False,
        }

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
        # A keyed synthetic nonce keeps retries for the same claims stable.
        # Distinct claim payloads receive distinct nonces under the secret key.
        nonce = hmac.new(key, b"receipt-token-nonce:" + plaintext, hashlib.sha256).digest()[:12]
        ciphertext = AESGCM(key).encrypt(
            nonce, plaintext, b"controlador-push-receipt:v1"
        )
        return self._b64(nonce + ciphertext)

    def _events(self, owner: TenantContext, key: str) -> list[dict[str, Any]]:
        events = self.backend.get(owner, key)
        if events is None:
            return []
        if not isinstance(events, list) or any(not isinstance(item, dict) for item in events):
            raise RuntimeError("stored push receipt event list is invalid")
        return events

    def _append(self, owner: TenantContext, key: str, event: dict[str, Any]) -> bool:
        return self.backend.append_unique_list_item(
            owner, key, event, unique_field="event_id", limit=_EVENT_LIMIT
        )

    @staticmethod
    def _event(events: list[dict[str, Any]], event_id: str) -> dict[str, Any] | None:
        return next((item for item in events if item.get("event_id") == event_id), None)

    def prepare(self, context: TenantContext, notification_id: str, device_id: str,
                *, created_at: float | None = None, now: float | None = None) -> str | None:
        owner = require_tenant_context(context)
        key = self._record_key(notification_id, device_id)
        current = time.time() if now is None else float(now)
        events = self._events(owner, key)
        prepared = self._event(events, "prepared")
        if self._event(events, "device-acknowledged") is not None:
            if prepared is None:
                raise RuntimeError("acknowledged push receipt has no preparation event")
            return None

        if prepared is not None and created_at is None:
            issued_at = float(prepared.get("created_at", current))
            expires_at = int(prepared.get("expires_at", 0))
            nonce = str(prepared.get("nonce", ""))
        else:
            issued_at = current if created_at is None else float(created_at)
            if not (issued_at >= 0 and issued_at <= current + 60):
                raise ValueError("notification publication time is invalid")
            expires_at = int(issued_at + self.ttl_seconds)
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
            if prepared is None:
                self._append(owner, key, {
                    "event_id": "prepared",
                    "status": "PENDING",
                    "notification_id": notification_id,
                    "device_id": device_id,
                    "nonce": nonce,
                    "created_at": issued_at,
                    "expires_at": expires_at,
                })
                # A concurrent dispatcher may have won the append. Always
                # read back the canonical event before producing a capability.
                events = self._events(owner, key)
                prepared = self._event(events, "prepared")
                if prepared is None:
                    raise RuntimeError("push receipt preparation was not persisted")
                if created_at is None:
                    issued_at = float(prepared.get("created_at", current))
                    expires_at = int(prepared.get("expires_at", 0))
                    nonce = str(prepared.get("nonce", ""))
                elif (
                    prepared.get("expires_at") != expires_at
                    or not hmac.compare_digest(str(prepared.get("nonce", "")), nonce)
                ):
                    raise RuntimeError("concurrent push receipt identity mismatch")

        if (
            prepared is None
            or prepared.get("expires_at") != expires_at
            or not hmac.compare_digest(str(prepared.get("nonce", "")), nonce)
        ):
            raise RuntimeError("stored push receipt does not match the notification publication")
        if current >= expires_at:
            raise ValueError("push receipt capability expired before dispatch")
        if not nonce:
            raise RuntimeError("stored push receipt nonce is invalid")
        claims = {
            "v": 1,
            "tenant_id": owner.tenant_id,
            "subject_id": owner.subject_id,
            "notification_id": notification_id,
            "device_id": device_id,
            "nonce": nonce,
            "exp": expires_at,
        }
        return self._token(claims)

    def mark_provider_accepted(self, context: TenantContext, notification_id: str,
                               device_id: str, *, now: float | None = None) -> bool:
        owner = require_tenant_context(context)
        key = self._record_key(notification_id, device_id)
        events = self._events(owner, key)
        if self._event(events, "prepared") is None:
            raise ValueError("push receipt was not prepared")
        if self._event(events, "device-acknowledged") is not None:
            return False
        accepted_at = time.time() if now is None else float(now)
        return self._append(owner, key, {
            "event_id": "provider-accepted",
            "status": "PROVIDER_ACCEPTED",
            "provider_accepted_at": accepted_at,
        })

    def prune_expired(
        self,
        context: TenantContext,
        *,
        now: float | None = None,
        retention_seconds: int = 30 * 86400,
        limit: int = 500,
    ) -> int:
        """Remove expired receipt event lists after the replay-retention window.

        Call from a supervised per-owner maintenance task. This method never
        enumerates tenants or broadens the caller's owner scope.
        """
        owner = require_tenant_context(context)
        current = time.time() if now is None else float(now)
        if isinstance(retention_seconds, bool) or not isinstance(retention_seconds, int) or not 0 <= retention_seconds <= 365 * 86400:
            raise ValueError("retention_seconds must be between zero and one year")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 5000:
            raise ValueError("prune limit must be between 1 and 5000")
        keys = self.backend.list_keys(owner, _NAMESPACE)
        if not isinstance(keys, list):
            raise RuntimeError("receipt backend returned an invalid key listing")
        removed = 0
        for key in keys[:limit]:
            if not isinstance(key, str) or not key.startswith(_NAMESPACE):
                raise RuntimeError("receipt backend returned a key outside the receipt namespace")
            events = self._events(owner, key)
            prepared = self._event(events, "prepared")
            if prepared is None:
                continue
            expires_at = prepared.get("expires_at")
            if isinstance(expires_at, bool) or not isinstance(expires_at, int):
                raise RuntimeError("stored receipt expiry is invalid")
            if current >= expires_at + retention_seconds:
                self.backend.delete(owner, key)
                removed += 1
        return removed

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
        nonce_claim, expires_at = claims.get("nonce"), claims.get("exp")
        if not all(isinstance(value, str) and value for value in
                   (tenant_id, subject_id, notification_id, device_id, nonce_claim)):
            raise ValueError("receipt token claims are invalid")
        if isinstance(expires_at, bool) or not isinstance(expires_at, int):
            raise ValueError("receipt token expiry is invalid")
        owner = TenantContext(tenant_id, subject_id)
        key = self._record_key(notification_id, device_id)
        events = self._events(owner, key)
        prepared = self._event(events, "prepared")
        if (
            prepared is None
            or not hmac.compare_digest(str(prepared.get("nonce", "")), nonce_claim)
            or prepared.get("expires_at") != expires_at
        ):
            raise PermissionError("receipt does not match a pending device delivery")
        if self._event(events, "device-acknowledged") is not None:
            return {"status": "SERVICE_WORKER_ACKNOWLEDGED", "acknowledged": False}
        current = time.time() if now is None else float(now)
        if current >= expires_at:
            raise PermissionError("receipt token has expired")
        appended = self._append(owner, key, {
            "event_id": "device-acknowledged",
            "status": "SERVICE_WORKER_ACKNOWLEDGED",
            "service_worker_acknowledged_at": current,
        })
        return {
            "status": "SERVICE_WORKER_ACKNOWLEDGED",
            "acknowledged": appended,
        }
