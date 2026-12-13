from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_standalone_container_defaults_to_loopback_and_expected_port():
    dockerfile = (ROOT / "Dockerfile.standalone").read_text(encoding="utf-8")
    assert "ENV CONTROLADOR_BIND_HOST=127.0.0.1" in dockerfile
    assert "ENV CONTROLADOR_BIND_PORT=8765" in dockerfile
    assert "ENV CONTROLADOR_BIND_HOST=0.0.0.0" not in dockerfile
