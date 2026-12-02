# Shared public market-news evidence

This capability reuses the existing RSS provider, source-policy allowlist, polling worker, and `NewsEvidenceCorroborator`. It stores only public market-news evidence under a dedicated system identity so remote tenants can use the same public context without reading another user's private memory, conversations, or fiscal records.

## Required runtime configuration

Enable only after the PostgreSQL tenant schema has been migrated and the service identity has been provisioned by an authorized operator.

- `CONTROLADOR_NEWS_EVIDENCE_POSTGRES_ENABLED=1`
- `CONTROLADOR_NEWS_RLS_KEY_ID`: dedicated key identifier for the news worker
- `CONTROLADOR_NEWS_RLS_SECRET_HEX`: dedicated HMAC secret, supplied by the host secret manager; never commit it
- `CONTROLADOR_NEWS_RLS_ISSUER`: issuer registered for this key
- `CONTROLADOR_NEWS_SERVICE_TENANT_ID`: dedicated system tenant, not `local-single-user`
- `CONTROLADOR_NEWS_SERVICE_SUBJECT_ID`: dedicated worker subject, not the configured local user
- `CONTROLADOR_NEWS_SOURCE_POLICIES`: trusted source-policy JSON
- Existing RSS feed configuration and host allowlists must also be present for polling to start.

The news key ID and secret must be different from the OIDC request-signing key. The database must contain the matching active row in `security.rls_signing_keys`, provisioned through the controlled schema-owner process. The application does not create or rotate this key.

## Fail-closed behavior

- The worker signs only its configured service tenant/subject.
- Every new database connection checks that PostgreSQL returns the exact configured tenant and subject claims.
- The runtime login verifies the pre-migrated schema; it does not execute DDL.
- Missing key, invalid assertion, missing schema, or missing durability attestation prevents the shared store from starting.
- The worker never borrows a request user's identity.

## Evidence limitations

RSS headlines and feed summaries are evidence leads, not proof that the full article was reviewed or that a claim is confirmed. Single-source reports remain unverified until independent corroboration exists. Source, timestamp, asset relevance, and limitations must remain attached to each record.

This capability does not place orders, move money, enable REAL mode, provision cloud resources, or change the Lovable interface.
