"""Add PostgreSQL pg_trgm GIN indexes for leading-wildcard ILIKE searches."""
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

# Use normal CREATE INDEX IF NOT EXISTS rather than CONCURRENTLY because Alembic
# executes migrations inside a transaction block and these tables are currently small.
TRGM_INDEXES = (
    ("ix_products_title_trgm", "products", "title"),
    ("ix_products_description_trgm", "products", "description"),
    ("ix_products_condition_trgm", "products", "condition"),
    ("ix_users_college_trgm", "users", "college"),
)


def upgrade():
    if op.get_context().dialect.name == "postgresql":
        # Install pg_trgm into `extensions` when present (Supabase avoids extension_in_public);
        # otherwise use the default schema on plain PostgreSQL/CI. Resolve the installed schema
        # dynamically so both layouts reference the right gin_trgm_ops operator class.
        create_statements = "\n".join(
            f"""                EXECUTE format(
                    'CREATE INDEX IF NOT EXISTS %I ON %I USING gin (%I %I.gin_trgm_ops)',
                    '{index_name}', '{table_name}', '{column_name}', trgm_schema
                );"""
            for index_name, table_name, column_name in TRGM_INDEXES
        )
        op.execute(f"""
            DO $migration$
            DECLARE
                trgm_schema text;
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'extensions') THEN
                    CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA extensions;
                ELSE
                    CREATE EXTENSION IF NOT EXISTS pg_trgm;
                END IF;

                SELECT n.nspname
                INTO trgm_schema
                FROM pg_extension e
                JOIN pg_namespace n ON n.oid = e.extnamespace
                WHERE e.extname = 'pg_trgm';

                IF trgm_schema IS NULL THEN
                    RAISE EXCEPTION 'pg_trgm extension could not be resolved after CREATE EXTENSION';
                END IF;

{create_statements}
            END
            $migration$;
        """)


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        # Do not drop pg_trgm because other database objects or queries may depend on it.
        for index_name, _, _ in reversed(TRGM_INDEXES):
            op.execute(f'DROP INDEX IF EXISTS "{index_name}"')
