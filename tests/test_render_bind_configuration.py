from __future__ import annotations

from unittest.mock import patch

import pytest

from standalone_app import _configured_bind_port


def test_render_platform_port_takes_precedence_over_local_override():
    with patch.dict(
        "os.environ",
        {"PORT": "10000", "CONTROLADOR_BIND_PORT": "8765"},
        clear=True,
    ):
        assert _configured_bind_port() == 10000


def test_local_bind_port_remains_the_fallback_without_platform_port():
    with patch.dict("os.environ", {"CONTROLADOR_BIND_PORT": "8765"}, clear=True):
        assert _configured_bind_port() == 8765

    with patch.dict("os.environ", {}, clear=True):
        assert _configured_bind_port() == 8765


@pytest.mark.parametrize("value", ["", "abc", "0", "65536", "-1"])
def test_invalid_explicit_platform_port_fails_closed(value: str):
    with patch.dict(
        "os.environ",
        {"PORT": value, "CONTROLADOR_BIND_PORT": "8765"},
        clear=True,
    ):
        with pytest.raises(RuntimeError, match="PORT/CONTROLADOR_BIND_PORT"):
            _configured_bind_port()
