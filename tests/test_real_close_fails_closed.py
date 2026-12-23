from __future__ import annotations

import pytest

from core.real_runtime_controller import RealRuntimeController


def test_real_close_is_blocked_before_runtime_or_broker_access():
    # The guard must reject before touching the ledger, registry, or adapter.
    controller = RealRuntimeController.__new__(RealRuntimeController)

    with pytest.raises(PermissionError, match="Fechamento REAL bloqueado"):
        controller.close_and_reconcile(
            request_id="test-request",
            external_id="test-external-position",
        )
