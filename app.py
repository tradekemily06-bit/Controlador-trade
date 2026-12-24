from __future__ import annotations

import hmac
import hashlib
import json
import os
from dataclasses import asdict
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, make_server

from core.api_result import serialize_decision_record
from core.ecosystem_onboarding import EcosystemOnboarding
from analysis.decision_store import DecisionStore
from core.operational_runtime import build_operational_runtime
from core.real_runtime_controller import RealRuntimeController
from core.runtime_process_lock import RuntimeProcessLock
from integration.ecosystem_configuration_runtime import ConfiguredEcosystemService
from integration.execution_provider import build_demo_execution_port
from security_guard import MAX_BODY_BYTES, SECURITY, SecurityGuard
from security.oidc_auth import verify_bearer_identity, VerifiedIdentity
from security.request_context import require_production_context
from security.public_status_cors import public_status_cors_headers
from integration.tenant_decision_service_factory import build_request_scoped_tenant_decision_service
from security.supabase_auth_proxy import (
    SupabaseAuthError,
    is_supabase_auth_configured,
    refresh_session,
    sign_in_with_password,
    sign_out,
)
from security_audit import AUDIT

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
RUNTIME_DIR = Path(os.environ.get("CONTROLADOR_RUNTIME_DIR", str(ROOT / ".runtime")))
EXECUTION_PROVIDER = os.environ.get("CONTROLADOR_EXECUTION_PROVIDER", "paper")
EXECUTION_SYMBOL = os.environ.get("CONTROLADOR_EXECUTION_SYMBOL") or None
DECISION_DB = Path(os.environ.get("CONTROLADOR_DECISION_DB", str(RUNTIME_DIR / "decision-memory.sqlite")))
EXECUTOR = build_demo_execution_port(EXECUTION_PROVIDER, symbol=EXECUTION_SYMBOL)
OPERATIONAL_RUNTIME = build_operational_runtime(RUNTIME_DIR, executor=EXECUTOR)
SERVICE = ConfiguredEcosystemService(
    operational_runtime=OPERATIONAL_RUNTIME,
    execution_provider=EXECUTION_PROVIDER,
    decision_store=DecisionStore(str(DECISION_DB)),
)
REAL_RUNTIME = RealRuntimeController(runtime=OPERATIONAL_RUNTIME, root=RUNTIME_DIR, symbol=EXECUTION_SYMBOL)
ONBOARDING = EcosystemOnboarding()
AUTH_LOGIN_SECURITY = SecurityGuard(limit=5, window=300)


def _audit(environ, request_id: str, status: int) -> None:
    AUDIT.record(request_id=request_id, method=str(environ.get("REQUEST_METHOD", "GET")).upper(), path=str(environ.get("PATH_INFO", "/")), status=status, client_key=SECURITY.client_key(environ))


def _json_response(start_response, status: HTTPStatus, payload: dict, request_id: str, environ=None) -> list[bytes]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = [("Content-Type", "application/json; charset=utf-8"), ("Content-Length", str(len(body)))]
    headers.extend(SECURITY.headers(request_id))
    if environ is not None:
        headers.extend(public_status_cors_headers(
            environ,
            os.environ.get("CONTROLADOR_STATUS_ALLOWED_ORIGINS", ""),
        ))
    start_response(f"{status.value} {status.phrase}", headers)
    if environ is not None:
        _audit(environ, request_id, status.value)
    return [body]


def _read_json(environ) -> dict:
    raw_length = environ.get("CONTENT_LENGTH") or "0"
    try:
        length = int(raw_length)
    except (TypeError, ValueError) as exc:
        raise ValueError("content-length inválido") from exc
    if length < 0 or length > MAX_BODY_BYTES:
        raise ValueError("payload excede o limite permitido")
    raw = environ["wsgi.input"].read(length)
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError("payload excede o limite permitido")
    data = json.loads(raw or b"{}")
    if not isinstance(data, dict):
        raise ValueError("payload deve ser um objeto JSON")
    return data


def _query_limit(environ, default: int, maximum: int = 100) -> int:
    values = parse_qs(environ.get("QUERY_STRING") or "", keep_blank_values=True).get("limit")
    if not values or values[-1] == "":
        return default
    limit = int(values[-1])
    if not 1 <= limit <= maximum:
        raise ValueError(f"limit deve estar entre 1 e {maximum}")
    return limit


def _mode_execution_block_reason(preferences: dict) -> str:
    selected_mode = str(preferences.get("selected_mode", "DEMO")).upper()
    if selected_mode == "REAL":
        return "Modo REAL selecionado; execução REAL permanece bloqueada até validação e autorização explícita."
    if preferences.get("leverage_enabled") is True:
        return "Modo de alavancagem selecionado; execução bloqueada até perfil e orçamento de risco validados."
    return ""


