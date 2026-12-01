from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator


_current_assertion: ContextVar[str | None] = ContextVar(
    "controlador_postgres_tenant_assertion", default=None
)


def current_postgres_tenant_assertion() -> str | None:
    """Return the signed assertion bound to the current request or worker task."""
    return _current_assertion.get()


@contextmanager
def postgres_tenant_assertion_scope(assertion: str) -> Iterator[None]:
    if not isinstance(assertion, str) or not assertion or len(assertion) > 8192:
        raise ValueError("a valid signed PostgreSQL tenant assertion is required")
    if assertion.count(".") != 1:
        raise ValueError("malformed signed PostgreSQL tenant assertion")
    token = _current_assertion.set(assertion)
    try:
        yield
    finally:
        _current_assertion.reset(token)
