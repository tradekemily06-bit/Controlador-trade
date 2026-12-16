"""Fail-closed boundary for legacy global stores in remote runtime mode.

The standalone runtime still wires several single-runtime SQLite services that
are not tenant/subject scoped. The legacy ecosystem_state database also holds
the global learning_state document; a tenant Study adapter does not migrate or
replace that document. PostgreSQL adapters for tenant repositories do not make
those legacy services safe for remote multi-tenant requests.
"""
from __future__ import annotations


REMOTE_LEGACY_STORE_BLOCKERS = (
    "fiscal_reserve_and_pending_queues",
    "ecosystem_preferences_and_notification_state",
    "legacy_global_learning_state",
    "legacy_decision_history",
    "legacy_notification_outbox",
)


def validate_remote_legacy_store_boundary(*, required: bool) -> None:
    """Block remote startup until every legacy global store is tenant-scoped."""
    if type(required) is not bool:
        raise TypeError("required must be a boolean")
    if not required:
        return
    raise RuntimeError(
        "multi-tenant startup blocked: remote runtime blocked because legacy "
        "single-runtime stores are still wired and are not tenant/subject scoped: "
        + ", ".join(REMOTE_LEGACY_STORE_BLOCKERS)
        + ". Local SIMULAÇÃO remains supported; remote access requires these "
        "existing services to be rebound to authorized tenant-scoped storage."
    )