def _blocked_cycle_payload(orchestration, reason: str) -> dict:
    candidate_signal = orchestration.analysis.signal.value
    return {
        "stopped": True,
        "stop_reason": reason,
        "analysis_cycle": {
            "timestamp": orchestration.timestamp.isoformat(),
            "symbol": orchestration.analysis.symbol,
            "timeframe": orchestration.analysis.timeframe,
        },
        "decision": "AGUARDAR",
        "signal": "AGUARDAR",
        "candidate_signal": candidate_signal,
        "score": orchestration.analysis.score,
        "reason": reason,
        "analysis": {
            "signal": "AGUARDAR",
            "candidate_signal": candidate_signal,
            "score": orchestration.analysis.score,
            "reason": orchestration.analysis.reason,
            "confirmed": orchestration.analysis.confirmed,
            "symbol": orchestration.analysis.symbol,
            "timeframe": orchestration.analysis.timeframe,
        },
        "quality": {
            "score": orchestration.quality.score,
            "level": orchestration.quality.level.value,
            "actionable": False,
        },
        "market_context": orchestration.snapshot.market_context.context.value if orchestration.snapshot.market_context else None,
        "market_data_source": orchestration.market_data.source,
        "candles": len(orchestration.market_data.candles),
        "request_id": None,
        "cycle_id": None,
        "external_id": None,
        "execution_status": "BLOCKED",
        "execution": {"accepted": False, "status": "BLOCKED", "message": reason, "external_id": None},
    }


def _is_allowed_local_request(environ) -> bool:
    client = str(environ.get("REMOTE_ADDR") or "").strip()
    if client not in {"127.0.0.1", "::1"}:
        return False
    raw_host = str(environ.get("HTTP_HOST") or "").strip().lower()
    if raw_host.startswith("["):
        host = raw_host.split("]", 1)[0] + "]"
    else:
        host = raw_host.split(":", 1)[0]
    local_hosts = {
        item.strip().lower()
        for item in os.environ.get(
            "CONTROLADOR_LOCAL_MUTATION_HOSTS",
            "localhost,127.0.0.1,[::1]",
        ).split(",")
        if item.strip()
    }
    return bool(host and host in local_hosts)


TENANT_API_PATHS = {"/api/tenant/decisions", "/api/tenant/analyze", "/api/tenant/outcome"}
PUBLIC_AUTH_GET_PATHS = {"/api/auth/status"}
PUBLIC_AUTH_POST_PATHS = {"/api/auth/login", "/api/auth/refresh", "/api/auth/logout"}


def _remote_auth_enabled() -> bool:
    return os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower() in {"1", "true", "yes"}


def _tenant_storage_ready() -> bool:
    return os.environ.get("CONTROLADOR_TENANT_STORAGE_READY", "").strip().lower() in {"1", "true", "yes"}


def _oidc_verifier_configured() -> bool:
    issuer = urlparse(os.environ.get("CONTROLADOR_OIDC_ISSUER", "").strip())
    audience = os.environ.get("CONTROLADOR_OIDC_AUDIENCE", "").strip()
    jwks_url = urlparse(os.environ.get("CONTROLADOR_OIDC_JWKS_URL", "").strip())
    return bool(
        audience
        and issuer.scheme == "https" and issuer.netloc and not issuer.username and not issuer.password and not issuer.query and not issuer.fragment
        and jwks_url.scheme == "https" and jwks_url.netloc and not jwks_url.username and not jwks_url.password and not jwks_url.query and not jwks_url.fragment
    )


def _tenant_api_ready() -> bool:
    return bool(
        _remote_auth_enabled()
        and is_supabase_auth_configured()
        and _oidc_verifier_configured()
        and _tenant_storage_ready()
    )


def _authorize_tenant_request(environ) -> tuple[bool, str]:
    """Allow only the explicitly tenant-scoped decision API after OIDC verification."""
    remote_access_required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower() in {"1", "true", "yes"}
    if not remote_access_required:
        return False, "remote access is not explicitly enabled"
    if not _tenant_storage_ready():
        return False, "tenant storage readiness has not been explicitly approved"
    identity, reason = verify_bearer_identity(environ)
    if identity is None:
        return False, reason
    environ["controlador.verified_identity"] = identity
    return True, "verified tenant identity"


def _tenant_request_context(environ):
    identity = environ.get("controlador.verified_identity")
    if not isinstance(identity, VerifiedIdentity):
        raise PermissionError("verified tenant identity is required")
    return require_production_context(subject_id=identity.subject, tenant_id=identity.tenant_id)


def _tenant_decision_service(environ):
    identity = environ.get("controlador.verified_identity")
    if not isinstance(identity, VerifiedIdentity):
        raise PermissionError("verified tenant identity is required")
    return build_request_scoped_tenant_decision_service(environ, identity, SERVICE)


def _authorize_remote_mutation(environ) -> tuple[bool, str]:
    """Authorize local explicitly enabled mutations or verified remote OIDC identities."""
    remote_access_required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower() in {"1", "true", "yes"}
    local_mutations_allowed = os.environ.get("CONTROLADOR_LOCAL_MUTATIONS_ALLOWED", "").strip().lower() in {"1", "true", "yes"}
    if local_mutations_allowed and _is_allowed_local_request(environ):
        return True, "local"
    if not remote_access_required:
        return False, "remote access is not explicitly enabled"
    identity, reason = verify_bearer_identity(environ)
    if identity is None:
        return False, reason
    environ["controlador.verified_identity"] = identity
    return False, "remote tenant-scoped storage and authorization are not yet wired"


def _authorize_remote_read(environ) -> tuple[bool, str]:
    """Authorize private reads locally only for an explicitly allowed loopback host."""
    if _is_allowed_local_request(environ):
        return True, "local"
    remote_access_required = os.environ.get("CONTROLADOR_REMOTE_ACCESS_REQUIRED", "").strip().lower() in {"1", "true", "yes"}
    if not remote_access_required:
        return False, "remote access is not explicitly enabled"
    identity, reason = verify_bearer_identity(environ)
    if identity is None:
        return False, reason
    environ["controlador.verified_identity"] = identity
    return False, "remote tenant-scoped storage and authorization are not yet wired"


