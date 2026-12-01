from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from security.oidc_wsgi import OIDCIdentityMiddleware


class _FakeJWKClient:
    def __init__(self, key):
        self.key = key

    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key=self.key)


class _FakeMembership:
    def __init__(self, active=True):
        self.active = active
        self.calls = []

    def is_active(self, **kwargs):
        self.calls.append(kwargs)
        return self.active

    def roles_for(self, **kwargs):
        if not self.active:
            raise PermissionError("inactive membership")
        return ("member",)


class OIDCIdentityMiddlewareTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public_key = cls.private_key.public_key()

    def _middleware(self, app=None, membership_active=True):
        self.membership = _FakeMembership(membership_active)
        return OIDCIdentityMiddleware(
            app or (lambda environ, start_response: [b"ok"]),
            issuer="https://issuer.example",
            audience="controlador-api",
            jwks_url="https://issuer.example/.well-known/jwks.json",
            jwks_client=_FakeJWKClient(self.public_key),
            membership_resolver=self.membership,
        )

    def _token(self, **overrides):
        now = datetime.now(timezone.utc)
        claims = {
            "iss": "https://issuer.example",
            "aud": "controlador-api",
            "sub": "subject-verified",
            "tenant_id": "tenant-verified",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=5)).timestamp()),
        }
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": "test-key"})

    def test_valid_signed_token_injects_verified_tenant_and_subject(self):
        seen = {}

        def app(environ, start_response):
            seen.update({
                "subject": environ.get("REMOTE_USER"),
                "tenant": environ.get("controlador.tenant_id"),
                "verified": environ.get("controlador.identity_verified"),
                "roles": environ.get("controlador.roles"),
            })
            start_response("200 OK", [])
            return [b"ok"]

        middleware = self._middleware(app)
        responses = []
        environ = {
            "REQUEST_METHOD": "GET",
            "HTTP_AUTHORIZATION": "Bearer " + self._token(),
            "HTTP_X_TENANT_ID": "attacker-tenant",
            "HTTP_X_USER_ID": "attacker-subject",
        }
        body = b"".join(middleware(environ, lambda status, headers: responses.append((status, headers))))
        self.assertEqual(body, b"ok")
        self.assertEqual(responses[0][0], "200 OK")
        self.assertEqual(seen, {
            "subject": "subject-verified",
            "tenant": "tenant-verified",
            "verified": True,
            "roles": ("member",),
        })

    def test_wrong_issuer_audience_expiry_and_missing_tenant_are_rejected(self):
        invalid = (
            self._token(iss="https://attacker.example"),
            self._token(aud="different-api"),
            self._token(exp=int((datetime.now(timezone.utc) - timedelta(minutes=2)).timestamp())),
            self._token(tenant_id=None),
        )
        for token in invalid:
            with self.subTest(token=token[:12]):
                called = []
                middleware = self._middleware(
                    lambda environ, start_response: called.append(True) or [b"should-not-run"]
                )
                responses = []
                body = b"".join(middleware(
                    {"REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": "Bearer " + token},
                    lambda status, headers: responses.append((status, headers)),
                ))
                import json
                self.assertEqual(json.loads(body), {
                    "error": "OIDC access token inválido ou ausente",
                    "execution_authorized": False,
                })
                self.assertEqual(responses[0][0], "401 Unauthorized")
                self.assertEqual(called, [])

    def test_valid_jwt_without_active_provisioned_membership_is_rejected(self):
        called = []
        middleware = self._middleware(
            lambda environ, start_response: called.append(True) or [b"should-not-run"],
            membership_active=False,
        )
        responses = []
        body = b"".join(middleware(
            {"REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": "Bearer " + self._token()},
            lambda status, headers: responses.append((status, headers)),
        ))
        self.assertEqual(responses[0][0], "401 Unauthorized")
        self.assertEqual(called, [])
        self.assertEqual(self.membership.calls[0], {
            "issuer": "https://issuer.example",
            "tenant_id": "tenant-verified",
            "subject_id": "subject-verified",
        })

    def test_unsigned_or_missing_bearer_is_rejected(self):
        middleware = self._middleware()
        for authorization in ("", "Basic abc", "Bearer "):
            responses = []
            body = b"".join(middleware(
                {"REQUEST_METHOD": "GET", "HTTP_AUTHORIZATION": authorization},
                lambda status, headers: responses.append(status),
            ))
            self.assertEqual(responses, ["401 Unauthorized"])
            import json
            self.assertEqual(json.loads(body)["execution_authorized"], False)

    def test_preflight_does_not_require_user_token(self):
        called = []
        middleware = self._middleware(
            lambda environ, start_response: called.append(environ["REQUEST_METHOD"]) or [b"preflight"]
        )
        body = b"".join(middleware(
            {"REQUEST_METHOD": "OPTIONS"},
            lambda status, headers: None,
        ))
        self.assertEqual(body, b"preflight")
        self.assertEqual(called, ["OPTIONS"])


if __name__ == "__main__":
    unittest.main()
