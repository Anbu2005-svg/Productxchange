"""Share logout state across workers and restrict direct Data API access."""
from alembic import op
import sqlalchemy as sa

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

# App clients use FastAPI. Its database role owns the tables, as in 0004.
# Supabase Auth and Storage manage their own schemas and policies.
APP_TABLES = (
    "users", "products", "transactions", "offers", "conversations", "messages",
    "reviews", "reports", "blocks", "notifications", "push_subscriptions",
    "saved_products", "saved_searches", "muted_notifications", "revoked_sessions",
)


def upgrade():
    op.create_table(
        "revoked_sessions",
        sa.Column("jti", sa.String(64), primary_key=True),
        sa.Column("expires_at", sa.BigInteger, nullable=False),
    )
    op.create_index("ix_revoked_sessions_expires_at", "revoked_sessions", ["expires_at"])

    if op.get_context().dialect.name == "postgresql":
        for table in APP_TABLES:
            op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
        # Older Supabase projects may have default grants or existing policies.
        # Local Postgres installations generally have neither Supabase role.
        tables = ", ".join(f'"{name}"' for name in APP_TABLES)
        op.execute(f"REVOKE ALL ON TABLE {tables} FROM PUBLIC")
        for role in ("anon", "authenticated"):
            op.execute(f"""
                DO $migration$
                BEGIN
                    IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN
                        REVOKE ALL ON TABLE {tables} FROM {role};
                    END IF;
                END
                $migration$;
            """)


def downgrade():
    # Do not undo pre-existing RLS or restore unknown historical client grants.
    op.drop_table("revoked_sessions")
