"""Fail-closed boundary for legacy global stores in remote runtime mode.

The standalone runtime retains legacy single-user SQLite fiscal repositories
for local compatibility. Remote fiscal API routes and the seven-area Fiscal
Reserve/Assistant handlers select TenantFiscalStoreFactory repositories from
the verified request TenantContext; shared storage additionally requires the
factory's durability and backup/restore attestation. The remaining global
ecosystem, learning, decision and notification stores are still not fully
tenant/subject scoped and therefore continue to block remote startup.
"""
from __future__ import annotations


REMOTE_LEGACY_STORE_BLOCKERS = (
    "ecosystem_preferences_and_notification_state",
    "legacy_global_learning_state",
    "legacy_decision_history",
    "legacy_notification_outbox",
)


def validate_remote_legacy_store_boundary(*, required: bool) -> None:
    """Block remote startup until every remaining legacy global store is tenant-scoped."""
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
        "Fiscal requests already use verified tenant/subject repositories and "
        "remain independently gated by shared PostgreSQL durability and "
        "backup/restore attestation."
    )
