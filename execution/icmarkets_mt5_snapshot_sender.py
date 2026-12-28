"""Send one signed, read-only IC Markets MT5 DEMO quote to the hosted receiver.

Required environment variables:
  CONTROLADOR_MT5_BRIDGE_SECRET  one-time secret provisioned by the app
  CONTROLADOR_MT5_SNAPSHOT_URL   full HTTPS URL ending in the connection route
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

from execution.icmarkets_mt5_readonly import (
    ICMarketsMT5ReadOnlyProbe,
    ICMarketsReadOnlyConfig,
    MT5ReadOnlyError,
)
from integration.mt5_snapshot_transport import snapshot_signature


def _post_snapshot(url: str, secret: str, payload: dict, timeout: int = 10) -> tuple[int, dict]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError("A URL de recebimento precisa ser HTTPS e não pode conter credenciais.")
    if len(secret) < 32:
        raise ValueError("Segredo de integração ausente ou inválido.")

    timestamp = str(int(time.time()))
    nonce = secrets.token_urlsafe(24)
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    # Match the server's existing convention: SHA-256(secret) is the HMAC key.
    hmac_key = hashlib.sha256(secret.encode("utf-8")).digest()
    signature = snapshot_signature(hmac_key, timestamp, nonce, raw)
    request = urllib.request.Request(
        url,
        data=raw,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
            "X-Controlador-Timestamp": timestamp,
            "X-Controlador-Nonce": nonce,
            "X-Controlador-Signature": signature,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(4096)
            try:
                decoded = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                decoded = {"response": "non_json"}
            return response.status, decoded if isinstance(decoded, dict) else {"response": "unexpected"}
    except urllib.error.HTTPError as exc:
        # Do not print response bodies: they are not needed for safe diagnostics.
        return exc.code, {"accepted": False, "reason": "server_rejected_snapshot"}
    except urllib.error.URLError as exc:
        raise ConnectionError("Não foi possível alcançar o servidor HTTPS configurado.") from exc


def main() -> int:
    parser = argparse.ArgumentParser(description="Envia uma cotação MT5 IC Markets DEMO em modo somente leitura.")
    parser.add_argument("--terminal-path", default=None, help="Caminho opcional do terminal64.exe")
    parser.add_argument("--symbol", default="EURUSD")
    args = parser.parse_args()

    secret = os.environ.get("CONTROLADOR_MT5_BRIDGE_SECRET", "")
    endpoint = os.environ.get("CONTROLADOR_MT5_SNAPSHOT_URL", "")
    if not secret or not endpoint:
        print(json.dumps({
            "sent": False,
            "reason": "Configure CONTROLADOR_MT5_BRIDGE_SECRET e CONTROLADOR_MT5_SNAPSHOT_URL no Windows.",
            "execution": "DISABLED",
        }, ensure_ascii=False))
        return 2

    try:
        snapshot = ICMarketsMT5ReadOnlyProbe(
            config=ICMarketsReadOnlyConfig(
                expected_server="ICMarketsSC-Demo",
                symbol=args.symbol,
                terminal_path=args.terminal_path,
            )
        ).read_snapshot()
        payload = {
            "provider": "mt5",
            "brokerServer": snapshot.broker_server,
            "connected": snapshot.connected,
            "demo": snapshot.demo,
            "symbol": snapshot.symbol,
            "bid": snapshot.bid,
            "ask": snapshot.ask,
            "quoteTimeUtc": snapshot.quote_time_utc.isoformat(),
        }
        status, result = _post_snapshot(endpoint, secret, payload)
    except (MT5ReadOnlyError, ValueError, ConnectionError) as exc:
        print(json.dumps({"sent": False, "reason": str(exc), "execution": "DISABLED"}, ensure_ascii=False))
        return 1
    except Exception:
        print(json.dumps({"sent": False, "reason": "Falha inesperada; detalhes omitidos por segurança.", "execution": "DISABLED"}, ensure_ascii=False))
        return 1

    accepted = status == 202 and result.get("received") is True
    print(json.dumps({
        "sent": accepted,
        "http_status": status,
        "server_confirmed": accepted,
        "execution": "DISABLED",
    }, ensure_ascii=False))
    return 0 if accepted else 1


if __name__ == "__main__":
    raise SystemExit(main())
