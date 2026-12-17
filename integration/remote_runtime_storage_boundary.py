"""Fail-closed boundary for legacy global stores in remote runtime mode.

The standalone runtime retains legacy single-user SQLite stores for local
compatibility. Remote fiscal, preferences and notification request paths use
verified TenantContext values and tenant-scoped repositories. Shared remote
storage is independently gated by the required PostgreSQL adapters and signed
backup/restore evidence. The global learning document, decision history and
legacy notification outbox remain local-only and continue to block remote
startup until they are safely replaced or explicitly isolated.
"""
from __future__ import annotations


REMOTE_LEGACY_STORE_BLOCKERS = (
    "legacy_global_learning_state",
    "legacy_decision_history",
    "legacy_notification_outbox",
)


def validate_remote_legacy_store_boundary(
    *, required: bool, disabled_stores: tuple[str, ...] = ()
) -> None:
    """Require explicit proof that every process-global legacy store is disabled."""
    if type(required) is not bool:
        raise TypeError("required must be a boolean")
    if not required:
        return
    if not isinstance(disabled_stores, tuple) or any(
        not isinstance(name, str) for name in disabled_stores
    ):
        raise TypeError("disabled_stores must be a tuple of store names")
    if len(set(disabled_stores)) != len(disabled_stores):
        raise ValueError("disabled_stores cannot contain duplicates")
    unknown = set(disabled_stores) - set(REMOTE_LEGACY_STORE_BLOCKERS)
    if unknown:
        raise ValueError("unknown legacy store identifiers: " + ", ".join(sorted(unknown)))
    remaining = tuple(
        name for name in REMOTE_LEGACY_STORE_BLOCKERS if name not in disabled_stores
    )
    if remaining:
        raise RuntimeError(
            "multi-tenant startup blocked: remote runtime still has process-global "
            "stores that are not tenant/subject scoped: " + ", ".join(remaining)
        )
