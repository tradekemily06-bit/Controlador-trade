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


def _write_test_ca(tmp_path, name):
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, name),
    ])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path = tmp_path / f"{name}.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return key, cert, cert_path


def _write_test_server_certificate(tmp_path, ca_key, ca_cert):
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "push.test"),
    ])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca_cert.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("push.test")]),
            critical=False,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key_path = tmp_path / "push-test-key.pem"
    cert_path = tmp_path / "push-test-cert.pem"
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    ))
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path


def _start_local_tls_push_server(cert_path, key_path):
    import ssl
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            body_length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(body_length)
            body = b"accepted"
            self.send_response(201)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert_path), str(key_path))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_pinned_transport_performs_trusted_tls_handshake_and_rejects_untrusted_ca(tmp_path):
    import requests
    from integration.pinned_webpush_transport import _PinnedIPAdapter

    trusted_key, trusted_ca, trusted_ca_path = _write_test_ca(tmp_path, "trusted-test-ca")
    server_cert, server_key = _write_test_server_certificate(
        tmp_path, trusted_key, trusted_ca
    )
    _, _, untrusted_ca_path = _write_test_ca(tmp_path, "untrusted-test-ca")
    server, thread = _start_local_tls_push_server(server_cert, server_key)
    endpoint = f"https://push.test:{server.server_port}/push/v1/test"

    trusted = requests.Session()
    trusted.trust_env = False
    trusted.verify = str(trusted_ca_path)
    trusted.mount("https://", _PinnedIPAdapter("127.0.0.1"))
    try:
        response = trusted.post(endpoint, data=b"encrypted-payload", timeout=3)
        assert response.status_code == 201
        assert response.content == b"accepted"
    finally:
        trusted.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)

    # The same hostname and pinned TCP destination must fail when the issuing
    # CA is not trusted. No verify=False path is permitted.
    server, thread = _start_local_tls_push_server(server_cert, server_key)
    untrusted = requests.Session()
    untrusted.trust_env = False
    untrusted.verify = str(untrusted_ca_path)
    untrusted.mount("https://", _PinnedIPAdapter("127.0.0.1"))
    try:
        with pytest.raises(requests.exceptions.SSLError):
            untrusted.post(
                f"https://push.test:{server.server_port}/push/v1/test",
                data=b"encrypted-payload",
                timeout=3,
            )
    finally:
        untrusted.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
