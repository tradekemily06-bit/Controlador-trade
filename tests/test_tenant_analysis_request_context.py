from __future__ import annotations

from core.unified_intelligence import ApplicationArea
from integration.standalone_application_factory import build_standalone_application
from security.tenant_context import TenantContext


class _TenantDecisionMemory:
    def __init__(self):
        self.contexts = []

    def load(self, context, *, limit=2000):
        self.contexts.append(context)
        return []


class _Service:
    senior_context = None

    def __init__(self):
        self.tenant_decision_memory = _TenantDecisionMemory()

    def statistics(self):
        raise AssertionError("remote Analysis must not read global statistics")

    def decision_report(self, *, limit=1000):
        raise AssertionError("remote Analysis must not read the global decision report")

    def news_status(self, *, limit=10):
        raise AssertionError("remote Analysis must not read the process-global news feed")


def test_analysis_statistics_use_verified_request_context_not_local_runtime_context():
    service = _Service()
    local_context = TenantContext("local-single-user", "configured-runtime-identity")
    request_context = TenantContext("tenant-remote", "subject-remote")
    app = build_standalone_application(
        ecosystem_service=service,
        trusted_identity="configured-runtime-identity",
        trusted_tenant_context=local_context,
        strategy_trial_context=local_context,
    )

    response = app.handle(
        area=ApplicationArea.ANALYSIS,
        task="statistics",
        context={
            "operation": "statistics",
            "verified_tenant_context": request_context,
        },
    )

    assert service.tenant_decision_memory.contexts == [request_context]
    assert response["result"]["statistics"]["scope"] == "TENANT_AND_SUBJECT"
    assert response["execution_authorized"] is False


def test_remote_analysis_does_not_expose_process_global_news():
    service = _Service()
    remote = TenantContext("tenant-remote", "subject-remote")
    local = TenantContext("local-single-user", "configured-runtime-identity")
    app = build_standalone_application(
        ecosystem_service=service,
        trusted_identity="configured-runtime-identity",
        trusted_tenant_context=local,
        strategy_trial_context=local,
    )

    response = app.handle(
        area=ApplicationArea.ANALYSIS,
        task="news",
        context={
            "operation": "news",
            "verified_tenant_context": remote,
        },
    )

    assert response["result"]["status"] == "TENANT_SCOPED_NEWS_NOT_CONNECTED"
    assert response["result"]["news"] == []
    assert response["execution_authorized"] is False


class _MarketAnalyzer:
    def __init__(self):
        self.decision_contexts = []

    def analyze(self, **kwargs):
        self.decision_contexts.append(kwargs.get("decision_context"))
        return {"status": "ANALYSIS_RECORDED", "execution_authorized": False}


def test_remote_market_analysis_uses_verified_request_context_not_local_runtime_context():
    service = _Service()
    analyzer = _MarketAnalyzer()
    local_context = TenantContext("local-single-user", "configured-runtime-identity")
    request_context = TenantContext("tenant-remote", "subject-remote")
    app = build_standalone_application(
        ecosystem_service=service,
        trusted_identity="configured-runtime-identity",
        trusted_tenant_context=local_context,
        strategy_trial_context=local_context,
        market_analyzer=analyzer,
        market_analysis_context=local_context,
        remote_access_required=True,
    )

    response = app.handle(
        area=ApplicationArea.ANALYSIS,
        task="analyze market",
        context={
            "operation": "market_analysis",
            "symbol": "EURUSD",
            "timeframe": "5m",
            "verified_tenant_context": request_context,
        },
    )

    assert analyzer.decision_contexts == [request_context]
    assert response["result"]["status"] == "ANALYSIS_RECORDED"
    assert response["execution_authorized"] is False
