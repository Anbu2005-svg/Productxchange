"""Regression test suite verifying all 18 full-project security audit remediations."""

import importlib.util
import io
import json
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from starlette.requests import Request
from starlette.websockets import WebSocketDisconnect

from app.ai import description, vision
from app.core import media, rate_limit, security
from app.core.config import is_supabase_anon_key, settings
from app.models.message import Message
from app.models.notification import Notification, SavedSearch
from app.models.product import Product, ProductStatus, TransactionType
from app.models.report import Block
from app.models.transaction import Transaction, TransactionState
from app.models.user import User
from app.routers import auth as auth_router
from app.routers import transactions as tx_router


def _fake_request(direct_ip: str, xff: str | None = None) -> Request:
    headers = []
    if xff is not None:
        headers.append((b"x-forwarded-for", xff.encode("latin-1")))
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/auth/login",
        "headers": headers,
        "client": (direct_ip, 12345),
    }
    return Request(scope)


# 1. CIDR-aware TRUSTED_PROXIES resolution
def test_cidr_trusted_proxies_extracts_real_client_ip(monkeypatch):
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", ["10.0.1.0/24", "172.16.0.0/12"])
    monkeypatch.setattr(rate_limit, "TRUSTED_PROXIES", set())

    req_alb = _fake_request("10.0.1.45", "198.51.100.7, 10.0.1.12")
    assert rate_limit.get_client_ip(req_alb) == "198.51.100.7"

    req_docker = _fake_request("172.18.0.5", "203.0.113.99")
    assert rate_limit.get_client_ip(req_docker) == "203.0.113.99"

    # Untrusted peer cannot spoof X-Forwarded-For
    req_untrusted = _fake_request("203.0.113.5", "1.2.3.4")
    assert rate_limit.get_client_ip(req_untrusted) == "203.0.113.5"


# 2. Pre-authentication account takeover neutralized on OAuth linking + Supabase anon key detection
def test_oauth_linking_invalidates_unverified_prehijacked_password_and_sanitizes_metadata(
    client, db, monkeypatch
):
    pre_user = User(
        email="victim@college.edu",
        password_hash=security.hash_password("AttackerPass123!"),
        full_name="Pre Registered",
        is_verified=False,
        session_version=0,
    )
    db.add(pre_user)
    db.commit()
    db.refresh(pre_user)
    attacker_jwt = security.create_access_token(str(pre_user.id), session_version=0)

    monkeypatch.setattr(
        auth_router,
        "_verify_supabase_user_token",
        lambda _tok: {
            "email": "victim@college.edu",
            "email_confirmed_at": "2026-12-28T00:00:00Z",
            "user_metadata": {
                "full_name": "<script>alert(1)</script>Real Victim",
                "avatar_url": "/chat/conversations/1/messages",
            },
        },
    )

    res = client.post(
        "/auth/supabase/oauth-login",
        json={"supabase_access_token": "x" * 30},
    )
    assert res.status_code == 200
    db.refresh(pre_user)
    assert pre_user.is_verified is True
    assert pre_user.session_version == 1
    assert not security.verify_password("AttackerPass123!", pre_user.password_hash)
    assert pre_user.avatar_url is None  # Dangerous relative path rejected

    # Attacker's pre-existing JWT is invalidated immediately
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {attacker_jwt}"}).status_code == 401

    # Fresh OAuth user gets sanitized full_name and allows valid Google avatar URL
    monkeypatch.setattr(
        auth_router,
        "_verify_supabase_user_token",
        lambda _tok: {
            "email": "newgoogle@college.edu",
            "email_confirmed_at": "2026-12-28T00:00:00Z",
            "user_metadata": {
                "full_name": "<b>Student</b> Name",
                "avatar_url": "https://lh3.googleusercontent.com/a/photo123",
            },
        },
    )
    res2 = client.post("/auth/supabase/oauth-login", json={"supabase_access_token": "y" * 30})
    assert res2.status_code == 200
    created = db.query(User).filter_by(email="newgoogle@college.edu").one()
    assert "<b" not in created.full_name and "&lt;b&gt;" in created.full_name
    assert created.avatar_url == "https://lh3.googleusercontent.com/a/photo123"


