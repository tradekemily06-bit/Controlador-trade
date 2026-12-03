from __future__ import annotations

import ipaddress
import json
import os
import re
from http import HTTPStatus
from typing import Any, Callable
from urllib.parse import unquote, urlsplit

from security.push_subscription_registry import PushSubscriptionInput
from security.tenant_context import TenantContext
from security.tenant_storage import require_tenant_context


_MAX_PUSH_BODY = 8192
def _request_uses_verified_https(environ: dict[str, Any]) -> bool:
    if str(environ.get("wsgi.url_scheme", "")).lower() == "https":
        return True
    if (
        os.getenv("CONTROLADOR_TRUST_PROXY_TLS", "").strip().lower()
        not in {"1", "true", "yes"}
        or str(environ.get("HTTP_X_FORWARDED_PROTO", "")).strip().lower() != "https"
    ):
        return False
    peer = str(environ.get("REMOTE_ADDR", "")).strip()
    configured = os.getenv("CONTROLADOR_TRUSTED_PROXY_CIDRS", "")
    networks = [item.strip() for item in configured.split(",") if item.strip()]
    if not peer or not networks:
        return False
    try:
        address = ipaddress.ip_address(peer)
        return any(address in ipaddress.ip_network(item, strict=False) for item in networks)
    except ValueError:
        return False


_DEVICE_PATH = re.compile(r"^/api/push/subscriptions/([A-Za-z0-9._:-]{1,128})$")


