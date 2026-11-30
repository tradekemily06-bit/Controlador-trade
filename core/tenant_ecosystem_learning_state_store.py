from __future__ import annotations

from typing import Any

from security.tenant_context import TenantContext
from security.tenant_storage import TenantStorageBoundary, require_tenant_context


class TenantEcosystemLearningStateStore:
    """Tenant-bound backend for the versioned Study/Learning state payload.

    This adapter deliberately does not read or migrate the legacy global
    ecosystem-state database. LearningStateStore remains responsible for
    validating schema_version and reconstructing domain objects; this class
    supplies only a tenant/subject-scoped atomic JSON-value boundary.
    """

    _KEY_PREFIX = "ecosystem:learning:"
    _MAX_DOMAIN_KEY_LENGTH = 160

    def __init__(
        self, storage: TenantStorageBoundary, context: TenantContext
    ) -> None:
        if not isinstance(storage, TenantStorageBoundary):
            raise TypeError("TenantStorageBoundary implementation is required")
        self.storage = storage
        self.context = require_tenant_context(context)

    @classmethod
    def _storage_key(cls, key: str) -> str:
        if not isinstance(key, str):
            raise ValueError("learning state key must be a string")
        normalized = key.strip()
        if (
            not normalized
            or len(normalized) > cls._MAX_DOMAIN_KEY_LENGTH
            or any(ord(character) < 32 or ord(character) == 127 for character in normalized)
        ):
            raise ValueError("learning state key is invalid")
        return cls._KEY_PREFIX + normalized

    def load(self, key: str) -> Any | None:
        return self.storage.get(self.context, self._storage_key(key))

    def save(self, key: str, value: Any) -> None:
        # One JSON value is replaced as a single storage operation. Any
        # read-modify-write behavior must be implemented by the domain store,
        # not simulated here with a non-atomic get/put sequence.
        self.storage.put(self.context, self._storage_key(key), value)
