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


def validate_remote_legacy_store_boundary(*, required: bool) -> None:
    """Block remote startup until remaining global learning/decision/outbox stores are safe."""
    if type(required) is not bool:
        raise TypeError("required must be a boolean")
    if not required:
        return
    raise RuntimeError(
        "multi-tenant startup blocked: remote runtime blocked because legacy "
        "single-runtime stores are still wired and are not tenant/subject scoped: "
        + ", ".join(REMOTE_LEGACY_STORE_BLOCKERS)
        + ". Local SIMULAÇÃO remains supported; remote access requires these "
        "existing services to be rebound to authorized tenant-scoped storage. "
        "Fiscal, preferences and notification inbox request paths already use "
        "verified tenant/subject repositories; shared PostgreSQL durability and "
        "backup/restore evidence remain mandatory."
    )
