import io
import json
import re
import unittest
from unittest.mock import patch

from app import application


class WebInterfaceSmokeTests(unittest.TestCase):
    def request(self, path, method="GET", payload=None):
        body = b""
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = dict(headers)

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "CONTENT_TYPE": "application/json" if payload is not None else "",
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_HOST": "localhost",
            "wsgi.input": io.BytesIO(body),
        }
        with patch.dict("os.environ", {"CONTROLADOR_LOCAL_MUTATIONS_ALLOWED": "true"}, clear=False):
            response = b"".join(application(environ, start_response))
        return captured["status"], captured["headers"], response

    def test_dashboard_styles_and_scripts_use_strict_request_nonces(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, "200 OK")
        html = body.decode("utf-8")
        match = re.search(r'<script nonce="([^"]+)"', html)
        self.assertIsNotNone(match)
        nonce = match.group(1)
        self.assertIn(f'<style nonce="{nonce}">', html)
        policy = headers["Content-Security-Policy"]
        self.assertIn(f"script-src 'self' 'nonce-{nonce}'", policy)
        self.assertIn(f"style-src 'self' 'nonce-{nonce}'", policy)
        self.assertNotIn("unsafe-inline", policy)

    def test_dashboard_serves_html(self):
        status, headers, body = self.request("/")
        self.assertEqual(status, "200 OK")
        self.assertIn("text/html", headers.get("Content-Type", ""))
        html = body.decode("utf-8")
        for marker in (
            "Controlador Trading",
            "watermark-mark",
            "<span>CONTROLADOR<br>TRADING</span>",
            'id="painel"',
            'id="analise"',
            'id="laboratorio"',
            'id="memoria"',
            'id="risco"',
            'id="conexoes"',
            "/api/runtime/analysis",
            "/api/replay",
        ):
            self.assertIn(marker, html)

    def test_status_is_demo_safe(self):
        status, _, body = self.request("/api/status")
        self.assertEqual(status, "200 OK")
        data = json.loads(body)
        self.assertEqual(data["mode"], "SIMULACAO")
        self.assertFalse(data["execution_allowed"])
        self.assertEqual(data["mt5_demo"], "NOT_CONNECTED")
        self.assertEqual(data["real"], "DESABILITADO")

    def test_analyze_endpoint_returns_decision(self):
        status, _, body = self.request(
            "/api/analyze",
            method="POST",
            payload={
                "score": 85,
                "symbol": "EURUSD",
                "timeframe": "5m",
                "confirmed": True,
                "filters_ok": True,
            },
        )
        self.assertEqual(status, "200 OK")
        data = json.loads(body)
        self.assertIn(data["signal"], {"COMPRA", "VENDA", "AGUARDAR"})
        self.assertEqual(data["symbol"], "EURUSD")
        self.assertEqual(data["timeframe"], "5m")


if __name__ == "__main__":
    unittest.main()
