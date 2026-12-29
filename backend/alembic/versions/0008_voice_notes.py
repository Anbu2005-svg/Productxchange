"""Add private voice_notes table with strict RLS and revoked Data API privileges."""
from alembic import op
import sqlalchemy as sa

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade():
    dialect = op.get_context().dialect.name
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    if "voice_notes" not in inspector.get_table_names():
        op.create_table(
            "voice_notes",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("conversation_id", sa.Integer(), sa.ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False),
            sa.Column("sender_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("message_id", sa.Integer(), sa.ForeignKey("messages.id", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("content_type", sa.String(32), nullable=False),
            sa.Column("duration_seconds", sa.Integer(), nullable=True),
            sa.Column("size_bytes", sa.Integer(), nullable=False),
            sa.Column("audio_bytes", sa.LargeBinary(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=True),
            sa.CheckConstraint("size_bytes > 0 AND size_bytes <= 2097152", name="ck_voice_notes_size_bounds"),
            sa.CheckConstraint(
                "duration_seconds IS NULL OR (duration_seconds >= 0 AND duration_seconds <= 120)",
                name="ck_voice_notes_duration_bounds",
            ),
            sa.CheckConstraint(
                "content_type IN ('audio/webm', 'audio/ogg', 'audio/mp4', 'audio/mpeg')",
                name="ck_voice_notes_content_type",
            ),
        )
        op.create_index("ix_voice_notes_id", "voice_notes", ["id"])
        op.create_index("ix_voice_notes_convo", "voice_notes", ["conversation_id"])
        op.create_index("ix_voice_notes_sender_created", "voice_notes", ["sender_id", "created_at"])

    if dialect == "postgresql":
        op.execute("""
            DO $migration$
            DECLARE
                role_name text;
            BEGIN
                IF to_regclass('public.voice_notes') IS NOT NULL THEN
                    ALTER TABLE public.voice_notes ENABLE ROW LEVEL SECURITY;
                    REVOKE ALL ON TABLE public.voice_notes FROM PUBLIC;
                    IF to_regclass('public.voice_notes_id_seq') IS NOT NULL THEN
                        REVOKE ALL ON SEQUENCE public.voice_notes_id_seq FROM PUBLIC;
                    END IF;
                    FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
                        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                            EXECUTE format('REVOKE ALL ON TABLE public.voice_notes FROM %I', role_name);
                            IF to_regclass('public.voice_notes_id_seq') IS NOT NULL THEN
                                EXECUTE format('REVOKE ALL ON SEQUENCE public.voice_notes_id_seq FROM %I', role_name);
                            END IF;
                        END IF;
                    END LOOP;
                END IF;
            END
            $migration$;
        """)


def downgrade():
    op.drop_index("ix_voice_notes_sender_created", table_name="voice_notes")
    op.drop_index("ix_voice_notes_convo", table_name="voice_notes")
    op.drop_index("ix_voice_notes_id", table_name="voice_notes")
    op.drop_table("voice_notes")
