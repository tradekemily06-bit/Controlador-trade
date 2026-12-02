from __future__ import annotations

import ipaddress
import socket
from typing import Any, Callable
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.poolmanager import PoolManager, pool_classes_by_scheme as _pool_classes_by_scheme

from security.push_subscription_registry import _validate_endpoint


class UnsafePushDestination(ValueError):
    """The push endpoint did not resolve exclusively to globally routable IPs."""


def resolve_public_push_ip(
    endpoint: str,
    *,
    resolver: Callable[..., Any] = socket.getaddrinfo,
) -> tuple[str, str]:
    """Resolve and pin one globally routable address before opening TLS.

    Every A/AAAA answer is checked. A mixed public/private answer is rejected,
    rather than selecting only the apparently safe answer.
    """
    _validate_endpoint(endpoint)
    parsed = urlsplit(endpoint)
    host = parsed.hostname
    if not host:
        raise UnsafePushDestination("push endpoint has no hostname")
    try:
        answers = resolver(host, parsed.port or 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise UnsafePushDestination("push endpoint DNS resolution failed") from exc
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for answer in answers:
        try:
            raw = answer[4][0]
            address = ipaddress.ip_address(raw.split("%", 1)[0])
        except (IndexError, TypeError, ValueError):
            raise UnsafePushDestination("push endpoint returned an invalid DNS address") from None
        if not address.is_global or address.is_multicast or address.is_unspecified:
            raise UnsafePushDestination("push endpoint resolved to a non-public IP address")
        addresses.append(address)
    if not addresses:
        raise UnsafePushDestination("push endpoint returned no A or AAAA records")
    # Keep the URL hostname for HTTP Host, TLS SNI and certificate verification;
    # only the TCP destination is replaced with the selected validated IP.
    return host, str(addresses[0])


class _PinnedHTTPSConnection(HTTPSConnection):
    def __init__(self, *args: Any, pinned_ip: str, **kwargs: Any) -> None:
        self._pinned_ip = pinned_ip
        super().__init__(*args, **kwargs)

    def _new_conn(self):
        return socket.create_connection(
            (self._pinned_ip, self.port),
            self.timeout,
            source_address=self.source_address,
        )


class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PinnedHTTPSConnection

    def __init__(self, *args: Any, pinned_ip: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if pinned_ip is not None:
            self.conn_kw["pinned_ip"] = pinned_ip


class _PinnedPoolManager(PoolManager):
    pool_classes_by_scheme = dict(_pool_classes_by_scheme)
    pool_classes_by_scheme["https"] = _PinnedHTTPSConnectionPool

    def __init__(self, *args: Any, pinned_ip: str, **kwargs: Any) -> None:
        self._pinned_ip = pinned_ip
        super().__init__(*args, **kwargs)
        # PoolManager initializes an instance-level registry, so override that
        # registry after its constructor rather than relying on a class attribute.
        self.pool_classes_by_scheme = dict(_pool_classes_by_scheme)
        self.pool_classes_by_scheme["https"] = _PinnedHTTPSConnectionPool

    def _new_pool(self, scheme: str, host: str, port: int, request_context=None):
        pool = super()._new_pool(scheme, host, port, request_context)
        if scheme == "https":
            pool.conn_kw["pinned_ip"] = self._pinned_ip
        return pool


class _PinnedIPAdapter(HTTPAdapter):
    def __init__(self, pinned_ip: str) -> None:
        self._pinned_ip = pinned_ip
        super().__init__(max_retries=0)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        self.poolmanager = _PinnedPoolManager(
            num_pools=connections,
            maxsize=maxsize,
            block=block,
            pinned_ip=self._pinned_ip,
            **pool_kwargs,
        )


class _NoRedirectSession(requests.Session):
    def post(self, url, *args, **kwargs):
        kwargs["allow_redirects"] = False
        return super().post(url, *args, **kwargs)


def build_pinned_push_session(endpoint: str, *, resolver=socket.getaddrinfo) -> requests.Session:
    _, pinned_ip = resolve_public_push_ip(endpoint, resolver=resolver)
    session = _NoRedirectSession()
    session.trust_env = False  # Never inherit HTTP(S)_PROXY or ambient proxy settings.
    session.mount("https://", _PinnedIPAdapter(pinned_ip))
    return session
