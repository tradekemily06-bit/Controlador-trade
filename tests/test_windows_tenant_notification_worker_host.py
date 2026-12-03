from __future__ import annotations

import json
import sys
import types
from pathlib import Path

import pytest

from integration import windows_tenant_notification_worker_host as host


def test_health_file_is_atomic_minimal_and_secret_free(tmp_path):
    target = tmp_path / "nested" / "health.json"
    host._write_health(
        target,
        {
            "state": "RUNNING",
            "healthy": True,
            "running": True,
            "consecutive_failures": 0,
            "last_cycle_age_seconds": 1.25,
            "stale_after_seconds": 30,
            "last_error": "must not be exported",
            "payload": {"secret": "must not be exported"},
        },
    )
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["state"] == "RUNNING"
    assert payload["healthy"] is True
    assert payload["pid"] > 0
    assert "last_error" not in payload
    assert "payload" not in payload
    assert list(target.parent.glob("*.tmp")) == []


def test_factory_loader_requires_explicit_callable(monkeypatch):
    module = types.ModuleType("test_notification_worker_factory")
    module.build = lambda: {"owner_provider": lambda: []}
    monkeypatch.setitem(sys.modules, module.__name__, module)
    assert host._load_factory("test_notification_worker_factory:build") is module.build
    with pytest.raises(RuntimeError):
        host._load_factory("test_notification_worker_factory:missing")
    with pytest.raises(RuntimeError):
        host._load_factory("not-a-reference")
