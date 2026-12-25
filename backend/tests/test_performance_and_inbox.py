import asyncio
from app.core.websocket import ConnectionManager
from app.models.product import Product, TransactionType
from app.models.transaction import Transaction, TransactionState


def test_chat_inbox_preserves_unread_and_returns_metadata(client, db, user_a, user_b, auth_headers_a, auth_headers_b):
    prod = Product(
        seller_id=user_b.id,
        title="Discrete Mathematics Textbook",
        category="Textbooks & Study Material",
        price=250.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9716,
        longitude=77.5946,
    )
    db.add(prod)
    db.commit()
    db.refresh(prod)

    convo = client.post(
        f"/chat/conversations/start?other_user_id={user_b.id}&product_id={prod.id}",
        headers=auth_headers_a,
    ).json()
    cid = convo["conversation_id"]

    res1 = client.post(
        f"/chat/conversations/{cid}/messages",
        json={"content": "Is this still available?"},
        headers=auth_headers_a,
    )
    assert res1.status_code == 200

    # Seller loads /chat/inbox: must see real sender name, preview, and unread_count == 1
    inbox_res = client.get("/chat/inbox", headers=auth_headers_b)
    assert inbox_res.status_code == 200
    items = inbox_res.json()
    assert len(items) == 1
    assert items[0]["other_user"]["name"] == "User A"
    assert items[0]["product_title"] == "Discrete Mathematics Textbook"
    assert items[0]["last_message"]["content"] == "Is this still available?"
    assert items[0]["unread_count"] == 1

    # Opening inbox must NOT silently mark unread messages as read
    unread_res = client.get("/chat/unread-count", headers=auth_headers_b)
    assert unread_res.status_code == 200
    assert unread_res.json()["unread_count"] == 1


def test_product_list_batch_confirmed_pickup_and_transactions_mine(client, db, user_a, user_b, auth_headers_a):
    prod_confirmed = Product(
        seller_id=user_b.id,
        title="Confirmed Calculator",
        category="Electronics & Gadgets",
        price=500.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9716,
        longitude=77.5946,
        pickup_area="Secret Gate 4",
    )
    prod_unconfirmed = Product(
        seller_id=user_b.id,
        title="Open Laptop Stand",
        category="Hostel & Room Essentials",
        price=300.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9716,
        longitude=77.5946,
        pickup_area="Secret Hostel Block B",
    )
    db.add_all([prod_confirmed, prod_unconfirmed])
    db.commit()
    db.refresh(prod_confirmed)
    db.refresh(prod_unconfirmed)

    tx = Transaction(
        product_id=prod_confirmed.id,
        buyer_id=user_a.id,
        seller_id=user_b.id,
        state=TransactionState.CONFIRMED,
        agreed_price=500.0,
    )
    db.add(tx)
    db.commit()

    feed_res = client.get("/products", headers=auth_headers_a)
    assert feed_res.status_code == 200
    by_id = {p["id"]: p for p in feed_res.json()["items"]}
    assert by_id[prod_confirmed.id]["pickup_area"] == "Secret Gate 4"
    assert by_id[prod_unconfirmed.id]["pickup_area"] is None

    mine_res = client.get("/transactions/mine", headers=auth_headers_a)
    assert mine_res.status_code == 200
    mine = mine_res.json()
    assert len(mine) == 1
    assert mine[0]["product"]["title"] == "Confirmed Calculator"
    assert mine[0]["seller"]["full_name"] == "User B"


def test_websocket_broadcast_skips_publish_when_redis_in_backoff():
    import time
    mgr = ConnectionManager()

    class FailingRedis:
        def __init__(self):
            self.called = False

        async def publish(self, *_args, **_kwargs):
            self.called = True
            raise AssertionError("publish should not be called while redis is in backoff")

    fake_redis = FailingRedis()
    mgr.redis = fake_redis
    mgr._redis_backoff_until = time.monotonic() + 30.0

    delivered = []

    async def fake_deliver(kind, recipient, payload):
        delivered.append((kind, recipient, payload))

    mgr.deliver_local = fake_deliver
    asyncio.run(mgr.broadcast("chat", 1, {"content": "fast"}))

    assert fake_redis.called is False
    assert delivered == [("chat", 1, {"content": "fast"})]


def test_db_pool_defaults_safe_for_managed_poolers():
    from app.core.config import Settings
    from app.core.database import _is_transaction_pooler

    defaults = Settings(_env_file=None)
    assert defaults.DB_POOL_SIZE == 8
    assert defaults.DB_MAX_OVERFLOW == 4
    assert defaults.DB_POOL_SIZE + defaults.DB_MAX_OVERFLOW <= 15
    assert defaults.DB_POOL_TIMEOUT == 30
    assert defaults.DB_POOL_RECYCLE == 300

    assert _is_transaction_pooler(
        "postgresql+psycopg2://postgres.ref:pwd@aws-1-ap-northeast-1.pooler.supabase.com:6543/postgres?sslmode=require"
    ) is True
    assert _is_transaction_pooler(
        "postgresql+psycopg2://postgres.ref:pwd@aws-1-ap-northeast-1.pooler.supabase.com:5432/postgres?sslmode=require"
    ) is False