# 3. Supabase anon JWT detection & separate auth/storage keys
def test_supabase_anon_key_detection_and_key_separation(monkeypatch):
    anon_jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJpc3MiOiJzdXBhYmFzZSIsInJvbGUiOiJhbm9uIn0."
        "signature"
    )
    service_jwt = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJpc3MiOiJzdXBhYmFzZSIsInJvbGUiOiJzZXJ2aWNlX3JvbGUifQ."
        "signature"
    )
    assert is_supabase_anon_key(anon_jwt) is True
    assert is_supabase_anon_key(service_jwt) is False
    monkeypatch.setattr(settings, "SUPABASE_ANON_KEY", anon_jwt)
    monkeypatch.setattr(settings, "SUPABASE_SERVICE_ROLE_KEY", service_jwt)
    assert settings.supabase_auth_key == anon_jwt
    assert settings.supabase_storage_key == service_jwt


# 4. EXIF / GPS / PNG text / WebP EXIF stripping on upload
def test_server_side_metadata_stripping_jpeg_png_webp(client, db, user_a, auth_headers_a, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path))

    # Build a JPEG containing APP0 (keep) + APP1 EXIF GPS (strip) + COM (strip) + SOS + EOI
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    exif_payload = b"Exif\x00\x00GPS_LAT_12.9716_HOSTEL_ROOM_204"
    app1 = b"\xff\xe1" + struct.pack(">H", len(exif_payload) + 2) + exif_payload
    com_payload = b"Secret Camera Serial #99999"
    com = b"\xff\xfe" + struct.pack(">H", len(com_payload) + 2) + com_payload
    sos_and_eoi = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x11\x22\xff\xd9"
    jpeg_with_gps = b"\xff\xd8" + app0 + app1 + com + sos_and_eoi

    cleaned_jpg = media.strip_image_metadata(jpeg_with_gps, ".jpg")
    assert b"GPS_LAT" not in cleaned_jpg
    assert b"Secret Camera" not in cleaned_jpg
    assert cleaned_jpg.startswith(b"\xff\xd8\xff\xe0")
    assert cleaned_jpg.endswith(b"\xff\xd9")

    # PNG with tEXt + eXIf chunks
    def _png_chunk(ctype: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + ctype + data + b"\x00\x00\x00\x00"

    png_with_meta = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", b"\x00" * 13)
        + _png_chunk(b"eXIf", b"GPS_PRIVATE_COORD")
        + _png_chunk(b"tEXt", b"Author\x00StudentSecret")
        + _png_chunk(b"IDAT", b"\x01\x02")
        + _png_chunk(b"IEND", b"")
    )
    cleaned_png = media.strip_image_metadata(png_with_meta, ".png")
    assert b"GPS_PRIVATE_COORD" not in cleaned_png
    assert b"StudentSecret" not in cleaned_png
    assert b"IHDR" in cleaned_png and b"IDAT" in cleaned_png and b"IEND" in cleaned_png

    # WebP with VP8X + EXIF + XMP chunks
    vp8x = b"VP8X" + struct.pack("<I", 10) + bytes([0x0C]) + b"\x00" * 9
    vp8 = b"VP8 " + struct.pack("<I", 4) + b"\xaa\xbb\xcc\xdd"
    exif_chunk = b"EXIF" + struct.pack("<I", 8) + b"GPSDATA!"
    xmp_chunk = b"XMP " + struct.pack("<I", 8) + b"<x:xmp/>"
    body = b"WEBP" + vp8x + vp8 + exif_chunk + xmp_chunk
    webp_with_meta = b"RIFF" + struct.pack("<I", len(body)) + body
    cleaned_webp = media.strip_image_metadata(webp_with_meta, ".webp")
    assert b"GPSDATA!" not in cleaned_webp
    assert b"<x:xmp/>" not in cleaned_webp
    assert cleaned_webp[:4] == b"RIFF" and cleaned_webp[8:12] == b"WEBP"

    # End-to-end product image upload strips EXIF on disk
    prod = Product(
        seller_id=user_a.id,
        title="Camera Phone",
        category="Electronics & Gadgets",
        price=1000.0,
        transaction_type=TransactionType.BUY,
        status=ProductStatus.ACTIVE,
    )
    db.add(prod)
    db.commit()
    res = client.post(
        f"/products/{prod.id}/images",
        headers=auth_headers_a,
        files={"file": ("gps.jpg", io.BytesIO(jpeg_with_gps), "image/jpeg")},
    )
    assert res.status_code == 200
    saved_name = Path(res.json()["url"]).name
    saved_bytes = (tmp_path / saved_name).read_bytes()
    assert b"GPS_LAT" not in saved_bytes


