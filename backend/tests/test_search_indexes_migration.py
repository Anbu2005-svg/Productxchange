"""Static and fake-dialect verification for migration 0006 (pg_trgm GIN indexes)."""
import ast
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

VERSIONS_DIR = Path(__file__).resolve().parents[1] / "alembic" / "versions"
MIGRATION_PATH = VERSIONS_DIR / "0006_pg_trgm_search_indexes.py"
EXPECTED_INDEXES = (
    ("ix_products_title_trgm", "products", "title"),
    ("ix_products_description_trgm", "products", "description"),
    ("ix_products_condition_trgm", "products", "condition"),
    ("ix_users_college_trgm", "users", "college"),
)


def _load_migration(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeOp:
    def __init__(self, dialect_name: str):
        self._dialect_name = dialect_name
        self.executed: list[str] = []

    def get_context(self):
        return SimpleNamespace(dialect=SimpleNamespace(name=self._dialect_name))

    def execute(self, statement: str):
        self.executed.append(str(statement))


def _function_has_postgres_guard(func_node: ast.FunctionDef) -> bool:
    expected_source = "op.get_context().dialect.name == 'postgresql'"
    return any(
        isinstance(node, ast.If) and ast.unparse(node.test) == expected_source
        for node in func_node.body
    )


def test_migration_ast_and_revision_chain():
    source = MIGRATION_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(MIGRATION_PATH))

    functions = {
        node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)
    }
    assert {"upgrade", "downgrade"} <= set(functions)
    assert _function_has_postgres_guard(functions["upgrade"])
    assert _function_has_postgres_guard(functions["downgrade"])

    mod_0006 = _load_migration(MIGRATION_PATH)
    mod_0005 = _load_migration(VERSIONS_DIR / "0005_session_revocation_and_rls.py")
    assert mod_0006.revision == "0006"
    assert mod_0006.down_revision == "0005"
    assert mod_0006.down_revision == mod_0005.revision
    assert mod_0006.TRGM_INDEXES == EXPECTED_INDEXES

    revisions: dict[str, str | None] = {}
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        mod = _load_migration(path)
        assert mod.revision not in revisions, f"Duplicate revision: {mod.revision}"
        revisions[mod.revision] = mod.down_revision

    referenced_parents = {parent for parent in revisions.values() if parent is not None}
    heads = set(revisions) - referenced_parents
    assert len(heads) == 1
    assert "0006" in revisions and "0008" in heads


@pytest.mark.parametrize("dialect_name", ["sqlite", "mysql"])
def test_non_postgresql_dialects_are_noop(dialect_name: str, monkeypatch):
    mod = _load_migration(MIGRATION_PATH)
    fake_op = _FakeOp(dialect_name)
    monkeypatch.setattr(mod, "op", fake_op)

    mod.upgrade()
    mod.downgrade()

    assert fake_op.executed == []


def test_upgrade_postgresql_sql_installs_pg_trgm_and_creates_all_gin_indexes(monkeypatch):
    mod = _load_migration(MIGRATION_PATH)
    fake_op = _FakeOp("postgresql")
    monkeypatch.setattr(mod, "op", fake_op)

    mod.upgrade()

    assert len(fake_op.executed) == 1
    sql = fake_op.executed[0]
    normalized = " ".join(sql.split())

    assert "DO $migration$" in normalized
    assert "$migration$;" in normalized
    assert "IF EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'extensions') THEN" in normalized
    assert "CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA extensions;" in normalized
    assert "ELSE CREATE EXTENSION IF NOT EXISTS pg_trgm;" in normalized
    assert "FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace WHERE e.extname = 'pg_trgm'" in normalized
    assert "INTO trgm_schema" in normalized
    assert "IF trgm_schema IS NULL THEN" in normalized
    assert "RAISE EXCEPTION" in normalized

    assert "CONCURRENTLY" not in normalized.upper()
    assert "public.gin_trgm_ops" not in normalized
    assert "extensions.gin_trgm_ops" not in normalized
    assert "CREATE INDEX IF NOT EXISTS %I ON %I USING gin (%I %I.gin_trgm_ops)" in normalized

    for index_name, table_name, column_name in EXPECTED_INDEXES:
        assert f"'{index_name}', '{table_name}', '{column_name}', trgm_schema" in normalized


def test_downgrade_drops_four_indexes_and_preserves_pg_trgm(monkeypatch):
    mod = _load_migration(MIGRATION_PATH)
    fake_op = _FakeOp("postgresql")
    monkeypatch.setattr(mod, "op", fake_op)

    mod.downgrade()

    expected_drops = [
        f'DROP INDEX IF EXISTS "{index_name}"'
        for index_name, _, _ in reversed(EXPECTED_INDEXES)
    ]
    assert fake_op.executed == expected_drops
    assert all("DROP EXTENSION" not in stmt.upper() for stmt in fake_op.executed)


def test_indexes_cover_products_router_ilike_columns():
    backend_app = Path(__file__).resolve().parents[1] / "app"
    target_files = (
        backend_app / "routers" / "products.py",
        backend_app / "ai" / "search.py",
    )
    model_to_table = {"Product": "products", "product_model": "products", "User": "users"}

    ilike_targets: set[tuple[str, str]] = set()
    for file_path in target_files:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "ilike"
                and isinstance(node.func.value, ast.Attribute)
                and isinstance(node.func.value.value, ast.Name)
            ):
                model = node.func.value.value.id
                column = node.func.value.attr
                assert model in model_to_table, f"Unmapped ILIKE model: {model}.{column}"
                ilike_targets.add((model_to_table[model], column))

    indexed_targets = {(table, column) for _, table, column in EXPECTED_INDEXES}
    assert ilike_targets == indexed_targets