class TenantPushSubscriptionWSGI:
    """Mountable same-origin WSGI routes for tenant-owned push subscriptions.

    Authentication is delegated to the host's trusted identity middleware.
    This module deliberately does not parse caller-supplied tenant IDs or trust
    arbitrary identity headers. Mutation authorization (including CSRF checks
    where cookie sessions are used) is a separate mandatory host callback.
    """

    def __init__(
        self,
        registry,
        *,
        context_resolver: Callable[[dict[str, Any]], TenantContext | None],
        mutation_authorizer: Callable[[dict[str, Any]], bool],
        public_key_provider: Callable[[], str] | None = None,
        receipt_service=None,
        allowed_origin: str | None = None,
    ) -> None:
        if registry is None:
            raise ValueError("push subscription registry is required")
        if not callable(context_resolver) or not callable(mutation_authorizer):
            raise ValueError("trusted context and mutation authorization callbacks are required")
        if public_key_provider is not None and not callable(public_key_provider):
            raise ValueError("public_key_provider must be callable")
        self.registry = registry
        self.context_resolver = context_resolver
        self.mutation_authorizer = mutation_authorizer
        if receipt_service is not None:
            parsed_origin = urlsplit(allowed_origin or "")
            try:
                origin_port = parsed_origin.port
            except ValueError as exc:
                raise ValueError("an exact HTTPS allowed_origin is required for receipt acknowledgements") from exc
            if (
                parsed_origin.scheme != "https"
                or not parsed_origin.hostname
                or parsed_origin.username is not None
                or parsed_origin.password is not None
                or parsed_origin.path not in {"", "/"}
                or parsed_origin.query
                or parsed_origin.fragment
            ):
                raise ValueError("an exact HTTPS allowed_origin is required for receipt acknowledgements")
            origin_host = parsed_origin.hostname.lower()
            if ":" in origin_host and not origin_host.startswith("["):
                origin_host = f"[{origin_host}]"
            normalized_origin = f"https://{origin_host}" + (f":{origin_port}" if origin_port is not None else "")
            if not callable(getattr(receipt_service, "acknowledge", None)):
                raise ValueError("receipt_service must implement acknowledge")
        else:
            normalized_origin = None
        self.public_key_provider = public_key_provider
        self.receipt_service = receipt_service
        self.allowed_origin = normalized_origin

    @staticmethod
    def _response(start_response, status: HTTPStatus, payload: dict[str, Any]):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        headers = [
            ("Content-Type", "application/json; charset=utf-8"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
        ]
        start_response(f"{status.value} {status.phrase}", headers)
        return [body]

    @staticmethod
    def _body(environ: dict[str, Any]) -> dict[str, Any]:
        content_type = str(environ.get("CONTENT_TYPE", "")).split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            raise ValueError("content type must be application/json")
        raw_length = environ.get("CONTENT_LENGTH") or "0"
        try:
            length = int(raw_length)
        except (TypeError, ValueError) as exc:
            raise ValueError("content length is invalid") from exc
        if length < 0 or length > _MAX_PUSH_BODY:
            raise ValueError("push subscription payload exceeds the allowed limit")
        raw = environ.get("wsgi.input").read(length)
        if len(raw) != length:
            raise ValueError("push subscription payload is incomplete")
        payload = json.loads(raw or b"{}")
        if not isinstance(payload, dict):
            raise ValueError("payload must be a JSON object")
        return payload

    def __call__(self, environ, start_response):
        method = str(environ.get("REQUEST_METHOD", "GET")).upper()
        path = urlsplit(str(environ.get("PATH_INFO", "/"))).path
        if path not in {"/api/push/subscriptions", "/api/push/public-key", "/api/push/receipts/ack"} and not _DEVICE_PATH.fullmatch(path):
            return None
        if method not in {"GET", "POST", "DELETE"}:
            return self._response(start_response, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"})

        if path == "/api/push/receipts/ack":
            if method != "POST":
                return self._response(start_response, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"})
            if self.receipt_service is None or self.allowed_origin is None:
                return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "push receipt service is not configured"})
            if not _request_uses_verified_https(environ):
                return self._response(start_response, HTTPStatus.FORBIDDEN, {"error": "receipt ACK requires HTTPS"})
            if environ.get("HTTP_ORIGIN") != self.allowed_origin:
                return self._response(start_response, HTTPStatus.FORBIDDEN, {"error": "receipt origin is not allowed"})
            try:
                payload = self._body(environ)
                token = payload.get("token")
                if not isinstance(token, str) or not token:
                    raise ValueError("receipt token is required")
                result = self.receipt_service.acknowledge(token)
                return self._response(start_response, HTTPStatus.OK, result)
            except PermissionError:
                return self._response(start_response, HTTPStatus.FORBIDDEN, {"error": "receipt token is invalid or expired"})
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                return self._response(start_response, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except Exception:
                return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "push receipt service unavailable"})

        try:
            context = self.context_resolver(environ)
            owner = require_tenant_context(context)
        except Exception:
            return self._response(start_response, HTTPStatus.UNAUTHORIZED, {"error": "authenticated tenant identity required"})

        if method in {"POST", "DELETE"}:
            try:
                authorized = self.mutation_authorizer(environ) is True
            except Exception:
                authorized = False
            if not authorized:
                return self._response(start_response, HTTPStatus.FORBIDDEN, {"error": "subscription mutation not authorized"})

        try:
            if path == "/api/push/public-key" and method == "GET":
                if self.public_key_provider is None:
                    return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "push public key is not configured"})
                public_key = self.public_key_provider()
                if not isinstance(public_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{80,100}", public_key):
                    return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "push public key is unavailable"})
                return self._response(start_response, HTTPStatus.OK, {"public_key": public_key})
            if path == "/api/push/subscriptions":
                if method == "GET":
                    return self._response(start_response, HTTPStatus.OK, {
                        "devices": self.registry.list_devices(owner),
                        "scope": "TENANT_AND_SUBJECT",
                    })
                if method == "POST":
                    payload = self._body(environ)
                    device_id = payload.get("device_id")
                    subscription = payload.get("subscription")
                    if not isinstance(subscription, dict):
                        raise ValueError("subscription must be an object")
                    if set(subscription) - {"endpoint", "keys", "expirationTime"}:
                        raise ValueError("subscription contains unsupported fields")
                    keys = subscription.get("keys")
                    if not isinstance(keys, dict) or set(keys) != {"p256dh", "auth"}:
                        raise ValueError("subscription keys must contain p256dh and auth")
                    result = self.registry.register(
                        owner,
                        device_id,
                        PushSubscriptionInput(
                            endpoint=subscription.get("endpoint"),
                            p256dh=keys.get("p256dh"),
                            auth=keys.get("auth"),
                            expiration_time=subscription.get("expirationTime"),
                        ),
                    )
                    return self._response(start_response, HTTPStatus.CREATED, {"device": result})
            match = _DEVICE_PATH.fullmatch(path)
            if match and method == "DELETE":
                device_id = unquote(match.group(1))
                result = self.registry.revoke(owner, device_id)
                return self._response(start_response, HTTPStatus.OK, {"device": result})
            return self._response(start_response, HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method not allowed"})
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            return self._response(start_response, HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception:
            # Keep cryptographic/storage/provider internals out of HTTP responses.
            return self._response(start_response, HTTPStatus.SERVICE_UNAVAILABLE, {"error": "push subscription service unavailable"})



def mount_tenant_push_routes(application, push_routes: TenantPushSubscriptionWSGI):
    """Mount tenant push routes before the existing WSGI application.

    The host remains responsible for constructing push_routes with trusted
    identity, mutation authorization, durable registry/receipt storage, secret
    providers and the exact HTTPS frontend origin.
    """
    if not callable(application) or not callable(push_routes):
        raise TypeError("WSGI application and push routes are required")

    def mounted(environ, start_response):
        response = push_routes(environ, start_response)
        if response is not None:
            return response
        return application(environ, start_response)

    return mounted
