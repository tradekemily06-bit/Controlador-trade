from __future__ import annotations

import socket

import pytest

from integration.pinned_webpush_transport import (
    UnsafePushDestination,
    build_pinned_push_session,
    resolve_public_push_ip,
)


ENDPOINT = "https://updates.push.services.mozilla.com/push/v1/token"


def _answers(*addresses):
    return lambda host, port, type: [
        (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM,
         socket.IPPROTO_TCP, "", (address, port))
        for address in addresses
    ]


def test_resolver_pins_public_address_and_preserves_endpoint_hostname():
    host, pinned_ip = resolve_public_push_ip(ENDPOINT, resolver=_answers("8.8.8.8"))
    assert host == "updates.push.services.mozilla.com"
    assert pinned_ip == "8.8.8.8"


@pytest.mark.parametrize("bad_ip", [
    "127.0.0.1", "10.0.0.4", "172.16.0.1", "192.168.1.1",
    "169.254.169.254", "::1", "fc00::1", "fe80::1",
])
def test_resolver_rejects_non_public_addresses(bad_ip):
    with pytest.raises(UnsafePushDestination):
        resolve_public_push_ip(ENDPOINT, resolver=_answers(bad_ip))


def test_resolver_rejects_mixed_public_and_private_dns_answers():
    with pytest.raises(UnsafePushDestination, match="non-public"):
        resolve_public_push_ip(ENDPOINT, resolver=_answers("8.8.8.8", "10.0.0.5"))


def test_resolver_rejects_empty_dns_answer():
    with pytest.raises(UnsafePushDestination, match="no A or AAAA"):
        resolve_public_push_ip(ENDPOINT, resolver=_answers())


def test_transport_disables_ambient_proxy_and_uses_pinned_ip_adapter():
    session = build_pinned_push_session(ENDPOINT, resolver=_answers("1.1.1.1"))
    try:
        assert session.trust_env is False
        adapter = session.get_adapter("https://")
        assert adapter.max_retries.total == 0
        assert adapter.poolmanager._pinned_ip == "1.1.1.1"
    finally:
        session.close()


def test_https_connection_opens_socket_to_the_pinned_ip(monkeypatch):
    from integration.pinned_webpush_transport import _PinnedHTTPSConnection

    calls = []
    sentinel = object()
    monkeypatch.setattr(
        "integration.pinned_webpush_transport.socket.create_connection",
        lambda address, timeout, source_address=None: calls.append(
            (address, timeout, source_address)
        ) or sentinel,
    )
    connection = _PinnedHTTPSConnection(
        host="updates.push.services.mozilla.com",
        port=443,
        pinned_ip="8.8.8.8",
    )
    assert connection._new_conn() is sentinel
    assert calls[0][0] == ("8.8.8.8", 443)
    assert connection.host == "updates.push.services.mozilla.com"


def test_session_forces_redirects_off(monkeypatch):
    import requests
    from integration.pinned_webpush_transport import _NoRedirectSession

    calls = []
    monkeypatch.setattr(
        requests.Session,
        "post",
        lambda self, url, *args, **kwargs: calls.append(kwargs) or object(),
    )
    session = _NoRedirectSession()
    try:
        session.post(ENDPOINT, data=b"encrypted")
    finally:
        session.close()
    assert calls[0]["allow_redirects"] is False
