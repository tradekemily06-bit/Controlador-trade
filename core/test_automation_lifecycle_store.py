from core.automation_lifecycle_store import AutomationLifecycleStore
from core.p46_automation_lifecycle import AutomationLifecycle, AutomationLifecycleState
import pytest


def test_automation_lifecycle_survives_restart(tmp_path):
    path = tmp_path / "automation-lifecycle.json"
    store = AutomationLifecycleStore(path)
    lifecycle = AutomationLifecycle("cycle-1", AutomationLifecycleState.DISPATCHED)

    store.save(lifecycle)

    restarted = AutomationLifecycleStore(path)
    assert restarted.load()["cycle-1"] == lifecycle


def test_invalid_individual_lifecycle_entries_are_ignored(tmp_path):
    path = tmp_path / "automation-lifecycle.json"
    path.write_text(
        '{"version":1,"cycles":{"good":"COMPLETED","bad":"NOT_A_STATE","empty":""}}',
        encoding="utf-8",
    )

    loaded = AutomationLifecycleStore(path).load()

    assert loaded["good"].state is AutomationLifecycleState.COMPLETED
    assert "bad" not in loaded
    assert "empty" not in loaded


@pytest.mark.parametrize("raw", ["{broken", "[]", '{"version":1}', '{"cycles":[]}'])
def test_unreadable_or_invalid_lifecycle_snapshot_fails_closed(tmp_path, raw):
    path = tmp_path / "automation-lifecycle.json"
    path.write_text(raw, encoding="utf-8")

    with pytest.raises(ValueError, match="persistido|estrutura"):
        AutomationLifecycleStore(path).load()
