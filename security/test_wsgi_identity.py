from __future__ import annotations

import unittest

from security.wsgi_identity import (
    trusted_identity_issuer_from_wsgi,
    trusted_tenant_context_from_wsgi,
)


class TrustedWSGIIdentityTests(unittest.TestCase):
    def test_requires_explicit_middleware_enablement(self):
        environ = {
            "controlador.identity_verified": True,
            "controlador.tenant_id": "tenant-a",
            "REMOTE_USER": "user-a",
        }
        self.assertIsNone(
            trusted_tenant_context_from_wsgi(environ, middleware_enabled=False)
        )

    def test_uses_same_server_injected_subject_as_api_authorization(self):
        environ = {
            "controlador.identity_verified": True,
            "controlador.tenant_id": "tenant-a",
            "REMOTE_USER": "user-a",
            "HTTP_X_TENANT_ID": "attacker-tenant",
            "HTTP_X_USER_ID": "attacker-user",
        }
        context = trusted_tenant_context_from_wsgi(environ, middleware_enabled=True)
        self.assertIsNotNone(context)
        self.assertEqual(context.tenant_id, "tenant-a")
        self.assertEqual(context.subject_id, "user-a")

    def test_rejects_unverified_or_incomplete_identity(self):
        base = {
            "controlador.tenant_id": "tenant-a",
            "REMOTE_USER": "user-a",
        }
        self.assertIsNone(trusted_tenant_context_from_wsgi(
            {**base, "controlador.identity_verified": False}, middleware_enabled=True
        ))
        self.assertIsNone(trusted_tenant_context_from_wsgi(
            {"controlador.identity_verified": True, "REMOTE_USER": "user-a"},
            middleware_enabled=True,
        ))
        self.assertIsNone(trusted_tenant_context_from_wsgi(
            {"controlador.identity_verified": True, "controlador.tenant_id": "tenant-a"},
            middleware_enabled=True,
        ))

    def test_rejects_blank_claims(self):
        self.assertIsNone(trusted_tenant_context_from_wsgi(
            {
                "controlador.identity_verified": True,
                "controlador.tenant_id": " ",
                "REMOTE_USER": "user-a",
            }, middleware_enabled=True
        ))
        self.assertIsNone(trusted_tenant_context_from_wsgi(
            {
                "controlador.identity_verified": True,
                "controlador.tenant_id": "tenant-a",
                "REMOTE_USER": " ",
            }, middleware_enabled=True
        ))


    def test_oidc_issuer_must_be_injected_by_trusted_middleware(self):
        self.assertEqual(
            trusted_identity_issuer_from_wsgi({
                "controlador.identity_issuer": "https://login.example/tenant/v2.0",
                "HTTP_X_OIDC_ISSUER": "https://attacker.example",
            }),
            "https://login.example/tenant/v2.0",
        )
        self.assertIsNone(trusted_identity_issuer_from_wsgi({
            "HTTP_X_OIDC_ISSUER": "https://login.example/tenant/v2.0",
        }))

    def test_oidc_issuer_rejects_http_credentials_query_and_fragment(self):
        for issuer in (
            "http://login.example",
            "https://user:password@login.example",
            "https://login.example?tenant=attacker",
            "https://login.example#fragment",
            "https://login.example:invalid",
            "https://login.example:0",
            " https://login.example",
        ):
            self.assertIsNone(trusted_identity_issuer_from_wsgi({
                "controlador.identity_issuer": issuer,
            }))



if __name__ == "__main__":
    unittest.main()
