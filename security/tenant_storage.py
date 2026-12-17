from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Protocol, runtime_checkable

from security.tenant_context import TenantContext


class TenantStorageBoundary(ABC):
    """Provider-neutral contract for tenant-scoped durable storage.

    Implementations must never accept a missing or malformed tenant context.
    Local or in-memory implementations must not claim production durability
    merely by implementing this interface.
    """

    production_durable: bool = False

    @abstractmethod
    def get(self, context: TenantContext, key: str) -> Any | None:
        raise NotImplementedError

    @abstractmethod
    def put(self, context: TenantContext, key: str, value: Any) -> None:
        raise NotImplementedError

    @abstractmethod
    def delete(self, context: TenantContext, key: str) -> None:
        raise NotImplementedError

    @property
    def ready_for_production(self) -> bool:
        return bool(self.production_durable)


def require_tenant_context(context: TenantContext | None) -> TenantContext:
    """Require a canonical context object supplied by the trusted auth boundary.

    This validates the context's shape; it does not authenticate the caller.
    Remote authentication and context construction remain the responsibility
    of the trusted server-side identity middleware.
    """
    if type(context) is not TenantContext:
        raise PermissionError("trusted tenant context is required")
    for value in (context.tenant_id, context.subject_id):
        if (
            not isinstance(value, str)
            or not value
            or value != value.strip()
            or len(value) > 256
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
        ):
            raise PermissionError("canonical tenant context is required")
    return context


@runtime_checkable
class TenantAtomicListStorage(Protocol):
    """Atomic list/index capabilities required by tenant-state consumers.

    This is intentionally separate from TenantStorageBoundary: simple
    get/put/delete implementations must not be mistaken for stores that can
    safely perform read-modify-write operations under concurrent workers.
    A production adapter must implement every operation transactionally.
    """

    def apply_list_batch(self, context: TenantContext, operations: list[dict[str, Any]]) -> None:
        """Apply multiple tenant-list mutations in one transaction."""
        ...

    def append_unique_list_item(
        self, context: TenantContext, key: str, item: dict[str, Any],
        *, unique_field: str, limit: int,
    ) -> bool:
        ...

    def append_idempotent_list_item(
        self, context: TenantContext, key: str, item: dict[str, Any],
        *, unique_field: str, limit: int,
    ) -> bool:
        """Append once; retries with identical content are no-ops, ID reuse with different content fails."""
        ...

    def put_if_absent_with_index(
        self, context: TenantContext, record_key: str, record_value: Any,
        index_key: str, index_item: dict[str, Any],
        *, unique_field: str, limit: int,
    ) -> bool:
        ...

    def upsert_unique_list_item(
        self, context: TenantContext, key: str, item: dict[str, Any],
        *, unique_fields: tuple[str, ...], limit: int,
    ) -> dict[str, Any]:
        ...

    def update_list_item(
        self, context: TenantContext, key: str, *, match_field: str,
        match_value: str, updates: dict[str, Any],
    ) -> bool:
        ...

    def update_list_item_unique(
        self, context: TenantContext, key: str, *, match_field: str,
        match_value: str, updates: dict[str, Any],
        unique_fields: tuple[str, ...],
    ) -> bool:
        ...
