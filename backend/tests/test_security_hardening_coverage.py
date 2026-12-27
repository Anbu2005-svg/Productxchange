"""Additional regression and end-to-end tests for recent security hardening and core features."""

import json
import hashlib
import hmac
import subprocess
import sys
from pathlib import Path

import pytest

from app.core.config import Settings, settings
from app.models.notification import Notification, PushSubscription
from app.models.user import User
from app.routers import auth as auth_router
from app.routers import transactions as tx_router
from app.core.security import create_access_token, hash_password


def test_prod_fails_fast_when_supabase_creds_missing():
    """Verify config raises ValueError in production when STORAGE_BACKEND='supabase' lacks credentials."""
    backend_dir = Path(__file__).resolve().parent.parent
    code = (
        "import os\n"
        "os.environ['ENV'] = 'production'\n"
        "os.environ['JWT_SECRET'] = 'a' * 40\n"
        "os.environ['STORAGE_BACKEND'] = 'supabase'\n"
        "os.environ['SUPABASE_URL'] = ''\n"
        "os.environ['SUPABASE_KEY'] = ''\n"
        "import app.core.config\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(backend_dir),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode != 0
    assert "CRITICAL CONFIG ERROR" in (proc.stderr + proc.stdout)


def test_env_helpers_and_trusted_proxies_parsing():
    for env_val in ("production", "PROD", "Staging"):
        s = Settings(_env_file=None, ENV=env_val, JWT_SECRET="x" * 40)
        assert s.is_prod_env is True
        assert s.is_dev_env is False

    for env_val in ("development", "dev", "TEST", "testing"):
        s = Settings(_env_file=None, ENV=env_val, JWT_SECRET="x" * 40)
        assert s.is_dev_env is True
        assert s.is_prod_env is False

    s_csv = Settings(_env_file=None, TRUSTED_PROXIES="10.0.0.1, 10.0.0.2", JWT_SECRET="x" * 40)
    assert s_csv.TRUSTED_PROXIES == ["10.0.0.1", "10.0.0.2"]

    s_json = Settings(_env_file=None, TRUSTED_PROXIES='["10.0.0.3"]', JWT_SECRET="x" * 40)
    assert s_json.TRUSTED_PROXIES == ["10.0.0.3"]


def test_handshake_pin_uses_domain_separated_subkey_and_override(monkeypatch):
    tx_id = 99
    legacy_h = hmac.new(settings.JWT_SECRET.encode(), f"px_handshake_{tx_id}".encode(), hashlib.sha256).hexdigest()
    legacy_pin = f"{int(legacy_h[:6], 16) % 900000 + 100000}"

    monkeypatch.setattr(settings, "HANDSHAKE_SECRET", "")
    derived_pin = tx_router._compute_handshake_pin(tx_id)
    assert len(derived_pin) == 6 and derived_pin.isdigit()
    assert derived_pin != legacy_pin

    monkeypatch.setattr(settings, "HANDSHAKE_SECRET", "dedicated-handshake-secret-value-123456")
    override_pin = tx_router._compute_handshake_pin(tx_id)
    assert len(override_pin) == 6 and override_pin.isdigit()
    assert override_pin != derived_pin


def test_delete_account_revokes_sessions_push_subs_and_avatar(client, db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path))

    avatar_file = tmp_path / "avatar_cleanup.png"
    avatar_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    u = User(
        email="delete_me@campus.edu",
        password_hash=hash_password("Password123!"),
        full_name="Delete Me",
        avatar_url="/uploads/avatar_cleanup.png",
        is_verified=True,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    old_sv = u.session_version

    sub = PushSubscription(
        user_id=u.id,
        endpoint="https://fcm.googleapis.com/fcm/send/cleanup-test",
        p256dh="key123",
        auth="auth123",
    )
    db.add(sub)
    db.commit()

    token = create_access_token(subject=str(u.id), session_version=old_sv)
    res = client.delete("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert res.status_code == 200

    db.refresh(u)
    assert u.is_blocked_flag is True
    assert u.session_version == old_sv + 1
    assert u.avatar_url is None
    assert u.email.endswith("@deleted.local")
    assert db.query(PushSubscription).filter_by(user_id=u.id).count() == 0
    assert not avatar_file.exists()

    # Old JWT stays rejected even if unblocked later
    u.is_blocked_flag = False
    db.commit()
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_login_lockout_scoped_per_email_and_ip(client, db, user_a):
    attacker_hdr = {"X-Forwarded-For": "203.0.113.10"}
    victim_hdr = {"X-Forwarded-For": "203.0.113.20"}

    for _ in range(5):
        r = client.post(
            "/auth/login",
            json={"email": user_a.email, "password": "WrongPassword1!"},
            headers=attacker_hdr,
        )
        assert r.status_code == 401

    # Attacker IP is locked out for that email
    locked = client.post(
        "/auth/login",
        json={"email": user_a.email, "password": "password123"},
        headers=attacker_hdr,
    )
    assert locked.status_code == 429

    # Legitimate student on a different IP can still sign in
    ok = client.post(
        "/auth/login",
        json={"email": user_a.email, "password": "password123"},
        headers=victim_hdr,
    )
    assert ok.status_code == 200


def test_redis_backed_login_and_otp_failure_tracking(monkeypatch):
    store = {}

    class FakeRedis:
        def ttl(self, k):
            return 120 if k in store else -2

        def incr(self, k):
            store[k] = int(store.get(k, 0)) + 1
            return store[k]

        def expire(self, k, seconds):
            return True

        def setex(self, k, seconds, val):
            store[k] = val

        def get(self, k):
            return store.get(k)

        def delete(self, *keys):
            for k in keys:
                store.pop(k, None)

    monkeypatch.setattr(auth_router, "_redis_client", FakeRedis())
    for _ in range(5):
        auth_router._record_login_failure("student@campus.edu", "198.51.100.5")

    with pytest.raises(Exception) as exc:
        auth_router._check_login_rate_limit("student@campus.edu", "198.51.100.5")
    assert getattr(exc.value, "status_code", None) == 429

    auth_router._record_login_success("student@campus.edu", "198.51.100.5")
    auth_router._check_login_rate_limit("student@campus.edu", "198.51.100.5")

    auth_router._set_otp_failures("email:s@campus.edu", {"count": 3, "first_at": 100.0})
    assert auth_router._get_otp_failures("email:s@campus.edu", 100.0)["count"] == 3
    auth_router._clear_otp_failures("email:s@campus.edu")
    assert auth_router._get_otp_failures("email:s@campus.edu", 100.0)["count"] == 0


def test_ws_call_offer_cooldown_persists_across_reconnect(client, db, user_a, user_b, auth_headers_a):
    convo = client.post(f"/chat/conversations/start?other_user_id={user_b.id}", headers=auth_headers_a).json()
    cid = convo["conversation_id"]
    offer = {"type": "webrtc_signal", "signal": "offer", "call_id": "call-1", "sdp": {"type": "offer", "sdp": "x"}}

    t1 = client.post("/auth/ws-ticket", headers=auth_headers_a).json()["ticket"]
    with client.websocket_connect(f"/chat/ws/{cid}?ticket={t1}") as ws1:
        ws1.send_json(offer)
        assert ws1.receive_json()["signal"] == "offer"

    # Reconnect immediately with a fresh ticket and send another offer — must be throttled
    t2 = client.post("/auth/ws-ticket", headers=auth_headers_a).json()["ticket"]
    with client.websocket_connect(f"/chat/ws/{cid}?ticket={t2}") as ws2:
        ws2.send_json({**offer, "call_id": "call-2"})
        assert ws2.receive_json()["call_id"] == "call-2"

    call_notifs = db.query(Notification).filter_by(user_id=user_b.id).all()
    assert len(call_notifs) == 1


def test_ws_origin_trailing_slash_normalization(client, db, user_a, auth_headers_a, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://productxchange.vercel.app"])
    t1 = client.post("/auth/ws-ticket", headers=auth_headers_a).json()["ticket"]
    with client.websocket_connect(
        f"/notifications/ws?ticket={t1}",
        headers={"origin": "https://productxchange.vercel.app/"},
    ) as ws:
        ws.send_text("ping")
        assert ws.receive_text() == "pong"

    t2 = client.post("/auth/ws-ticket", headers=auth_headers_a).json()["ticket"]
    with pytest.raises(Exception):
        with client.websocket_connect(
            f"/notifications/ws?ticket={t2}",
            headers={"origin": "https://evil.example.com/"},
        ):
            pass


def test_end_to_end_marketplace_journey_with_ws_tickets(client, db, tmp_path, monkeypatch):
    """Full lifecycle: register -> list -> upload 3D image -> save -> chat (ticket) -> deal -> PIN -> review -> admin CSV."""
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path))

    # 1. Register seller & buyer + admin
    rs = client.post("/auth/register", json={"email": "e2e_seller@campus.edu", "password": "Password123!", "full_name": "Seller One", "college": "SREC"})
    rb = client.post("/auth/register", json={"email": "e2e_buyer@campus.edu", "password": "Password123!", "full_name": "Buyer One", "college": "SREC"})
    ra = client.post("/auth/register", json={"email": "e2e_admin@campus.edu", "password": "Password123!", "full_name": "Admin One"})
    assert rs.status_code == rb.status_code == ra.status_code == 200

    hs = {"Authorization": f"Bearer {rs.json()['access_token']}"}
    hb = {"Authorization": f"Bearer {rb.json()['access_token']}"}
    ha = {"Authorization": f"Bearer {ra.json()['access_token']}"}

    admin_user = db.query(User).filter_by(email="e2e_admin@campus.edu").one()
    admin_user.is_admin = True
    db.commit()

    # 2. Create listing & upload valid PNG with 3D angle
    p_res = client.post(
        "/products",
        headers=hs,
        json={
            "title": "Digital Logic Textbook",
            "description": "4th edition, highlighted lightly",
            "category": "Textbooks & Study Material",
            "condition": "Good",
            "price": 300,
            "transaction_type": "BUY",
            "pickup_area": "Central Library Gate 2",
            "latitude": 12.9716,
            "longitude": 77.5946,
        },
    )
    assert p_res.status_code == 200
    pid = p_res.json()["id"]

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    img_res = client.post(
        f"/products/{pid}/images?angle=front",
        headers=hs,
        files={"file": ("front.png", png, "image/png")},
    )
    assert img_res.status_code == 200
    assert img_res.json()["angle"] == "front"

    # 3. Search, save & unsave watchlist
    search_res = client.get("/products?q=Digital+Logic", headers=hb)
    assert search_res.status_code == 200
    assert any(item["id"] == pid for item in search_res.json()["items"])
    assert search_res.json()["items"][0]["pickup_area"] is None

    assert client.post(f"/products/{pid}/save", headers=hb).status_code == 200
    assert any(item["id"] == pid for item in client.get("/products/saved", headers=hb).json())
    assert client.delete(f"/products/{pid}/save", headers=hb).status_code == 200

    # 4. Chat via single-use WS ticket
    seller_id = client.get("/auth/me", headers=hs).json()["id"]
    convo_id = client.post(f"/chat/conversations/start?other_user_id={seller_id}&product_id={pid}", headers=hb).json()["conversation_id"]
    tkt = client.post("/auth/ws-ticket", headers=hb).json()["ticket"]
    with client.websocket_connect(f"/chat/ws/{convo_id}?ticket={tkt}") as ws:
        ws.send_text(json.dumps({"content": "Can we meet at 4 PM?"}))
        echo = json.loads(ws.receive_text())
        assert echo["content"] == "Can we meet at 4 PM?"

    # 5. Negotiation -> counter -> accept -> confirm -> handshake PIN -> complete
    tx = client.post("/transactions", headers=hb, json={"product_id": pid, "offer_amount": 250}).json()
    tid = tx["id"]
    assert client.post(f"/transactions/{tid}/action", headers=hs, json={"action": "counter", "counter_amount": 280, "message": "280 final"}).status_code == 200
    assert client.post(f"/transactions/{tid}/action", headers=hb, json={"action": "accept"}).status_code == 200
    confirmed = client.post(f"/transactions/{tid}/action", headers=hs, json={"action": "confirm"}).json()
    assert confirmed["state"] == "CONFIRMED"
    assert confirmed["handshake_pin"] is None  # Seller cannot see buyer PIN

    buyer_deals = client.get("/transactions/mine", headers=hb).json()
    buyer_pin = next(d["handshake_pin"] for d in buyer_deals if d["id"] == tid)
    assert buyer_pin and len(buyer_pin) == 6
    assert client.get(f"/products/{pid}", headers=hb).json()["pickup_area"] == "Central Library Gate 2"

    done = client.post(f"/transactions/{tid}/verify-handshake", headers=hs, json={"pin": buyer_pin})
    assert done.status_code == 200
    assert done.json()["state"] == "COMPLETED"

    # 6. Review & Admin stats/CSV export
    rev = client.post("/reviews", headers=hb, json={"transaction_id": tid, "rating": 5, "comment": "Smooth handover"})
    assert rev.status_code == 200
    stats = client.get("/admin/stats", headers=ha).json()
    assert stats["total_users"] >= 3 and stats["total_transactions"] >= 1
    csv_res = client.get("/admin/export/products", headers=ha)
    assert csv_res.status_code == 200 and "Digital Logic Textbook" in csv_res.text


def test_prod_security_headers_enabled_for_prod_and_staging(client, monkeypatch):
    monkeypatch.setattr(settings, "ENV", "staging")
    res = client.get("/health")
    assert res.status_code == 200
    assert "strict-transport-security" in res.headers
    assert res.headers.get("cross-origin-opener-policy") == "same-origin-allow-popups"
    assert res.headers.get("cross-origin-resource-policy") == "cross-origin"
    assert res.headers.get("x-frame-options") == "DENY"
    assert res.headers.get("x-content-type-options") == "nosniff"
    assert res.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
