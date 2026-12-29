"""Harden RLS/default privileges, enforce case-insensitive email uniqueness, and add UPI/handshake security columns."""
from alembic import op
import sqlalchemy as sa

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade():
    dialect = op.get_context().dialect.name

    if dialect == "postgresql":
        op.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS upi_id VARCHAR(120)")
        op.execute("ALTER TABLE transactions ADD COLUMN IF NOT EXISTS handshake_nonce VARCHAR(64)")
        op.execute(
            "ALTER TABLE transactions ADD COLUMN IF NOT EXISTS handshake_failed_attempts INTEGER NOT NULL DEFAULT 0"
        )
    else:
        bind = op.get_bind()
        inspector = sa.inspect(bind)
        user_cols = {c["name"] for c in inspector.get_columns("users")}
        if "upi_id" not in user_cols:
            op.add_column("users", sa.Column("upi_id", sa.String(120), nullable=True))
        tx_cols = {c["name"] for c in inspector.get_columns("transactions")}
        if "handshake_nonce" not in tx_cols:
            op.add_column("transactions", sa.Column("handshake_nonce", sa.String(64), nullable=True))
        if "handshake_failed_attempts" not in tx_cols:
            op.add_column(
                "transactions",
                sa.Column("handshake_failed_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
            )

    op.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_users_email_lower ON users (LOWER(email))")

    if dialect == "postgresql":
        # Lock down alembic_version, public sequences, and future default privileges against PostgREST Data API exposure.
        op.execute("""
            DO $migration$
            DECLARE
                role_name text;
            BEGIN
                IF to_regclass('public.alembic_version') IS NOT NULL THEN
                    ALTER TABLE public.alembic_version ENABLE ROW LEVEL SECURITY;
                    REVOKE ALL ON TABLE public.alembic_version FROM PUBLIC;
                END IF;

                REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC;
                ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC;
                ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM PUBLIC;
                ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM PUBLIC;

                FOREACH role_name IN ARRAY ARRAY['anon', 'authenticated'] LOOP
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = role_name) THEN
                        IF to_regclass('public.alembic_version') IS NOT NULL THEN
                            EXECUTE format('REVOKE ALL ON TABLE public.alembic_version FROM %I', role_name);
                        END IF;
                        EXECUTE format('REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM %I', role_name);
                        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM %I', role_name);
                        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON SEQUENCES FROM %I', role_name);
                        EXECUTE format('ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON FUNCTIONS FROM %I', role_name);
                    END IF;
                END LOOP;
            END
            $migration$;
        """)


def downgrade():
    op.execute("DROP INDEX IF EXISTS uq_users_email_lower")
    op.drop_column("transactions", "handshake_failed_attempts")
    op.drop_column("transactions", "handshake_nonce")
    op.drop_column("users", "upi_id")
