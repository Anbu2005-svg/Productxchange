from urllib.parse import parse_qs, urlsplit

from app.core.config import settings
from app.models.notification import Notification
from app.services.transaction_service import TransactionService


def test_call_notification_and_late_join_signaling(client, db, auth_headers_a, auth_headers_b, user_a, user_b):
    convo = client.post(f"/chat/conversations/start?other_user_id={user_b.id}", headers=auth_headers_a).json()
    path = f"/chat/ws/{convo['conversation_id']}"
    offer = {"type": "webrtc_signal", "signal": "offer", "call_id": "ring-1",
             "sdp": {"type": "offer", "sdp": "test-offer"}}
    with client.websocket_connect(path + "?token=" + auth_headers_a["Authorization"].split()[1]) as caller:
        caller.send_json(offer)
        assert caller.receive_json()["sender_id"] == user_a.id
        with client.websocket_connect(path + "?token=" + auth_headers_b["Authorization"].split()[1]) as recipient:
            recipient.send_json({"type": "webrtc_signal", "signal": "check-ringing"})
            assert caller.receive_json()["signal"] == recipient.receive_json()["signal"] == "check-ringing"
            caller.send_json({**offer, "signal": "ringing", "remaining_ms": 40000})
            replay = recipient.receive_json()
            assert replay["call_id"] == "ring-1" and replay["remaining_ms"] == 40000 and replay["sdp"] == offer["sdp"]
            assert caller.receive_json()["signal"] == "ringing"
            recipient.send_json({"type": "webrtc_signal", "signal": "answer", "call_id": "ring-1"})
            assert caller.receive_json()["signal"] == "answer"
    notification = db.query(Notification).filter_by(user_id=user_b.id).one()
    assert user_a.full_name in notification.title
    assert notification.link == f"/chat/{convo['conversation_id']}"


def test_public_email_destinations(client, db, auth_headers_a, user_b, monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_FRONTEND_URL", "https://marketplace.example.edu/")
    links = {}
    monkeypatch.setattr("app.routers.auth.send_password_reset_email",
                        lambda email, name, url: links.update(reset=url))
    monkeypatch.setattr("app.services.email_service.send_new_message_alert",
                        lambda email, sender, content, url: links.update(chat=url))
    monkeypatch.setattr("app.services.transaction_service.send_transactional_email",
                        lambda **mail: links.update(deal=mail["text_content"]))
    reset = client.post("/auth/forgot-password", json={"email": user_b.email})
    assert reset.status_code == 200
    reset_url = urlsplit(links["reset"])
    assert (reset_url.scheme, reset_url.netloc, reset_url.path) == ("https", "marketplace.example.edu", "/login")
    assert "reset_token" not in reset_url.query  # Reset token must not leak in URL query string
    assert parse_qs(reset_url.query).get("reset") == ["1"]
    token = parse_qs(reset_url.fragment)["reset_token"][0]
    assert client.post("/auth/reset-password", json={"token": token, "new_password": "Newsecret123!"}).status_code == 200
    convo = client.post(f"/chat/conversations/start?other_user_id={user_b.id}", headers=auth_headers_a).json()
    cid = convo["conversation_id"]
    assert client.post(f"/chat/conversations/{cid}/messages", headers=auth_headers_a, json={"content": "Hello"}).status_code == 200
    assert links["chat"] == f"https://marketplace.example.edu/chat/{cid}"
    TransactionService(db)._send_notification_email(user_b.id, "Deal confirmed", "Test message")
    assert "https://marketplace.example.edu/deals" in links["deal"]


def test_email_links_fall_back_to_existing_cors_configuration(monkeypatch):
    monkeypatch.setattr(settings, "PUBLIC_FRONTEND_URL", None)
    monkeypatch.setattr(settings, "CORS_ORIGINS", ["http://localhost:3000", "https://marketplace.example.edu"])
    assert settings.frontend_link("/deals") == "https://marketplace.example.edu/deals"
