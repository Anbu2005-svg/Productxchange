import pytest


def test_chat_websocket_unauthorized_rejected(client):
    """Verify that websocket connection without a valid token is rejected."""
    with pytest.raises(Exception):
        with client.websocket_connect("/chat/ws/1") as ws:
            pass


def test_notifications_websocket_unauthorized_rejected(client):
    """Verify that notification websocket without token is rejected."""
    with pytest.raises(Exception):
        with client.websocket_connect("/notifications/ws") as ws:
            pass
