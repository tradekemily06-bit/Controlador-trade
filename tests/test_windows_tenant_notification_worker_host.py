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



def test_worker_factory_requires_complete_owner_scoped_dependencies():
    with pytest.raises(RuntimeError, match="omitted required"):
        host._validated_dependencies({"owner_provider": lambda: []})

    with pytest.raises(RuntimeError, match="full application runtime"):
        host._validated_dependencies({
            "owner_provider": lambda: [],
            "owner_validator": lambda *_: True,
            "outbox_factory": lambda *_: object(),
            "sink": type("Sink", (), {"deliver": lambda self, *_: None})(),
            "standalone_runtime": object(),
        })


def test_worker_factory_rejects_invalid_dependencies_and_unsafe_settings():
    valid = {
        "owner_provider": lambda: [],
        "owner_validator": lambda *_: True,
        "outbox_factory": lambda *_: object(),
        "sink": type("Sink", (), {"deliver": lambda self, *_: None})(),
    }
    with pytest.raises(RuntimeError, match="must be callable"):
        host._validated_dependencies({**valid, "owner_validator": None})
    with pytest.raises(RuntimeError, match="must implement deliver"):
        host._validated_dependencies({
            **valid,
            "sink": type("SendOnlySink", (), {"send": lambda self, *_: None})(),
        })
    with pytest.raises(RuntimeError, match="outside safe bounds"):
        host._validated_dependencies({**valid, "lease_seconds": 0})
    with pytest.raises(RuntimeError, match="outside safe bounds"):
        host._validated_dependencies({**valid, "batch_size": 100000})
    with pytest.raises(RuntimeError, match="outside safe bounds"):
        host._validated_dependencies({**valid, "poll_interval_seconds": float("inf")})
    with pytest.raises(RuntimeError, match="at least poll_interval_seconds"):
        host._validated_dependencies({
            **valid,
            "poll_interval_seconds": 60,
            "failure_backoff_max_seconds": 30,
        })


def test_worker_factory_accepts_bounded_owner_scoped_dependencies():
    valid = {
        "owner_provider": lambda: [],
        "owner_validator": lambda *_: True,
        "outbox_factory": lambda *_: object(),
        "sink": type("Sink", (), {"deliver": lambda self, *_: None})(),
        "poll_interval_seconds": 1.5,
        "batch_size": 25,
        "max_owners_per_cycle": 100,
        "lease_seconds": 90,
        "failure_backoff_max_seconds": 120,
    }
    dependencies, options = host._validated_dependencies(valid)
    assert dependencies["owner_provider"] is valid["owner_provider"]
    assert options == {
        "poll_interval_seconds": 1.5,
        "batch_size": 25,
        "max_owners_per_cycle": 100,
        "lease_seconds": 90.0,
        "failure_backoff_max_seconds": 120.0,
    }
