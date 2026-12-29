"""Regression tests for browser sessions, verification and deployment defaults."""
import os
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
from sqlalchemy import text
from starlette.websockets import WebSocketDisconnect

from app.core import security
from app.core.config import settings
from app.core.database import Base, engine, is_sqlite
from app.models.user import RevokedSession


@pytest.mark.parametrize("name", ["PROD", " Staging ", "Production", "unrecognized"])
def test_verification_only_relaxed_in_explicit_dev_modes(client, monkeypatch, name, user_a, auth_headers_a, capsys):
    monkeypatch.setattr(settings, "ENV", name)
    email = "newuser@example.com"
    result = client.post("/auth/register/send-otp", json={"email": email})
    assert result.status_code == 503 and "dev_otp" not in result.json()
    result = client.post("/auth/register", json={"email": email, "password": "Example123"})
    assert result.status_code == 400
    result = client.post("/auth/forgot-password", json={"email": user_a.email})
    assert result.status_code == 200 and "dev_reset_token" not in result.json()
    result = client.post("/auth/otp/request?phone=9876543210", headers=auth_headers_a)
    assert result.status_code == 503 and "dev_otp" not in result.json()
    assert "Verification code for" not in capsys.readouterr().out


def test_bcrypt_boundary_is_in_bytes(client):
    password = "a1" + "\u00e9" * 35
    assert len(password.encode()) == 72
    hashed = security.hash_password(password)
    assert security.verify_password(password, hashed)
    assert not security.verify_password(password + "x", hashed)
    with pytest.raises(ValueError, match="72 UTF-8 bytes"):
        security.hash_password(password + "x")
    invalid = {"email": "example@example.com", "password": password + "x"}
    assert client.post("/auth/register", json=invalid).status_code == 422
    assert client.post("/auth/reset-password", json={
        "token": "unused", "new_password": invalid["password"],
    }).status_code == 422


@pytest.mark.parametrize("redis_available", [False, True])
def test_logout_survives_worker_change_and_redis_failure(
    client, db, user_a, auth_headers_a, monkeypatch, redis_available,
):
    redis = Mock()
    redis.setex.side_effect = redis.get.side_effect = ConnectionError()
    monkeypatch.setattr(security, "_get_redis_client", lambda: redis if redis_available else None)
    monkeypatch.setattr(security, "_local_revoked_tokens", {})
    monkeypatch.setattr(settings, "ENV", "production")
    db.add(RevokedSession(jti="expired", expires_at=int(time.time()) - 1))
    db.commit()
    other_token = security.create_access_token(str(user_a.id))
    ticket = client.post("/auth/ws-ticket", headers=auth_headers_a).json()["ticket"]
    for _ in range(2):
        assert client.post("/auth/logout", headers=auth_headers_a).status_code == 200
    assert db.query(RevokedSession).one().jti != "expired"
    # Simulate a new worker without local state and a freshly restarted Redis.
    security._local_revoked_tokens.clear()
    redis.get.side_effect = None
    redis.get.return_value = None
    assert client.get("/auth/me", headers=auth_headers_a).status_code == 401
    result = client.get("/auth/me", headers={"Authorization": f"Bearer {other_token}"})
    assert result.status_code == 200
    assert "no-store" in result.headers["cache-control"]
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(f"/notifications/ws?ticket={ticket}"):
            pytest.fail("A logged-out session's ticket was accepted")
    assert closed.value.code == 1008


def test_cookie_logout_closes_active_ticket(client, user_a):
    response = client.post("/auth/login", json={"email": user_a.email, "password": "password123"})
    assert "httponly" in response.headers["set-cookie"].lower()
    assert "no-store" in response.headers["cache-control"]
    ticket = client.post("/auth/ws-ticket").json()["ticket"]
    with client.websocket_connect(f"/notifications/ws?ticket={ticket}") as ws:
        ws.send_text("ping")
        assert ws.receive_text() == "pong"
        assert client.post("/auth/logout").status_code == 200
        ws.send_text("ping")
        assert ws.receive()["code"] == 1008
    assert "access_token" not in client.cookies
    assert client.get("/auth/me").status_code == 401


def test_docker_contexts_exclude_local_state():
    root = Path(__file__).resolve().parents[2]
    for directory in ("backend", "frontend"):
        patterns = (root / directory / ".dockerignore").read_text().splitlines()
        assert "**/.env*" in patterns
        if directory == "backend":
            assert {"**/*.db*", "**/*.sqlite*", "**/uploads"} <= set(patterns)
    patterns = (root / ".dockerignore").read_text().splitlines()
    assert "**" in patterns and "!infra/docker/init-extensions.sql" in patterns


@pytest.mark.skipif(is_sqlite or os.getenv("PX_TEST_POSTGRES") != "1", reason="Requires disposable PostgreSQL")
def test_postgres_app_tables_are_private():
    with engine.connect() as connection:
        protected = set(connection.scalars(text("""
            SELECT tablename FROM pg_tables WHERE schemaname = current_schema() AND rowsecurity
        """)))
        assert set(Base.metadata.tables) <= protected
        grants = connection.execute(text("""
            SELECT table_name, grantee FROM information_schema.table_privileges
            WHERE table_schema = current_schema() AND grantee IN ('PUBLIC', 'anon', 'authenticated')
        """))
        assert not [(table, role) for table, role in grants if table in Base.metadata.tables]
