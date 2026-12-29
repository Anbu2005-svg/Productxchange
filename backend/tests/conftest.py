import os
import math
import warnings
import pytest

# Suppress legacy third-party library deprecation warnings on Python 3.12 (jose / starlette testclient)
warnings.filterwarnings("ignore", category=DeprecationWarning, message=".*datetime.datetime.utcnow().*")
warnings.filterwarnings("ignore", category=DeprecationWarning, module="jose.*")
warnings.filterwarnings("ignore", message=".*Using `httpx` with `starlette.testclient` is deprecated.*")

from fastapi.testclient import TestClient
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker, declarative_base
from sqlalchemy.ext.compiler import compiles
from geoalchemy2 import Geography
from sqlalchemy.types import ARRAY, Text

# Set test environment (keep AI & storage tests offline even when backend/.env has live keys)
os.environ["ENV"] = "development"
os.environ["JWT_SECRET"] = "test-secret-key-productxchange-32bytes-min"
os.environ["STORAGE_BACKEND"] = "local"
for _ext_key in (
    "SUPABASE_URL",
    "SUPABASE_KEY",
    "SUPABASE_ANON_KEY",
    "SUPABASE_SERVICE_ROLE_KEY",
    "GEMINI_API_KEY",
    "OPENROUTER_API_KEY",
    "OPENROUTER_MODEL",
    "GROQ_API_KEY",
    "GROQ_MODEL",
    "OPENAI_API_KEY",
    "VISION_API_URL",
    "VISION_API_KEY",
    "VISION_MODEL",
    "LLM_API_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
):
    os.environ[_ext_key] = ""

from app.main import app
from app.core.database import get_db, Base
from app.core.security import hash_password, create_access_token
from app.models.user import User
from app.models.product import Product, ProductStatus, TransactionType
from app.models.transaction import Transaction, TransactionState, Offer
from app.models.report import Block


# Enable SQLite support for Geography and ARRAY types
@compiles(Geography, "sqlite")
def compile_geography(element, compiler, **kw):
    return "TEXT"


@compiles(ARRAY, "sqlite")
def compile_array(element, compiler, **kw):
    return "TEXT"


def haversine(lon1, lat1, lon2, lat2):
    try:
        lon1, lat1, lon2, lat2 = float(lon1), float(lat1), float(lon2), float(lat2)
    except (ValueError, TypeError):
        return 0.0
    R = 6371000  # meters
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def parse_pt(pt_str):
    if not pt_str or not isinstance(pt_str, str):
        return 0.0, 0.0
    if ":" in pt_str:
        parts = pt_str.split(":")
        return float(parts[0]), float(parts[1])
    return 0.0, 0.0


import sqlite3
import json

sqlite3.register_adapter(list, lambda items: json.dumps(items))

# In-memory test engine with StaticPool so all threads and requests share the same DB
from sqlalchemy.pool import StaticPool
engine = sa.create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)


@sa.event.listens_for(engine, "connect")
def register_sqlite_functions(dbapi_connection, connection_record):
    dbapi_connection.create_function("CreateSpatialIndex", 2, lambda a, b: 1)
    dbapi_connection.create_function("InitSpatialMetaData", 0, lambda: 1)
    dbapi_connection.create_function("AsBinary", 1, lambda a: None if a is None else (a.encode("utf-8") if isinstance(a, str) else a))
    dbapi_connection.create_function("GeomFromWKB", 1, lambda a: None if a is None else (a.decode("utf-8") if isinstance(a, bytes) else a))
    dbapi_connection.create_function("GeomFromText", 1, lambda a: a)
    dbapi_connection.create_function("ST_GeogFromText", 1, lambda a: a)
    dbapi_connection.create_function("ST_GeomFromText", 1, lambda a: a)
    dbapi_connection.create_function("ST_GeogFromWKB", 1, lambda a: a)
    dbapi_connection.create_function("ST_AsBinary", 1, lambda a: None if a is None else (a.encode("utf-8") if isinstance(a, str) else a))
    dbapi_connection.create_function("ST_AsText", 1, lambda a: None if a is None else (a if isinstance(a, str) else (a.decode("utf-8", "ignore") if isinstance(a, bytes) else str(a))))
    dbapi_connection.create_function("ST_SetSRID", 2, lambda a, b: a)
    dbapi_connection.create_function("ST_MakePoint", 2, lambda lng, lat: f"{lng}:{lat}")
    dbapi_connection.create_function(
        "ST_Distance", 2,
        lambda a, b: haversine(*parse_pt(a), *parse_pt(b))
    )
    dbapi_connection.create_function(
        "ST_DWithin", 3,
        lambda a, b, dist: 1 if haversine(*parse_pt(a), *parse_pt(b)) <= float(dist) else 0
    )


TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture(scope="session", autouse=True)
def setup_test_db():
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(sa.text("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                endpoint TEXT NOT NULL UNIQUE,
                p256dh TEXT,
                auth TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """))
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture
def db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def clean_tables(db):
    from app.core.public_cache import invalidate_public_catalog_cache
    from app.core.rate_limit import _local_rate_store
    from app.routers.auth import _local_login_attempts, _local_otp_store, _local_otp_failures, _local_otp_cooldowns
    invalidate_public_catalog_cache()
    _local_rate_store.clear()
    _local_login_attempts.clear()
    _local_otp_store.clear()
    _local_otp_failures.clear()
    _local_otp_cooldowns.clear()
    yield
    try:
        db.rollback()
    except Exception:
        pass
    try:
        db.execute(sa.text("PRAGMA foreign_keys=OFF;"))
    except Exception:
        pass
    for table in reversed(Base.metadata.sorted_tables):
        try:
            db.execute(table.delete())
        except Exception:
            pass
    try:
        db.execute(sa.text("DELETE FROM push_subscriptions"))
    except Exception:
        pass
    db.commit()
    try:
        db.execute(sa.text("PRAGMA foreign_keys=ON;"))
    except Exception:
        pass
    invalidate_public_catalog_cache()
    _local_rate_store.clear()
    _local_login_attempts.clear()
    _local_otp_store.clear()
    _local_otp_failures.clear()
    _local_otp_cooldowns.clear()


@pytest.fixture
def client(db):
    def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture
def user_a(db):
    user = User(
        email="user_a@college.edu",
        password_hash=hash_password("password123"),
        full_name="User A",
        phone="9876543210",
        college="Engineering College",
        latitude=12.9716,
        longitude=77.5946,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture
def user_b(db):
    user = User(
        email="user_b@college.edu",
        password_hash=hash_password("password123"),
        full_name="User B",
        phone="9876543211",
        college="Science College",
        latitude=12.9720,
        longitude=77.5950,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture
def admin_user(db):
    user = User(
        email="admin@college.edu",
        password_hash=hash_password("adminpass"),
        full_name="Admin",
        is_admin=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@pytest.fixture
def auth_headers_a(user_a):
    token = create_access_token(subject=str(user_a.id))
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def auth_headers_b(user_b):
    token = create_access_token(subject=str(user_b.id))
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def auth_headers_admin(admin_user):
    token = create_access_token(subject=str(admin_user.id))
    return {"Authorization": f"Bearer {token}"}
