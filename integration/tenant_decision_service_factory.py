from __future__ import annotations

from typing import Any

from integration.tenant_configured_decision_service import TenantConfiguredDecisionService
from security.oidc_auth import VerifiedIdentity
from storage.supabase_user_jwt_decision_store import build_request_scoped_supabase_decision_store
from storage.tenant_decision_repository import ProductionTenantDecisionRepository


def build_request_scoped_tenant_decision_service(
    environ: dict[str, Any],
    identity: VerifiedIdentity,
    configured_service: Any,
) -> TenantConfiguredDecisionService:
    """Build the tenant service from the app's existing, already-gated components.

    The returned service and its JWT-bound store must live only for this request.
    Do not cache this object globally or retain the user's bearer token.
    """
    required_components = (
        "engine",
        "senior_context",
        "operational_risk_bridge",
        "senior_analysis_gate",
    )
    missing = [name for name in required_components if getattr(configured_service, name, None) is None]
    if missing:
        raise RuntimeError(
            "configured analysis service is missing required safety components: "
            + ", ".join(missing)
        )
    try:
        store = build_request_scoped_supabase_decision_store(environ, identity)
    except ValueError:
        # Missing or invalid deployment configuration is an operational outage,
        # not a malformed user request. The HTTP boundary maps this to 503.
        raise RuntimeError("Supabase decision storage is not configured") from None
    repository = ProductionTenantDecisionRepository(store)
    return TenantConfiguredDecisionService(
        repository,
        engine=configured_service.engine,
        senior_context=configured_service.senior_context,
        operational_risk_bridge=configured_service.operational_risk_bridge,
        senior_analysis_gate=configured_service.senior_analysis_gate,
    )
