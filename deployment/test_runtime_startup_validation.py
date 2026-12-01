from __future__ import annotations

import pytest

from deployment import validate_runtime_startup as validator


def _healthy_payloads():
    return {
        "/api/health/live": {"ok": True, "live": True},
        "/api/health": {
            "ok": True,
            "mode": "SIMULACAO",
            "execution_allowed": False,
            "real": "DESABILITADO",
            "health": "WARNING",
            "mt5_demo": "NOT_CONNECTED",
            "operational_observability": {
                "execution": {"allowed": False, "real": "DISABLED"}
            },
            "real_runtime": {
                "real_execution_allowed": False,
                "explicitly_enabled": False,
            },
        },
        "/api/status": {
            "execution_allowed": False,
            "real": "DESABILITADO",
        },
        "/api/runtime/real/status": {
            "real_execution_allowed": False,
            "explicitly_enabled": False,
        },
    }


def test_post_startup_validation_uses_health_when_liveness_route_is_missing(monkeypatch, tmp_path):
    payloads = _healthy_payloads()
    requested = []

    def fake_get_json(self, path):
        requested.append(path)
        if path == "/api/health/live":
            raise RuntimeError("/api/health/live: HTTP 404: Not Found")
        return 200, payloads[path]

    monkeypatch.setattr(validator.ReadOnlyProbe, "get_json", fake_get_json)
    (tmp_path / "controlador-supervisor-status.json").write_text(
        '{"state":"HEALTHY"}', encoding="utf-8"
    )

    report = validator.validate_post_startup(
        "http://127.0.0.1:8000", runtime_dir=tmp_path
    )

    assert report["result"] == "PASS"
    assert requested == [
        "/api/health/live",
        "/api/health",
        "/api/status",
        "/api/runtime/real/status",
    ]
    assert any(
        "alternativa de liveness" in item["check"] and item["result"] == "PASS"
        for item in report["checks"]
    )


def test_post_startup_validation_does_not_hide_non_404_liveness_errors(monkeypatch):
    def fake_get_json(self, path):
        raise RuntimeError(f"{path}: HTTP 503: unavailable")

    monkeypatch.setattr(validator.ReadOnlyProbe, "get_json", fake_get_json)

    with pytest.raises(RuntimeError, match="HTTP 503"):
        validator.validate_post_startup("http://127.0.0.1:8000")


def test_post_startup_validation_checks_all_read_only_safety_contracts(monkeypatch, tmp_path):
    payloads = _healthy_payloads()
    requested = []

    def fake_get_json(self, path):
        requested.append(path)
        return 200, payloads[path]

    monkeypatch.setattr(validator.ReadOnlyProbe, "get_json", fake_get_json)

    (tmp_path / "controlador-supervisor-status.json").write_text(
        '{"state":"HEALTHY"}', encoding="utf-8"
    )
    report = validator.validate_post_startup(
        "http://127.0.0.1:8000", runtime_dir=tmp_path
    )

    assert report["result"] == "PASS"
    assert report["supervisor_state"] == "HEALTHY"
    assert report["read_only"] is True
    assert report["mutation_routes_called"] is False
    assert report["order_routes_called"] is False
    assert requested == [
        "/api/health/live",
        "/api/health",
        "/api/status",
        "/api/runtime/real/status",
    ]
    assert all(item["result"] == "PASS" for item in report["checks"])


@pytest.mark.parametrize(
    ("path", "field", "unsafe_value"),
    [
        ("/api/health", "execution_allowed", True),
        ("/api/health", "real", "ENABLED"),
        ("/api/health", "mode", "REAL"),
        ("/api/runtime/real/status", "explicitly_enabled", True),
        ("/api/runtime/real/status", "real_execution_allowed", True),
    ],
)
def test_post_startup_validation_fails_closed_on_unsafe_runtime_state(
    monkeypatch, path, field, unsafe_value
):
    payloads = _healthy_payloads()
    payloads[path][field] = unsafe_value

    def fake_get_json(self, requested_path):
        return 200, payloads[requested_path]

    monkeypatch.setattr(validator.ReadOnlyProbe, "get_json", fake_get_json)

    with pytest.raises(RuntimeError):
        validator.validate_post_startup("http://127.0.0.1:8000")


def test_post_startup_validation_rejects_supervisor_attention_and_maintenance_marker(
    monkeypatch, tmp_path
):
    payloads = _healthy_payloads()

    def fake_get_json(self, path):
        return 200, payloads[path]

    monkeypatch.setattr(validator.ReadOnlyProbe, "get_json", fake_get_json)
    (tmp_path / "controlador-supervisor-status.json").write_text(
        '{"state":"ATTENTION"}', encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="HEALTHY"):
        validator.validate_post_startup(
            "http://127.0.0.1:8000", runtime_dir=tmp_path
        )

    (tmp_path / "controlador-supervisor-status.json").write_text(
        '{"state":"HEALTHY"}', encoding="utf-8"
    )
    (tmp_path / "maintenance.lock").write_text("maintenance", encoding="utf-8")
    with pytest.raises(RuntimeError, match="marcador de manutenção"):
        validator.validate_post_startup(
            "http://127.0.0.1:8000", runtime_dir=tmp_path
        )