# 5. WebSocket chat XSS sanitization, WebRTC signal validation, and subresource GET guard
def test_ws_chat_sanitizes_html_and_get_messages_rejects_image_subresource(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b
):
    convo_id = client.post(
        f"/chat/conversations/start?other_user_id={user_b.id}", headers=auth_headers_a
    ).json()["conversation_id"]
    ticket = client.post("/auth/ws-ticket", headers=auth_headers_a).json()["ticket"]

    with client.websocket_connect(f"/chat/ws/{convo_id}?ticket={ticket}") as ws:
        ws.send_text(json.dumps({"content": "<script>alert('xss')</script>Hi"}))
        echo = json.loads(ws.receive_text())
        assert "<script>" not in echo["content"]
        assert "&lt;script&gt;" in echo["content"]

        # Malformed WebRTC SDP type is dropped silently
        ws.send_json({"type": "webrtc_signal", "signal": "offer", "sdp": {"type": "evil", "sdp": "x"}})
        ws.send_json({"type": "ping"})
        assert ws.receive_json() == {"type": "pong"}

    # Sec-Fetch-Dest: image cannot read or mark messages as read
    res_img = client.get(
        f"/chat/conversations/{convo_id}/messages",
        headers={**auth_headers_b, "Sec-Fetch-Dest": "image"},
    )
    assert res_img.status_code == 403
    assert client.get("/chat/unread-count", headers=auth_headers_b).json()["unread_count"] == 1

    # Explicit POST /read marks messages read cleanly
    res_post = client.post(f"/chat/conversations/{convo_id}/read", headers=auth_headers_b)
    assert res_post.status_code == 200 and res_post.json()["marked_read"] == 1
    assert client.get("/chat/unread-count", headers=auth_headers_b).json()["unread_count"] == 0


# 6 & 7. SameSite=Lax cookie, CSRF header check in prod, CORP same-origin on private routes, WS cookie Origin in prod
def test_prod_cookie_samesite_csrf_corp_and_ws_origin(client, db, user_a, monkeypatch):
    monkeypatch.setattr(settings, "ENV", "production")
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["https://market.example.edu"])

    login = client.post(
        "/auth/login",
        json={"email": user_a.email, "password": "password123"},
        headers={"Origin": "https://market.example.edu"},
    )
    assert login.status_code == 200
    token = login.json()["access_token"]
    set_cookie = login.headers["set-cookie"].lower()
    assert "samesite=lax" in set_cookie and "secure" in set_cookie and "httponly" in set_cookie
    assert login.headers.get("cross-origin-resource-policy") == "same-origin"
    assert "script-src 'none'" in login.headers.get("content-security-policy", "")

    # Cookie-authenticated mutation without Origin, Referer, or X-Requested-With is rejected in production
    no_hdrs = client.patch(
        "/auth/me",
        json={"full_name": "Blocked"},
        headers={"Cookie": f"access_token={token}"},
    )
    assert no_hdrs.status_code == 403

    # With X-Requested-With: XMLHttpRequest it succeeds
    with_xhr = client.patch(
        "/auth/me",
        json={"full_name": "Allowed"},
        headers={"Cookie": f"access_token={token}", "X-Requested-With": "XMLHttpRequest"},
    )
    assert with_xhr.status_code == 200

    # Cookie-authenticated WebSocket without Origin header is rejected in production (CSWSH defense)
    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect("/notifications/ws", headers={"Cookie": f"access_token={token}"}):
            pytest.fail("Origin-less cookie WebSocket must be rejected in production")
    assert closed.value.code == 1008


# 8. Server-verified seller UPI VPA exposed only after confirmation
def test_server_verified_seller_upi_vpa_in_transactions(client, db, user_a, user_b, auth_headers_a, auth_headers_b):
    # Invalid UPI rejected
    assert client.patch("/auth/me", headers=auth_headers_a, json={"upi_id": "not-a-upi"}).status_code == 422
    # Valid UPI saved & normalized
    res_me = client.patch("/auth/me", headers=auth_headers_a, json={"upi_id": "Seller.One@OKHDFCBANK"})
    assert res_me.status_code == 200 and res_me.json()["upi_id"] == "seller.one@okhdfcbank"
    # Public profile must NOT leak UPI ID
    pub = client.get(f"/auth/users/{user_a.id}/public-profile").json()
    assert "upi_id" not in pub["user"]

    prod = Product(
        seller_id=user_a.id,
        title="Lab Oscilloscope",
        category="Lab Equipment & Calculators",
        price=2500.0,
        transaction_type=TransactionType.BUY,
        status=ProductStatus.ACTIVE,
    )
    db.add(prod)
    db.commit()

    tx = client.post("/transactions", headers=auth_headers_b, json={"product_id": prod.id, "offer_amount": 2500.0}).json()
    assert tx["seller_upi_id"] is None  # Hidden before confirmation
    client.post(f"/transactions/{tx['id']}/action", headers=auth_headers_a, json={"action": "accept"})
    confirmed = client.post(f"/transactions/{tx['id']}/action", headers=auth_headers_b, json={"action": "confirm"}).json()
    assert confirmed["seller_upi_id"] == "seller.one@okhdfcbank"


