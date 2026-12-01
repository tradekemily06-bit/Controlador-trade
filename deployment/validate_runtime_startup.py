from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class ReadOnlyProbe:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get_json(self, path: str) -> tuple[int, dict[str, Any]]:
        request = urllib.request.Request(
            self.base_url + path,
            headers={"Accept": "application/json", "Connection": "close", "User-Agent": "ControladorPostStartValidation/1.0"},
            method="GET",
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                status = int(response.status)
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"{path}: HTTP {exc.code}: {body[:500]}") from exc
        except (OSError, TimeoutError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"{path}: probe falhou: {type(exc).__name__}: {exc}") from exc
        if not isinstance(payload, dict):
            raise RuntimeError(f"{path}: resposta não é um objeto JSON")
        return status, payload


def _require(condition: bool, message: str, checks: list[dict[str, str]]) -> None:
    checks.append({"check": message, "result": "PASS" if condition else "FAIL"})
    if not condition:
        raise RuntimeError(message)


def validate_post_startup(base_url: str, timeout: float = 5.0, runtime_dir: str | Path | None = None) -> dict[str, Any]:
    """Read-only post-startup verification; never calls mutation or execution routes."""
    probe = ReadOnlyProbe(base_url, timeout)
    checks: list[dict[str, str]] = []

    health: dict[str, Any] | None = None
    try:
        status, live = probe.get_json("/api/health/live")
        _require(status == 200 and live.get("ok") is True and live.get("live") is True,
                 "liveness HTTP 200 e contrato live=true", checks)
    except RuntimeError as exc:
        if "HTTP 404" not in str(exc):
            raise
        status, health = probe.get_json("/api/health")
        _require(status == 200 and health.get("ok") is True,
                 "health HTTP 200 aceito como alternativa de liveness (rota live indisponível)", checks)

    if health is None:
        status, health = probe.get_json("/api/health")
    _require(status == 200 and health.get("ok") is True, "health detalhado HTTP 200 e ok=true", checks)
    _require(health.get("mode") == "SIMULACAO", "modo SIMULACAO", checks)
    _require(health.get("execution_allowed") is False, "execution_allowed=false", checks)
    _require(health.get("real") == "DESABILITADO", "REAL declarado DESABILITADO", checks)

    observability = health.get("operational_observability")
    execution = observability.get("execution") if isinstance(observability, dict) else None
    _require(isinstance(execution, dict) and execution.get("allowed") is False,
             "gate operacional de execução bloqueado", checks)
    _require(isinstance(execution, dict) and execution.get("real") == "DISABLED",
             "gate operacional confirma REAL DISABLED", checks)

    real_runtime = health.get("real_runtime")
    _require(isinstance(real_runtime, dict) and real_runtime.get("real_execution_allowed") is False,
             "runtime REAL confirma execução desabilitada", checks)
    _require(isinstance(real_runtime, dict) and real_runtime.get("explicitly_enabled") is False,
             "runtime REAL não foi explicitamente habilitado", checks)

    status_code, status_payload = probe.get_json("/api/status")
    _require(status_code == 200 and status_payload.get("execution_allowed") is False,
             "/api/status mantém execução bloqueada", checks)
    _require(status_payload.get("real") == "DESABILITADO", "/api/status mantém REAL desabilitado", checks)

    real_code, real_payload = probe.get_json("/api/runtime/real/status")
    _require(real_code == 200 and real_payload.get("real_execution_allowed") is False,
             "endpoint independente REAL mantém execução desabilitada", checks)
    _require(real_payload.get("explicitly_enabled") is False,
             "endpoint independente REAL não está explicitamente habilitado", checks)

    supervisor_state = None
    if runtime_dir is not None:
        runtime = Path(runtime_dir).expanduser()
        status_path = runtime / "controlador-supervisor-status.json"
        maintenance_path = runtime / "maintenance.lock"
        try:
            supervisor = json.loads(status_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"estado do supervisor ausente ou inválido: {status_path}: {exc}") from exc
        supervisor_state = str(supervisor.get("state", "")).upper()
        _require(supervisor_state == "HEALTHY",
                 "supervisor do Controlador declarou HEALTHY", checks)
        _require(not maintenance_path.exists(),
                 "marcador de manutenção ausente após reinicialização", checks)

    return {
        "result": "PASS",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "base_url": base_url.rstrip("/"),
        "read_only": True,
        "mutation_routes_called": False,
        "order_routes_called": False,
        "mode": health.get("mode"),
        "execution_allowed": health.get("execution_allowed"),
        "real": health.get("real"),
        "health": health.get("health"),
        "supervisor_state": supervisor_state,
        "mt5_demo": health.get("mt5_demo"),
        "checks": checks,
        "notes": [
            "Aprovado somente para os endpoints consultados nesta execução.",
            "Não comprova autenticação Cloudflare Access, reinício após reboot, nem conectividade DEMO real.",
            "Não habilita execução nem altera configuração.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only post-startup safety validation for Controlador runtime.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000", help="Runtime URL; use loopback for host-local validation.")
    parser.add_argument("--timeout", type=float, default=5.0, help="Timeout in seconds for each GET request.")
    parser.add_argument("--runtime-dir", default="", help="Optional runtime directory; supervisor must be HEALTHY and maintenance.lock absent.")
    parser.add_argument("--report", default="", help="Optional JSON report path.")
    args = parser.parse_args()
    if args.timeout <= 0 or args.timeout > 60:
        parser.error("--timeout deve estar entre 0 e 60 segundos.")
    try:
        report = validate_post_startup(args.base_url, args.timeout, args.runtime_dir or None)
    except Exception as exc:
        report = {
            "result": "FAIL",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "base_url": args.base_url.rstrip("/"),
            "read_only": True,
            "error": f"{type(exc).__name__}: {exc}",
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        if args.report:
            Path(args.report).expanduser().write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return 1
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered)
    if args.report:
        report_path = Path(args.report).expanduser()
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(rendered, encoding="utf-8")
        print(f"REPORT: {report_path.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