def _authorize_internal_update(environ) -> tuple[bool, str]:
    expected = os.environ.get("CONTROLADOR_UPDATE_TOKEN", "").strip()
    if not expected:
        return False, "internal update endpoint is not configured"
    provided = str(environ.get("HTTP_AUTHORIZATION", ""))
    if not provided.startswith("Bearer "):
        return False, "internal authorization required"
    token = provided[7:].strip()
    if not token or not hmac.compare_digest(token, expected):
        return False, "internal authorization denied"
    return True, "authorized"


def _file_response(start_response, path: Path, content_type: str, request_id: str, environ) -> list[bytes]:
    body = path.read_bytes()
    script_nonce = SECURITY.script_nonce() if content_type.startswith("text/html") else None
    if script_nonce:
        body = body.replace(b"<script>", f'<script nonce="{script_nonce}">'.encode("ascii"), 1)
        body = body.replace(b"<style>", f'<style nonce="{script_nonce}">'.encode("ascii"), 1)
        if path == WEB_DIR / "index.html":
            notification_html = (WEB_DIR / "components" / "notifications.html").read_text(encoding="utf-8").encode("utf-8")
            notification_js = (WEB_DIR / "components" / "notifications.js").read_text(encoding="utf-8")
            onboarding_html = (WEB_DIR / "components" / "onboarding.html").read_text(encoding="utf-8").encode("utf-8")
            onboarding_js = (WEB_DIR / "components" / "onboarding.js").read_text(encoding="utf-8")
            notification_script = f'<script nonce="{script_nonce}">{notification_js}</script>'.encode("utf-8")
            onboarding_script = f'<script nonce="{script_nonce}">{onboarding_js}</script>'.encode("utf-8")
            notification_mount = notification_html + notification_script
            onboarding_mount = onboarding_html + onboarding_script
            anchor = '<div class="section">Visão geral</div>'.encode("utf-8")
            body = body.replace(anchor, notification_mount + onboarding_mount + anchor, 1)
    headers = [("Content-Type", content_type), ("Content-Length", str(len(body)))]
    headers.extend(SECURITY.headers(request_id, script_nonce=script_nonce))
    start_response("200 OK", headers)
    _audit(environ, request_id, 200)
    return [body]