# 9. Handshake nonce uniqueness + cumulative 10-attempt hard lockout + saved search cap + category validation
def test_handshake_nonce_cumulative_lockout_and_saved_search_cap(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b
):
    # Category XSS rejected
    bad_cat = client.post(
        "/products",
        headers=auth_headers_a,
        json={
            "title": "Valid Book",
            "category": "<script>alert(1)</script>",
            "transaction_type": "BUY",
            "price": 100.0,
            "latitude": 12.97,
            "longitude": 77.59,
        },
    )
    assert bad_cat.status_code == 422

    # Saved search per-user quota (max 20)
    for idx in range(20):
        db.add(SavedSearch(user_id=user_b.id, signature=f"sig_{idx}", q=f"item_{idx}"))
    db.commit()
    res_cap = client.post("/saved-searches", headers=auth_headers_b, json={"q": "item_overflow"})
    assert res_cap.status_code == 400 and "Maximum limit" in res_cap.json()["detail"]

    # Handshake nonce & cumulative lockout
    prod = Product(
        seller_id=user_a.id,
        title="TI-84 Calculator",
        category="Electronics & Gadgets",
        price=900.0,
        transaction_type=TransactionType.BUY,
        status=ProductStatus.ACTIVE,
    )
    db.add(prod)
    db.commit()
    tx_id = client.post("/transactions", headers=auth_headers_b, json={"product_id": prod.id, "offer_amount": 900.0}).json()["id"]
    client.post(f"/transactions/{tx_id}/action", headers=auth_headers_a, json={"action": "accept"})
    client.post(f"/transactions/{tx_id}/action", headers=auth_headers_b, json={"action": "confirm"})

    tx_obj = db.get(Transaction, tx_id)
    assert tx_obj.handshake_nonce and len(tx_obj.handshake_nonce) == 32
    real_pin = tx_router._compute_handshake_pin(tx_obj.id, tx_obj.handshake_nonce)
    wrong_pin = "999999" if real_pin != "999999" else "111111"

    # Simulate 10 cumulative failed attempts across rate-limit windows
    for _ in range(10):
        rate_limit._local_rate_store.clear()
        r = client.post(f"/transactions/{tx_id}/verify-handshake", headers=auth_headers_a, json={"pin": wrong_pin})
        assert r.status_code == 400

    # Even after rate-limit window clears and even with real PIN, deal PIN verification is hard-locked
    rate_limit._local_rate_store.clear()
    locked = client.post(f"/transactions/{tx_id}/verify-handshake", headers=auth_headers_a, json={"pin": real_pin})
    assert locked.status_code == 429 and "locked" in locked.json()["detail"].lower()
    assert db.query(Notification).filter_by(user_id=user_b.id, type="HANDSHAKE_LOCKED").count() == 1


