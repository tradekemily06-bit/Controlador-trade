from __future__ import annotations

from typing import Any


def public_status_cors_headers(
    environ: dict[str, Any],
    allowed_origins: str,
) -> list[tuple[str, str]]:
    """Allow browser reads of the public status endpoint from exact configured origins.

    This deliberately does not enable credentials, wildcard origins, or CORS for
    any authenticated or mutating API route.
    """
    if str(environ.get("PATH_INFO", "")) != "/api/auth/status":
        return []

    headers = [("Vary", "Origin")]
    origin = str(environ.get("HTTP_ORIGIN", "")).strip()
    if not origin or origin == "null":
        return headers

    allowed = {
        item.strip()
        for item in allowed_origins.split(",")
        if item.strip()
    }
    if origin in allowed:
        headers.append(("Access-Control-Allow-Origin", origin))
    return headers