def application(environ, start_response):
    request_id = SECURITY.request_id()
    path = environ.get("PATH_INFO", "/")
    method = environ.get("REQUEST_METHOD", "GET").upper()
    # O supervisor local precisa consultar o health com frequência. Esse probe é
    # somente leitura e só pode ser isento do rate limit quando vem do loopback.
    # O limite continua valendo para health remoto e para toda a API restante.
    is_local_health_probe = (
        method == "GET"
        and path in {"/api/health", "/api/health/live"}
        and str(environ.get("REMOTE_ADDR") or "") in {"127.0.0.1", "::1"}
    )
    if not is_local_health_probe and not SECURITY.allow(environ):
        return _json_response(start_response, HTTPStatus.TOO_MANY_REQUESTS, {"error": "Limite de requisições excedido", "request_id": request_id}, request_id, environ)

    if method == "GET" and path.startswith("/api/") and path not in {"/api/health/live", *PUBLIC_AUTH_GET_PATHS}:
        authorize = _authorize_tenant_request if path in TENANT_API_PATHS else _authorize_remote_read
        authorized, reason = authorize(environ)
        if not authorized:
            auth_failure = path in TENANT_API_PATHS and reason.startswith("bearer access token")
            status_code = HTTPStatus.UNAUTHORIZED if auth_failure else HTTPStatus.SERVICE_UNAVAILABLE
            return _json_response(
                start_response,
                status_code,
                {"error": reason, "request_id": request_id},
                request_id,
                environ,
            )

    if path.startswith("/api/") and path != "/api/health/live" and method not in {"GET", "POST"}:
        authorized, reason = _authorize_remote_mutation(environ)
        if not authorized:
            return _json_response(
                start_response,
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"error": reason, "request_id": request_id},
                request_id,
                environ,
            )

    if method == "POST" and path != "/api/updates" and path not in PUBLIC_AUTH_POST_PATHS:
        raw_length = environ.get("CONTENT_LENGTH")
        try:
            declared_length = int(raw_length) if raw_length not in (None, "") else 0
        except (TypeError, ValueError):
            declared_length = -1
        if declared_length < 0 or declared_length > MAX_BODY_BYTES:
            # Let _read_json return the canonical 400 validation response.
            pass
        else:
            authorize = _authorize_tenant_request if path in TENANT_API_PATHS else _authorize_remote_mutation
            authorized, reason = authorize(environ)
            if not authorized:
                auth_failure = path in TENANT_API_PATHS and reason.startswith("bearer access token")
                status_code = HTTPStatus.UNAUTHORIZED if auth_failure else HTTPStatus.SERVICE_UNAVAILABLE
                return _json_response(
                    start_response,
                    status_code,
                    {"error": reason, "request_id": request_id},
                    request_id,
                    environ,
                )

    try:
        if path == "/api/auth/status" and method == "GET":
            # Hosted/non-loopback requests must never receive the legacy operational UI
            # merely because the remote-access feature flag was omitted.
            remote_enabled = _remote_auth_enabled() or not _is_allowed_local_request(environ)
            return _json_response(start_response, HTTPStatus.OK, {
                "remote_access_required": remote_enabled,
                "supabase_auth_configured": is_supabase_auth_configured(),
                "oidc_verifier_configured": _oidc_verifier_configured(),
                "tenant_storage_ready": _tenant_storage_ready(),
                "tenant_api_available": _tenant_api_ready(),
                "execution_allowed": False,
            }, request_id, environ)
        if path == "/api/auth/login" and method == "POST":
            data = _read_json(environ)
            if not _tenant_api_ready():
                raise SupabaseAuthError("A autenticação e a persistência remotas ainda não estão prontas.")
            email_key = hashlib.sha256(
                f"{SECURITY.client_key(environ)}|{str(data.get('email', '')).strip().lower()}".encode("utf-8")
            ).hexdigest()
            auth_rate_key = dict(environ)
            auth_rate_key["REMOTE_ADDR"] = email_key
            if not AUTH_LOGIN_SECURITY.allow(auth_rate_key):
                return _json_response(start_response, HTTPStatus.TOO_MANY_REQUESTS, {"error": "Muitas tentativas de login para esta conta. Aguarde alguns minutos.", "request_id": request_id}, request_id, environ)
            session = sign_in_with_password(data.get("email", ""), data.get("password", ""))
            return _json_response(start_response, HTTPStatus.OK, {"session": session, "execution_allowed": False}, request_id, environ)
        if path == "/api/auth/refresh" and method == "POST":
            data = _read_json(environ)
            if not _tenant_api_ready():
                raise SupabaseAuthError("A autenticação e a persistência remotas ainda não estão prontas.")
            session = refresh_session(data.get("refresh_token", ""))
            return _json_response(start_response, HTTPStatus.OK, {"session": session, "execution_allowed": False}, request_id, environ)
        if path == "/api/auth/logout" and method == "POST":
            authorization = str(environ.get("HTTP_AUTHORIZATION", ""))
            token = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
            if not _tenant_api_ready():
                raise SupabaseAuthError("A autenticação e a persistência remotas ainda não estão prontas.")
            sign_out(token)
            return _json_response(start_response, HTTPStatus.OK, {"signed_out": True, "execution_allowed": False}, request_id, environ)
        if path == "/api/tenant/decisions" and method == "GET":
            context = _tenant_request_context(environ)
            service = _tenant_decision_service(environ)
            return _json_response(start_response, HTTPStatus.OK, {
                "records": service.memory_view(context=context, limit=_query_limit(environ, 50, maximum=500)),
                "tenant_scoped": True,
                "execution_allowed": False,
            }, request_id, environ)
        if path == "/api/tenant/analyze" and method == "POST":
            data = _read_json(environ)
            context = _tenant_request_context(environ)
            service = _tenant_decision_service(environ)
            record = service.analyze(data, context=context)
            return _json_response(start_response, HTTPStatus.OK, {
                **record.to_dict(),
                **serialize_decision_record(record),
                "tenant_scoped": True,
                "execution_allowed": False,
            }, request_id, environ)
        if path == "/api/tenant/outcome" and method == "POST":
            data = _read_json(environ)
            context = _tenant_request_context(environ)
            service = _tenant_decision_service(environ)
            record = service.record_outcome(
                str(data.get("decision_id", "")),
                str(data.get("outcome", "")),
                context=context,
            )
            return _json_response(start_response, HTTPStatus.OK, {
                **record.to_dict(),
                "tenant_scoped": True,
                "execution_allowed": False,
            }, request_id, environ)
        if path == "/api/health/live" and method == "GET":
            # Liveness only: do not query broker, database, risk or observability.
            return _json_response(
                start_response,
                HTTPStatus.OK,
                {"ok": True, "live": True, "service": "controlador"},
                request_id,
                environ,
            )
        if path == "/api/health" and method == "GET":
            status = SERVICE.system_status()
            status["real_runtime"] = REAL_RUNTIME.status()
            return _json_response(start_response, HTTPStatus.OK, {"ok": True, **status}, request_id, environ)
        if path == "/api/status" and method == "GET":
            status = SERVICE.system_status()
            status["real_runtime"] = REAL_RUNTIME.status()
            return _json_response(start_response, HTTPStatus.OK, status, request_id, environ)
        if path == "/api/onboarding" and method == "GET":
            guide = ONBOARDING.build_first_use_guide()
            return _json_response(start_response, HTTPStatus.OK, {"guide": {"guide_id": guide.guide_id, "title": guide.title, "steps": [{"step_id": step.step_id, "title": step.title, "purpose": step.purpose, "location": step.location.value, "action_hint": step.action_hint, "technical_details_hidden": step.technical_details_hidden} for step in guide.steps], "completion_message": guide.completion_message, "execution_authorized": guide.execution_authorized}}, request_id, environ)
        if path == "/api/preferences" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, {"preferences": SERVICE.get_preferences()}, request_id, environ)
        if path == "/api/preferences" and method == "POST":
            return _json_response(start_response, HTTPStatus.OK, {"preferences": SERVICE.update_preferences(_read_json(environ))}, request_id, environ)
        if path == "/api/preferences/candles" and method == "POST":
            return _json_response(start_response, HTTPStatus.OK, {"preferences": SERVICE.update_candle_preferences(_read_json(environ))}, request_id, environ)
        if path == "/api/preferences/notifications" and method == "POST":
            return _json_response(start_response, HTTPStatus.OK, {"preferences": SERVICE.update_notification_preferences(_read_json(environ))}, request_id, environ)
        if path == "/api/notifications" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, SERVICE.notification_summary(), request_id, environ)
        if path == "/api/notifications/all" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, {"items": SERVICE.all_notifications()}, request_id, environ)
        if path == "/api/updates" and method == "POST":
            authorized, reason = _authorize_internal_update(environ)
            if not authorized:
                status = HTTPStatus.SERVICE_UNAVAILABLE if reason == "internal update endpoint is not configured" else HTTPStatus.FORBIDDEN
                return _json_response(start_response, status, {"error": reason, "request_id": request_id}, request_id, environ)
            data = _read_json(environ)
            item = SERVICE.publish_ecosystem_update(str(data.get("title", "")), str(data.get("message", "")))
            return _json_response(start_response, HTTPStatus.OK, {"notification": item}, request_id, environ)
        if path == "/api/saas/status" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, SERVICE.saas_status(), request_id, environ)
        if path == "/api/runtime/real/status" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, REAL_RUNTIME.status(), request_id, environ)
        if path == "/api/runtime/real/prepare" and method == "POST":
            data = _read_json(environ)
            prepared = REAL_RUNTIME.prepare(
                request_id=str(data.get("request_id", "")),
                symbol=str(data.get("symbol", "")),
                signal=str(data.get("signal", "")),
                amount=float(data.get("amount", 0)),
                duration_seconds=int(data.get("duration_seconds", 0)),
            )
            return _json_response(start_response, HTTPStatus.OK, {"real_confirmation": prepared}, request_id, environ)
        if path == "/api/runtime/real/confirm" and method == "POST":
            data = _read_json(environ)
            result = REAL_RUNTIME.confirm(
                confirmation_id=str(data.get("confirmation_id", "")),
                request_id=str(data.get("request_id", "")),
                symbol=str(data.get("symbol", "")),
                signal=str(data.get("signal", "")),
                amount=float(data.get("amount", 0)),
                duration_seconds=int(data.get("duration_seconds", 0)),
            )
            execution = result.execution
            return _json_response(start_response, HTTPStatus.OK, {
                "real_execution": {
                    "status": result.status,
                    "message": result.message,
                    "accepted": bool(execution and execution.accepted),
                    "external_id": execution.external_id if execution else None,
                }
            }, request_id, environ)
        if path == "/api/runtime/real/reconcile" and method == "POST":
            data = _read_json(environ)
            REAL_RUNTIME.reconcile(request_id=str(data.get("request_id", "")), executed=bool(data.get("executed", False)))
            return _json_response(start_response, HTTPStatus.OK, {"reconciled": True}, request_id, environ)
        if path == "/api/runtime/real/close" and method == "POST":
            data = _read_json(environ)
            close = REAL_RUNTIME.close_and_reconcile(
                request_id=str(data.get("request_id", "")),
                external_id=str(data.get("external_id", "")),
            )
            return _json_response(start_response, HTTPStatus.OK, {
                "closed": bool(close.accepted),
                "message": close.message,
                "close_external_id": close.external_id,
                "reconciled": bool(close.accepted),
            }, request_id, environ)
        if path == "/api/runtime/close" and method == "POST":
            data = _read_json(environ)
            external_id = str(data.get("external_id", ""))
            cycle_id = str(data.get("cycle_id", ""))
            SERVICE.validate_mt5_cycle_identity(cycle_id=cycle_id, external_id=external_id)
            close_result = SERVICE.close_mt5_position(external_id=external_id)
            reconciliation = None
            if close_result.accepted:
                snapshot = SERVICE.reconcile_mt5_cycle(cycle_id=cycle_id, external_id=external_id)
                reconciliation = None if snapshot is None else {
                    "cycle_id": snapshot.cycle_id,
                    "terminal_state": snapshot.terminal_state,
                    "reconciliation_state": snapshot.reconciliation_state.value,
                }
            return _json_response(start_response, HTTPStatus.OK, {
                "closed": close_result.accepted,
                "message": close_result.message,
                "close_external_id": close_result.external_id,
                "reconciliation": reconciliation,
            }, request_id, environ)
        if path == "/api/runtime/reconcile" and method == "POST":
            data = _read_json(environ)
            snapshot = SERVICE.reconcile_mt5_cycle(
                cycle_id=str(data.get("cycle_id", "")),
                external_id=str(data.get("external_id", "")),
            )
            payload = None if snapshot is None else {
                "cycle_id": snapshot.cycle_id,
                "terminal_state": snapshot.terminal_state,
                "outcome": snapshot.outcome,
                "financial_result": snapshot.financial_result,
                "reconciliation_state": snapshot.reconciliation_state.value,
            }
            return _json_response(start_response, HTTPStatus.OK, {"runtime_reconciliation": payload}, request_id, environ)
        if path == "/api/runtime/cycle" and method == "POST":
            data = _read_json(environ)
            confirmed = data.get("confirmed", False)
            filters_ok = data.get("filters_ok", True)
            if not isinstance(confirmed, bool) or not isinstance(filters_ok, bool):
                raise ValueError("confirmed e filters_ok devem ser booleanos JSON")
            mode_block_reason = _mode_execution_block_reason(SERVICE.get_preferences())
            if mode_block_reason:
                from execution.icmarkets_mt5_market_data import MT5MarketDataError
                try:
                    orchestration = SERVICE.analyze_mt5_market(
                        symbol=str(data.get("symbol", "")),
                        timeframe=str(data.get("timeframe", "5m")),
                        limit=int(data.get("limit", 100)),
                        confirmed=confirmed,
                        filters_ok=filters_ok,
                    )
                except (MT5MarketDataError, RuntimeError) as exc:
                    return _json_response(
                        start_response,
                        HTTPStatus.SERVICE_UNAVAILABLE,
                        {"error": "dados de mercado indisponíveis", "detail": str(exc), "execution_allowed": False},
                        request_id,
                        environ,
                    )
                return _json_response(
                    start_response,
                    HTTPStatus.OK,
                    {"runtime": _blocked_cycle_payload(orchestration, mode_block_reason), "execution_allowed": False},
                    request_id,
                    environ,
                )
            result = SERVICE.run_mt5_cycle(
                symbol=str(data.get("symbol", "")),
                timeframe=str(data.get("timeframe", "5m")),
                limit=int(data.get("limit", 100)),
                amount=float(data.get("amount", 0.01)),
                duration_seconds=int(data.get("duration_seconds", 60)),
                confirmed=confirmed,
                filters_ok=filters_ok,
                entry_conditions=tuple(data.get("entry_conditions", ()) or ()),
            )
            if not result.cycles:
                return _json_response(
                    start_response,
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {
                        "error": "ciclo indisponível",
                        "detail": result.stop_reason or "nenhum ciclo concluído pelo runtime",
                        "stopped": result.stopped,
                        "stop_reason": result.stop_reason,
                        "execution_allowed": False,
                    },
                    request_id,
                    environ,
                )
            cycle = result.cycles[-1]
            execution = cycle.execution
            orchestration = cycle.orchestration
            decision_value = getattr(orchestration.decision.decision, "value", orchestration.decision.decision)
            candidate_signal = orchestration.analysis.signal.value
            display_signal = candidate_signal if decision_value == "EXECUTAR" else "AGUARDAR"
            display_reason = (
                orchestration.analysis.reason
                if decision_value == "EXECUTAR"
                else orchestration.decision.reason
            )
            payload = {
                "stopped": result.stopped,
                "stop_reason": result.stop_reason,
                "analysis_cycle": {
                    "timestamp": orchestration.timestamp.isoformat(),
                    "symbol": orchestration.analysis.symbol,
                    "timeframe": orchestration.analysis.timeframe,
                },
                "decision": decision_value,
                "signal": display_signal,
                "candidate_signal": candidate_signal,
                "score": orchestration.analysis.score,
                "reason": display_reason,
                "analysis": {
                    "signal": display_signal,
                    "candidate_signal": candidate_signal,
                    "score": orchestration.analysis.score,
                    "reason": orchestration.analysis.reason,
                    "confirmed": orchestration.analysis.confirmed,
                    "symbol": orchestration.analysis.symbol,
                    "timeframe": orchestration.analysis.timeframe,
                },
                "quality": {
                    "score": orchestration.quality.score,
                    "level": orchestration.quality.level.value,
                    "actionable": orchestration.quality.actionable and decision_value == "EXECUTAR",
                },
                "market_context": orchestration.snapshot.market_context.context.value if orchestration.snapshot.market_context else None,
                "market_data_source": orchestration.market_data.source,
                "candles": len(orchestration.market_data.candles),
                "request_id": cycle.plan.request_id if cycle.plan else None,
                "cycle_id": (
                    orchestration.senior_context.cycle_id
                    if orchestration.senior_context is not None
                    else (cycle.automation_lifecycle.cycle_id if cycle.automation_lifecycle is not None else None)
                ),
                "external_id": execution.external_id if execution else None,
                "execution_status": execution.status.value if execution else None,
                "execution": {"accepted": execution.accepted, "status": execution.status.value, "message": execution.message, "external_id": execution.external_id} if execution else None,
            }
            return _json_response(start_response, HTTPStatus.OK, {"runtime": payload, "execution_allowed": bool(execution and execution.accepted)}, request_id, environ)
        if path == "/api/market/assets" and method == "GET":
            query = parse_qs(environ.get("QUERY_STRING") or "", keep_blank_values=True)
            include_invisible = (query.get("include_invisible", ["false"])[-1].lower() in {"1", "true", "yes"})
            assets = SERVICE.get_mt5_assets(include_invisible=include_invisible)
            return _json_response(
                start_response,
                HTTPStatus.OK,
                {"source": "IC Markets MT5 DEMO", "count": len(assets), "assets": list(assets)},
                request_id,
                environ,
            )
        if path == "/api/runtime/analysis" and method == "POST":
            data = _read_json(environ)
            confirmed = data.get("confirmed")
            filters_ok = data.get("filters_ok")
            if confirmed is not None and not isinstance(confirmed, bool):
                raise ValueError("confirmed deve ser booleano JSON ou null")
            if filters_ok is not None and not isinstance(filters_ok, bool):
                raise ValueError("filters_ok deve ser booleano JSON ou null")
            from execution.icmarkets_mt5_market_data import MT5MarketDataError
            try:
                orchestration = SERVICE.analyze_mt5_market(
                    symbol=str(data.get("symbol", "")),
                    timeframe=str(data.get("timeframe", "5m")),
                    limit=int(data.get("limit", 100)),
                    confirmed=confirmed,
                    filters_ok=filters_ok,
                )
            except (MT5MarketDataError, RuntimeError) as exc:
                return _json_response(
                    start_response,
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {
                        "error": "dados de mercado indisponíveis",
                        "detail": str(exc),
                        "execution_allowed": False,
                    },
                    request_id,
                    environ,
                )
            snapshot = orchestration.snapshot
            decision_value = getattr(orchestration.decision.decision, "value", orchestration.decision.decision)
            candidate_signal = orchestration.analysis.signal.value
            mode_block_reason = _mode_execution_block_reason(SERVICE.get_preferences())
            # Preserve the technical candidate for audit, but show AGUARDAR when
            # market gates, REAL safety, or the unvalidated leverage mode block action.
            display_decision = "AGUARDAR" if mode_block_reason else decision_value
            display_signal = candidate_signal if display_decision == "EXECUTAR" else "AGUARDAR"
            display_reason = (
                mode_block_reason
                if mode_block_reason
                else (orchestration.analysis.reason if decision_value == "EXECUTAR" else orchestration.decision.reason)
            )
            snapshot_data = snapshot.as_dict()
            snapshot_data["candidate_signal"] = snapshot_data.get("candidate_signal") or candidate_signal
            snapshot_data["signal"] = display_signal
            snapshot_data["actionable"] = bool(snapshot_data.get("actionable", False)) and display_decision == "EXECUTAR"
            return _json_response(start_response, HTTPStatus.OK, {
                "analysis_cycle": {
                    "timestamp": orchestration.timestamp.isoformat(),
                    "symbol": orchestration.analysis.symbol,
                    "timeframe": orchestration.analysis.timeframe,
                },
                "signal": display_signal,
                "score": orchestration.analysis.score,
                "reason": display_reason,
                "decision": display_decision,
                "analysis": {
                    "signal": display_signal,
                    "candidate_signal": candidate_signal,
                    "score": orchestration.analysis.score,
                    "reason": orchestration.analysis.reason,
                    "confirmed": orchestration.analysis.confirmed,
                    "symbol": orchestration.analysis.symbol,
                    "timeframe": orchestration.analysis.timeframe,
                },
                "quality": {
                    "score": orchestration.quality.score,
                    "level": orchestration.quality.level.value,
                    "actionable": orchestration.quality.actionable and display_decision == "EXECUTAR",
                },
                "decision_detail": {
                    "decision": getattr(orchestration.decision.decision, "value", orchestration.decision.decision),
                    "reason": orchestration.decision.reason,
                },
                "snapshot": snapshot_data,
                "market_data": {
                    "source": orchestration.market_data.source,
                    "candles": len(orchestration.market_data.candles),
                    "ohlcv": [
                        {
                            "timestamp": candle.timestamp.isoformat(),
                            "open": candle.open,
                            "high": candle.high,
                            "low": candle.low,
                            "close": candle.close,
                            "volume": candle.volume,
                        }
                        for candle in orchestration.market_data.candles[-120:]
                    ],
                },
                "execution_allowed": False,
            }, request_id, environ)
        if path == "/api/analyze" and method == "POST":
            record = SERVICE.analyze(_read_json(environ))
            return _json_response(start_response, HTTPStatus.OK, {**record.to_dict(), **serialize_decision_record(record), "execution_allowed": False}, request_id, environ)
        if path == "/api/replay" and method == "POST":
            cases = _read_json(environ).get("cases")
            if not isinstance(cases, list):
                raise ValueError("cases deve ser uma lista")
            return _json_response(start_response, HTTPStatus.OK, {"results": SERVICE.replay(cases), "execution_allowed": False}, request_id, environ)
        if path == "/api/memory" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, {"records": SERVICE.memory_view(_query_limit(environ, 50))}, request_id, environ)
        if path == "/api/statistics" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, SERVICE.statistics(), request_id, environ)
        if path == "/api/outcome" and method == "POST":
            data = _read_json(environ)
            record = SERVICE.record_outcome(str(data.get("decision_id", "")), str(data.get("outcome", "")))
            return _json_response(start_response, HTTPStatus.OK, record.to_dict(), request_id, environ)
        if path == "/api/risk" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, SERVICE.risk_status(), request_id, environ)
        if path == "/api/news" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, SERVICE.news_status(_query_limit(environ, 10)), request_id, environ)
        if path == "/api/connections" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, SERVICE.connections(), request_id, environ)
        if path == "/api/learning" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, SERVICE.learning_summary(), request_id, environ)
        if path == "/api/learning/resources" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, {"resources": SERVICE.learning_resources_view(), "execution_allowed": False}, request_id, environ)
        if path == "/api/learning/resources" and method == "POST":
            resource = SERVICE.add_learning_resource(_read_json(environ))
            return _json_response(start_response, HTTPStatus.OK, {"resource": {**resource.__dict__, "content_type": resource.content_type.value, "status": resource.status.value}, "execution_allowed": False}, request_id, environ)
        if path == "/api/learning/sources" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, {"sources": SERVICE.learning_sources_view(), "execution_allowed": False}, request_id, environ)
        if path == "/api/learning/sources/screen" and method == "POST":
            source = SERVICE.screen_learning_source(_read_json(environ))
            return _json_response(start_response, HTTPStatus.OK, {"source": {**source.__dict__, "source_type": source.source_type.value, "status": source.status.value}, "operation_eligible": False}, request_id, environ)
        if path == "/api/learning/sources/validate" and method == "POST":
            data = _read_json(environ)
            source = SERVICE.learning_sources.get(str(data.get("source_id", "")))
            if source is None:
                raise ValueError("source_id não encontrado")
            updated = SERVICE.validate_learning_source(source, content_verified=bool(data.get("content_verified", False)), security_checked=bool(data.get("security_checked", False)))
            return _json_response(start_response, HTTPStatus.OK, {"source": {**updated.__dict__, "source_type": updated.source_type.value, "status": updated.status.value}, "operation_eligible": False}, request_id, environ)
        if path == "/api/learning/sources/admit" and method == "POST":
            data = _read_json(environ)
            source = SERVICE.learning_sources.get(str(data.get("source_id", "")))
            if source is None:
                raise ValueError("source_id não encontrado")
            updated = SERVICE.admit_learning_knowledge(source, knowledge_validated=bool(data.get("knowledge_validated", False)))
            return _json_response(start_response, HTTPStatus.OK, {"source": {**updated.__dict__, "source_type": updated.source_type.value, "status": updated.status.value}, "operation_eligible": False}, request_id, environ)
        if path == "/api/learning/observations" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, {"observations": SERVICE.learning_observations_view(), "execution_allowed": False}, request_id, environ)
        if path == "/api/learning/observations" and method == "POST":
            observation = SERVICE.add_learning_observation(_read_json(environ))
            return _json_response(start_response, HTTPStatus.OK, {"observation": observation.__dict__, "execution_allowed": False, "learning_authorizes_trading": False}, request_id, environ)
        if path == "/api/learning/activities" and method == "GET":
            return _json_response(start_response, HTTPStatus.OK, {"activities": SERVICE.learning_activities_view(), "execution_allowed": False}, request_id, environ)
        if path == "/api/learning/activities" and method == "POST":
            activity = SERVICE.add_learning_activity(_read_json(environ))
            return _json_response(start_response, HTTPStatus.OK, {"activity": activity.__dict__, "execution_allowed": False}, request_id, environ)
        if path == "/api/learning/professor/activity" and method == "POST":
            activity = SERVICE.generate_professor_activity(_read_json(environ))
            return _json_response(start_response, HTTPStatus.OK, {"activity": activity.__dict__, "execution_allowed": False, "learning_authorizes_trading": False}, request_id, environ)
        if path == "/api/learning/attempts" and method == "POST":
            attempt = SERVICE.add_learning_attempt(_read_json(environ))
            return _json_response(start_response, HTTPStatus.OK, {"attempt": attempt.__dict__, "execution_allowed": False}, request_id, environ)
        if path in {"/", "/index.html"} and method == "GET":
            return _file_response(start_response, WEB_DIR / "index.html", "text/html; charset=utf-8", request_id, environ)
        if path == "/manifest.webmanifest" and method == "GET":
            return _file_response(start_response, WEB_DIR / "manifest.webmanifest", "application/manifest+json; charset=utf-8", request_id, environ)
    except SupabaseAuthError as exc:
        status = HTTPStatus(exc.status_code)
        return _json_response(start_response, status, {"error": str(exc), "request_id": request_id, "execution_allowed": False}, request_id, environ)
    except PermissionError as exc:
        return _json_response(start_response, HTTPStatus.FORBIDDEN, {"error": str(exc), "request_id": request_id}, request_id, environ)
    except RuntimeError:
        return _json_response(start_response, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "serviço de persistência indisponível ou não configurado", "request_id": request_id, "execution_allowed": False}, request_id, environ)
    except (TypeError, ValueError, json.JSONDecodeError):
        return _json_response(start_response, HTTPStatus.BAD_REQUEST, {"error": "Entrada inválida", "request_id": request_id}, request_id, environ)

    headers = [("Content-Type", "text/plain; charset=utf-8")]
    headers.extend(SECURITY.headers(request_id))
    start_response("404 Not Found", headers)
    _audit(environ, request_id, 404)
    return [b"Not Found"]


class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
    """Serve each request independently so a slow route cannot block local health probes."""

    daemon_threads = True
    block_on_close = False


def _default_bind_host(environ=None) -> str:
    """Bind loopback for local runs and all interfaces inside hosted containers."""
    settings = os.environ if environ is None else environ
    configured = str(settings.get("CONTROLADOR_BIND_HOST", "")).strip()
    if configured:
        return configured
    return "0.0.0.0" if settings.get("PORT") else "127.0.0.1"


def run(host: str | None = None, port: int | None = None) -> None:
    selected_host = host or _default_bind_host()
    selected_port = port or int(os.environ.get("PORT", "8000"))
    lock = RuntimeProcessLock(RUNTIME_DIR / "controlador-runtime.lock")
    with lock:
        with make_server(
            selected_host,
            selected_port,
            application,
            server_class=ThreadingWSGIServer,
        ) as server:
            print(f"Controlador Trading em http://{selected_host}:{selected_port}")
            server.serve_forever()


if __name__ == "__main__":
    run()
