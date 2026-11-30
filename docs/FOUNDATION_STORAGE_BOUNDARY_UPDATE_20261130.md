# Foundation storage boundary update — 30 Nov 2026

This is a continuation of the shared-storage inventory. The following two SQLite repositories now have opt-in PostgreSQL adapters and runtime injection points:

- **Tenant market snapshots**: migration v10, tenant/subject-scoped primary key, SHA-256 payload verification, duplicate identity check and database-enforced append-only trigger.
- **Tenant operation-learning journal**: migration v11, per-tenant/subject advisory transaction lock, monotonic sequence, unique cycle/note identity, previous-hash chain and database-enforced append-only trigger. Unverified post-demo records remain investigation-only and never become training evidence.

These adapters do not activate PostgreSQL automatically and do not supply readiness evidence. SQLite remains the default until the actual provider is configured and independently validated.

The strategy trial/robustness ledger remains a separate SQLite boundary even though it shares the same physical SQLite file. Foundation status must report it independently; the snapshot adapter must not hide it.

The remaining local and external-service blockers are listed in the main storage inventory and remain open: fiscal repositories, assistant conversations, generic notification outbox, strategy trial/robustness ledger, news/calendar evidence, forecast audit, security audit, OIDC runtime identity, KMS/object-store backup and restore drills, and a real push delivery sink.
