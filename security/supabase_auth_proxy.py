"""Minimal Supabase Auth proxy for the browser session.

Passwords and refresh tokens are forwarded only to the configured HTTPS Supabase
Auth endpoint. This module never logs credentials and returns only the session
fields the same-origin browser needs.
"""
from __future__ import annotations

import json
import os
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen


class SupabaseAuthError(RuntimeError):
    """Safe, user-facing authentication failure without upstream secrets."""

    def __init__(self, message: str, status_code: int = 503):
        super().__init__(message)
        self.status_code = status_code


def _configuration(environ=None) -> tuple[str, str]:
    settings = os.environ if environ is None else environ
    base_url = str(settings.get("SUPABASE_URL", "")).strip().rstrip("/")
    anon_key = str(settings.get("SUPABASE_ANON_KEY", "")).strip()
    parsed = urlparse(base_url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise SupabaseAuthError("Autenticação remota não configurada com HTTPS.")
    if not anon_key:
        raise SupabaseAuthError("Autenticação remota ainda não foi configurada.")
    return base_url, anon_key


def is_supabase_auth_configured(environ=None) -> bool:
    try:
        _configuration(environ)
        return True
    except SupabaseAuthError:
        return False


def _request(path: str, payload: dict, *, environ=None, opener: Callable = urlopen) -> dict:
    base_url, anon_key = _configuration(environ)
    request = Request(
        f"{base_url}/auth/v1/{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "apikey": anon_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with opener(request, timeout=10) as response:
            raw = response.read(256 * 1024)
    except HTTPError as exc:
        # Do not relay provider details, which may include account or policy data.
        if exc.code in {400, 401}:
            status_code, message = 401, "Credenciais inválidas ou sessão recusada pelo provedor."
        elif exc.code == 429:
            status_code, message = 429, "O provedor limitou tentativas. Aguarde antes de tentar novamente."
        else:
            status_code, message = 503, "Provedor de autenticação indisponível no momento."
        raise SupabaseAuthError(message, status_code) from None
    except (URLError, TimeoutError, OSError):
        raise SupabaseAuthError("Provedor de autenticação indisponível no momento.") from None
    try:
        result = json.loads(raw or b"{}")
    except (TypeError, ValueError):
        raise SupabaseAuthError("Resposta inválida do provedor de autenticação.") from None
    if not isinstance(result, dict):
        raise SupabaseAuthError("Resposta inválida do provedor de autenticação.")
    return result


def _session_fields(result: dict) -> dict:
    access_token = result.get("access_token")
    refresh_token = result.get("refresh_token")
    expires_in = result.get("expires_in")
    token_type = result.get("token_type", "bearer")
    user = result.get("user")
    if not isinstance(access_token, str) or not access_token:
        raise SupabaseAuthError("O provedor não retornou uma sessão válida.")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise SupabaseAuthError("O provedor não retornou renovação de sessão.")
    if not isinstance(expires_in, (int, float)) or isinstance(expires_in, bool) or expires_in <= 0:
        raise SupabaseAuthError("O provedor retornou validade de sessão inválida.")
    if not isinstance(user, dict):
        raise SupabaseAuthError("O provedor não retornou o usuário autenticado.")
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_in": int(expires_in),
        "token_type": str(token_type).lower(),
        "user": {
            "id": str(user.get("id", "")),
            "email": str(user.get("email", "")),
        },
    }


def sign_in_with_password(email: str, password: str, *, environ=None, opener: Callable = urlopen) -> dict:
    normalized_email = str(email or "").strip()
    secret = str(password or "")
    if not normalized_email or len(normalized_email) > 320 or "@" not in normalized_email:
        raise SupabaseAuthError("Informe um e-mail válido.", 400)
    if not secret or len(secret) > 1024:
        raise SupabaseAuthError("Informe a senha da conta.", 400)
    result = _request(
        "token?grant_type=password",
        {"email": normalized_email, "password": secret},
        environ=environ,
        opener=opener,
    )
    return _session_fields(result)


def refresh_session(refresh_token: str, *, environ=None, opener: Callable = urlopen) -> dict:
    token = str(refresh_token or "")
    if not token or len(token) > 4096:
        raise SupabaseAuthError("Sessão ausente ou inválida. Entre novamente.")
    result = _request(
        "token?grant_type=refresh_token",
        {"refresh_token": token},
        environ=environ,
        opener=opener,
    )
    return _session_fields(result)


def sign_out(access_token: str, *, environ=None, opener: Callable = urlopen) -> None:
    token = str(access_token or "")
    if not token or len(token) > 8192:
        raise SupabaseAuthError("Sessão ausente ou inválida.")
    base_url, anon_key = _configuration(environ)
    request = Request(
        f"{base_url}/auth/v1/logout",
        data=b"",
        headers={"apikey": anon_key, "Authorization": f"Bearer {token}"},
        method="POST",
    )
    try:
        with opener(request, timeout=10):
            return
    except HTTPError:
        raise SupabaseAuthError("Não foi possível encerrar a sessão no provedor.") from None
    except (URLError, TimeoutError, OSError):
        raise SupabaseAuthError("Provedor de autenticação indisponível no momento.") from None