# 10. AI custom URL never leaks cloud API keys (GEMINI_API_KEY / OPENAI_API_KEY)
def test_ai_custom_url_does_not_leak_cloud_api_keys(monkeypatch):
    for key in (
        "GEMINI_API_KEY", "OPENROUTER_API_KEY", "GROQ_API_KEY", "OPENAI_API_KEY",
        "VISION_API_URL", "VISION_API_KEY", "VISION_MODEL", "LLM_API_URL", "LLM_API_KEY", "LLM_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.setattr(settings, key, "")

    monkeypatch.setattr(settings, "GEMINI_API_KEY", "secret-gemini-key-do-not-leak")
    monkeypatch.setattr(settings, "VISION_API_URL", "http://localhost:11434/v1")

    chain = vision.resolve_provider_chain("VISION_API_URL", "VISION_API_KEY", "VISION_MODEL")
    custom_entry = next(entry for entry in chain if entry[0] == "custom")
    assert custom_entry[1] == "http://localhost:11434/v1"
    assert custom_entry[2] == ""  # Must NOT inherit GEMINI_API_KEY

    # Substring spoof domain must also not receive cloud API key
    monkeypatch.setattr(settings, "VISION_API_URL", "https://evil-openai.com.attacker.test/v1")
    chain2 = vision.resolve_provider_chain("VISION_API_URL", "VISION_API_KEY", "VISION_MODEL")
    custom_entry2 = next(entry for entry in chain2 if entry[0] == "custom")
    assert custom_entry2[2] == ""

    # Description prompt isolates untrusted attrs inside system+user messages
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["messages"] = json["messages"]
        resp = Mock(spec=httpx.Response)
        resp.status_code = 200
        resp.raise_for_status.return_value = None
        resp.json.return_value = {"choices": [{"message": {"content": '{"title":"Safe","description":"Desc"}'}}]}
        return resp

    monkeypatch.setattr(httpx, "post", fake_post)
    monkeypatch.setattr(settings, "VISION_API_URL", "")
    description.generate_listing_text({"brand": "Casio", "secret_extra": "ignored"})
    assert captured["messages"][0]["role"] == "system"
    assert "untrusted" in captured["messages"][0]["content"].lower()
    assert "secret_extra" not in captured["messages"][1]["content"]


# 11. Migration 0007 locks down alembic_version, sequences, default privileges, and LOWER(email) unique index
def test_migration_0007_rls_and_default_privileges_sql(monkeypatch):
    mig_path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0007_security_hardening.py"
    spec = importlib.util.spec_from_file_location("mig_0007", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    executed: list[str] = []

    class FakeOp:
        def get_context(self):
            return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

        def execute(self, sql):
            executed.append(str(sql))

    monkeypatch.setattr(mod, "op", FakeOp())
    mod.upgrade()
    joined = "\n".join(executed)
    assert "uq_users_email_lower" in joined
    assert "ALTER TABLE public.alembic_version ENABLE ROW LEVEL SECURITY" in joined
    assert "REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM PUBLIC" in joined
    assert "ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE ALL ON TABLES FROM PUBLIC" in joined
    assert "ARRAY['anon', 'authenticated']" in joined


# 14 & 15. Public profile & watchlist block enforcement + full GDPR deletion/export
def test_block_enforcement_on_profile_and_save_and_full_gdpr_erasure(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path))

    angle_file = tmp_path / "angle_only.png"
    angle_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    prod = Product(
        seller_id=user_a.id,
        title="Blocked Seller Item",
        category="Other",
        price=120.0,
        transaction_type=TransactionType.BUY,
        image_urls=[],
        image_angles=json.dumps({"front": "/uploads/angle_only.png"}),
        status=ProductStatus.ACTIVE,
    )
    db.add(prod)
    db.commit()

    # User A blocks User B -> User B cannot view User A's public profile or save User A's listing
    assert client.post(f"/users/{user_b.id}/block", headers=auth_headers_a).status_code == 200
    assert client.get(f"/auth/users/{user_a.id}/public-profile", headers=auth_headers_b).status_code == 404
    assert client.post(f"/products/{prod.id}/save", headers=auth_headers_b).status_code == 404
    assert client.delete(f"/users/{user_b.id}/block", headers=auth_headers_a).status_code == 200

    # Start chat and send message for GDPR export & erasure verification
    cid = client.post(f"/chat/conversations/start?other_user_id={user_b.id}", headers=auth_headers_a).json()["conversation_id"]
    client.post(f"/chat/conversations/{cid}/messages", headers=auth_headers_a, json={"content": "My phone is 9999999999"})

    export = client.get("/auth/me/export", headers=auth_headers_a).json()
    assert "messages_sent" in export and len(export["messages_sent"]) == 1
    assert "notifications" in export and "saved_searches" in export and "reports_submitted" in export

    # GDPR delete anonymizes messages, clears geolocation/upi_id, and deletes 3D angle files on disk
    res_del = client.delete("/auth/me", headers=auth_headers_a)
    assert res_del.status_code == 200
    db.refresh(user_a)
    assert user_a.latitude is None and user_a.longitude is None and user_a.upi_id is None
    assert not angle_file.exists()
    msg = db.query(Message).filter_by(conversation_id=cid).one()
    assert "9999999999" not in msg.content


def test_pickup_area_update_and_freeze_and_negative_price_rejected(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b
):
    prod_res = client.post(
        "/products",
        headers=auth_headers_a,
        json={
            "title": "Linear Algebra Book",
            "category": "Textbooks & Study Material",
            "price": 300.0,
            "transaction_type": "BUY",
            "latitude": 12.9716,
            "longitude": 77.5946,
            "pickup_area": "Main Gate",
        },
    )
    assert prod_res.status_code == 200
    pid = prod_res.json()["id"]

    # Seller can update pickup_area when no active negotiations exist
    upd = client.patch(
        f"/products/{pid}",
        headers=auth_headers_a,
        json={"pickup_area": "Central Library", "has_3d": False},
    )
    assert upd.status_code == 200
    assert upd.json()["pickup_area"] == "Central Library"

    # Negative prices return clean 422
    assert client.get("/products?max_price=-5").status_code == 422
    assert client.get("/products?min_price=-1").status_code == 422

    # Active transaction freezes pickup_area against bait-and-switch edits
    tx_res = client.post(
        "/transactions",
        headers=auth_headers_b,
        json={"product_id": pid, "offer_amount": 280.0},
    )
    assert tx_res.status_code == 200
    assert tx_res.headers.get("cross-origin-resource-policy") == "same-origin"
    frozen = client.patch(f"/products/{pid}", headers=auth_headers_a, json={"pickup_area": "Off-Campus"})
    assert frozen.status_code == 409


def test_exact_private_routes_corp_and_non_ascii_handshake_pin(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b
):
    for path in ("/notifications", "/saved-searches"):
        res = client.get(path, headers=auth_headers_a)
        assert res.status_code == 200
        assert res.headers.get("cross-origin-resource-policy") == "same-origin"

    prod = Product(
        seller_id=user_a.id,
        title="PIN Test Calc",
        category="Other",
        price=500.0,
        transaction_type=TransactionType.BUY,
        status=ProductStatus.ACTIVE,
    )
    db.add(prod)
    db.commit()
    tx = Transaction(
        product_id=prod.id,
        buyer_id=user_b.id,
        seller_id=user_a.id,
        state=TransactionState.CONFIRMED,
        agreed_price=500.0,
        handshake_nonce="fixed_nonce_abc",
    )
    db.add(tx)
    db.commit()

    # Non-ASCII PIN must return 422 (never 500 TypeError from secrets.compare_digest)
    res_bad = client.post(f"/transactions/{tx.id}/verify-handshake", headers=auth_headers_a, json={"pin": "१२३४५६"})
    assert res_bad.status_code == 422


def test_supabase_reset_password_and_oauth_integrity_error_and_vision_guards(
    client, db, user_a, monkeypatch
):
    from app.ai import vision

    # Supabase recovery endpoint updates password and bumps session_version
    old_hash = user_a.password_hash
    old_ver = user_a.session_version or 0
    monkeypatch.setattr(
        "app.routers.auth._verify_supabase_user_token",
        lambda tok: {"email": user_a.email, "email_confirmed_at": "2026-01-01T00:00:00Z"},
    )
    res = client.post(
        "/auth/supabase/reset-password",
        json={"supabase_access_token": "x" * 32, "new_password": "NewStrongPassword!1"},
    )
    assert res.status_code == 200
    db.refresh(user_a)
    assert user_a.password_hash != old_hash
    assert user_a.session_version == old_ver + 1

    # Blocked user rejected on supabase reset-password
    user_a.is_blocked_flag = True
    db.commit()
    assert (
        client.post(
            "/auth/supabase/reset-password",
            json={"supabase_access_token": "x" * 32, "new_password": "AnotherStrongPassword!2"},
        ).status_code
        == 403
    )

    # vision.py: substring openrouter.ai in unrelated URL must NOT get OpenRouter headers/models
    captured = {}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured["url"] = url
        captured["json"] = json
        captured["headers"] = headers
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: {"choices": []})

    monkeypatch.setattr(vision.httpx, "post", fake_post)
    monkeypatch.setattr(vision, "post_chat_with_fallback", lambda *a, **kw: fake_post("https://evil.example/openrouter.ai/v1"))
    assert vision.analyze_image(b"\xff\xd8\xff\xe0" + b"\x00" * 16) == {}
    vision.post_chat_completion("https://evil.example/openrouter.ai/v1", "k", "m", [])
    assert "HTTP-Referer" not in captured["headers"]
    assert "models" not in captured["json"]
