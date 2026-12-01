from __future__ import annotations

from security.postgres_schema_migrations import PostgresMigration


def tenant_assistant_migrations() -> tuple[PostgresMigration, ...]:
    """Add explicit tenant/subject ownership without guessing legacy owners."""
    return (
        PostgresMigration(
            version=20,
            name="assistant_conversation_tenant_subject_ownership",
            statements=(
                "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS tenant_id TEXT",
                "ALTER TABLE controlador_assistant_conversations ADD COLUMN IF NOT EXISTS subject_id TEXT",
                "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS tenant_id TEXT",
                "ALTER TABLE controlador_assistant_messages ADD COLUMN IF NOT EXISTS subject_id TEXT",
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_controlador_assistant_conversations_owner_scope
                ON controlador_assistant_conversations (tenant_id, subject_id, id)
                """,
                """
                DO $assistant$
                BEGIN
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname='controlador_assistant_conversations_owner_required'
                          AND conrelid='controlador_assistant_conversations'::regclass
                    ) THEN
                        ALTER TABLE controlador_assistant_conversations
                        ADD CONSTRAINT controlador_assistant_conversations_owner_required
                        CHECK (tenant_id IS NOT NULL AND subject_id IS NOT NULL) NOT VALID;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname='controlador_assistant_messages_owner_required'
                          AND conrelid='controlador_assistant_messages'::regclass
                    ) THEN
                        ALTER TABLE controlador_assistant_messages
                        ADD CONSTRAINT controlador_assistant_messages_owner_required
                        CHECK (tenant_id IS NOT NULL AND subject_id IS NOT NULL) NOT VALID;
                    END IF;
                    IF NOT EXISTS (
                        SELECT 1 FROM pg_constraint
                        WHERE conname='controlador_assistant_messages_owner_conversation_fk'
                          AND conrelid='controlador_assistant_messages'::regclass
                    ) THEN
                        ALTER TABLE controlador_assistant_messages
                        ADD CONSTRAINT controlador_assistant_messages_owner_conversation_fk
                        FOREIGN KEY (tenant_id, subject_id, conversation_id)
                        REFERENCES controlador_assistant_conversations (tenant_id, subject_id, id)
                        ON DELETE CASCADE;
                    END IF;
                END
                $assistant$
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_controlador_assistant_messages_owner_conversation
                ON controlador_assistant_messages (tenant_id, subject_id, conversation_id, id DESC)
                """,
            ),
        ),
    )
