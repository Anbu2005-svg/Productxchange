from datetime import datetime, timedelta, timezone
import json
import threading
import time

import pytest
from geoalchemy2.functions import ST_MakePoint, ST_SetSRID
from sqlalchemy import event

from app.core.public_cache import (
    BoundedTTLCache,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_TTL_SECONDS,
    invalidate_public_catalog_cache,
    public_catalog_cache,
)
from app.core.security import create_access_token
from app.models.product import Product, ProductStatus, SavedProduct, TransactionType
from app.models.report import Block
from app.models.transaction import Transaction, TransactionState

PUBLIC_CACHE_CONTROL = "public, max-age=0, s-maxage=10, stale-while-revalidate=30"
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def reset_public_cache():
    invalidate_public_catalog_cache()
    public_catalog_cache.reset_stats()
    yield
    invalidate_public_catalog_cache()
    public_catalog_cache.reset_stats()


class QueryRecorder:
    def __init__(self, engine):
        self.engine = engine
        self.statements: list[str] = []

    def _listener(self, conn, cursor, statement, parameters, context, executemany):
        self.statements.append(statement)

    def __enter__(self):
        self.statements.clear()
        event.listen(self.engine, "before_cursor_execute", self._listener)
        return self

    def __exit__(self, exc_type, exc, tb):
        event.remove(self.engine, "before_cursor_execute", self._listener)


def test_public_cache_lru_bound_ttl_generation_and_threads():
    assert public_catalog_cache.max_entries == DEFAULT_MAX_ENTRIES == 128
    assert public_catalog_cache.default_ttl == DEFAULT_TTL_SECONDS == 15.0

    cache = BoundedTTLCache(max_entries=128, default_ttl=15.0)
    for idx in range(200):
        cache.set(f"k:{idx}", idx)
    stats = cache.stats()
    assert stats["size"] == 128
    assert cache.get("k:0") == (False, None)
    assert cache.get("k:71") == (False, None)
    assert cache.get("k:72") == (True, 72)

    # Touching k:72 keeps it alive ahead of k:73 during LRU eviction
    cache.set("k:200", 200)
    assert cache.stats()["size"] == 128
    assert cache.get("k:72") == (True, 72)
    assert cache.get("k:73") == (False, None)

    # TTL expiration
    short = BoundedTTLCache(max_entries=10, default_ttl=0.05)
    short.set("temp", "value")
    assert short.get("temp") == (True, "value")
    time.sleep(0.08)
    assert short.get("temp") == (False, None)

    # Generation guard rejects stale fills after invalidation
    gen = cache.generation
    cache.invalidate()
    assert cache.set("stale", "old", expected_generation=gen) is False
    assert cache.get("stale") == (False, None)
    assert cache.set("fresh", "new", expected_generation=cache.generation) is True
    assert cache.get("fresh") == (True, "new")

    # Concurrent access never exceeds max_entries
    errors: list[Exception] = []

    def worker(offset: int):
        try:
            for i in range(100):
                key = f"t:{(offset + i) % 160}"
                cache.set(key, i)
                cache.get(key)
                if i % 37 == 0:
                    cache.invalidate(prefix="t:1")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(idx * 17,)) for idx in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert cache.stats()["size"] <= 128


def test_anonymous_products_cached_and_campuses_and_categories_headers(client, db, user_a):
    prod = Product(
        seller_id=user_a.id,
        title="Algorithms CLRS Book",
        description="Hardcover third edition",
        category="Textbooks & Study Material",
        condition="Good",
        price=750.0,
        transaction_type=TransactionType.BUY,
        latitude=12.971598,
        longitude=77.594562,
        pickup_area="Secret Room 402",
        embedding="[0.1, 0.2]",
        ai_suggested_category="Textbooks & Study Material",
        ai_suggested_price=700.0,
        ai_suggested_description="AI summary",
        status=ProductStatus.ACTIVE,
    )
    db.add(prod)
    db.commit()

    engine = db.get_bind()
    with QueryRecorder(engine) as rec1:
        res1 = client.get("/products")
    assert res1.status_code == 200
    assert res1.headers["cache-control"] == PUBLIC_CACHE_CONTROL
    assert "Authorization" in res1.headers["vary"]
    assert "Cookie" in res1.headers["vary"]
    assert res1.headers["x-total-count"] == "1"
    body1 = res1.json()
    assert body1["total_count"] == 1
    assert body1["items"][0]["pickup_area"] is None
    assert body1["items"][0]["latitude"] == 12.97
    assert body1["items"][0]["college"] == user_a.college
    assert len(rec1.statements) >= 1
    joined_sql = "\n".join(rec1.statements).lower()
    for excluded in (
        "embedding",
        "ai_suggested_category",
        "ai_suggested_price",
        "ai_suggested_description",
        "password_hash",
    ):
        assert excluded not in joined_sql
    assert public_catalog_cache.stats()["misses"] == 1

    # Repeat anonymous query serves from cache with zero DB queries
    with QueryRecorder(engine) as rec2:
        res2 = client.get("/products")
    assert res2.status_code == 200
    assert res2.headers["cache-control"] == PUBLIC_CACHE_CONTROL
    assert res2.headers["x-total-count"] == "1"
    assert res2.json() == body1
    assert rec2.statements == []
    assert public_catalog_cache.stats()["hits"] == 1

    # Invalid range is never publicly cached
    bad_res = client.get("/products?min_price=500&max_price=100")
    assert bad_res.status_code == 400
    assert bad_res.headers["cache-control"] == "private, no-store"

    # Campuses endpoint caches repeat reads with public header
    with QueryRecorder(engine) as camp_rec1:
        camp1 = client.get("/products/campuses")
    assert camp1.status_code == 200
    assert camp1.headers["cache-control"] == PUBLIC_CACHE_CONTROL
    assert len(camp_rec1.statements) >= 1
    assert any(c["college"] == user_a.college and c["count"] == 1 for c in camp1.json())

    with QueryRecorder(engine) as camp_rec2:
        camp2 = client.get("/products/campuses")
    assert camp2.status_code == 200
    assert camp2.headers["cache-control"] == PUBLIC_CACHE_CONTROL
    assert camp2.json() == camp1.json()
    assert camp_rec2.statements == []

    # Static categories endpoint advertises public caching
    cat_res = client.get("/products/categories")
    assert cat_res.status_code == 200
    assert "public" in cat_res.headers["cache-control"]


def test_public_cache_invalidates_on_all_product_mutations(client, db, user_a, auth_headers_a, tmp_path, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "STORAGE_BACKEND", "local")
    monkeypatch.setattr(settings, "LOCAL_STORAGE_DIR", str(tmp_path))

    assert client.get("/products").json()["total_count"] == 0
    assert public_catalog_cache.stats()["size"] == 1

    # Create invalidates cache immediately
    created = client.post(
        "/products",
        json={
            "title": "Graphing Calculator",
            "description": "Works great",
            "category": "Lab Equipment & Calculators",
            "condition": "Good",
            "price": 1200.0,
            "transaction_type": "BUY",
            "latitude": 12.9716,
            "longitude": 77.5946,
            "pickup_area": "Library Gate",
        },
        headers=auth_headers_a,
    )
    assert created.status_code == 200
    pid = created.json()["id"]
    after_create = client.get("/products").json()
    assert after_create["total_count"] == 1
    assert after_create["items"][0]["price"] == 1200.0

    # Update invalidates cache immediately
    updated = client.patch(f"/products/{pid}", json={"price": 950.0}, headers=auth_headers_a)
    assert updated.status_code == 200
    assert client.get("/products").json()["items"][0]["price"] == 950.0

    # Image upload invalidates cache immediately
    img1 = client.post(
        f"/products/{pid}/images",
        files={"file": ("front.png", TINY_PNG, "image/png")},
        headers=auth_headers_a,
    )
    assert img1.status_code == 200
    assert len(client.get("/products").json()["items"][0]["image_urls"]) == 1

    # 3D conversion invalidates cache immediately
    img2 = client.post(
        f"/products/{pid}/images",
        files={"file": ("side.png", TINY_PNG, "image/png")},
        headers=auth_headers_a,
    )
    assert img2.status_code == 200
    assert client.get("/products?has_3d=true").json()["total_count"] == 0
    conv = client.post(
        f"/products/{pid}/3d-convert",
        json={"angles": {"front": img1.json()["url"], "back": img2.json()["url"]}},
        headers=auth_headers_a,
    )
    assert conv.status_code == 200, conv.text
    assert client.get("/products?has_3d=true").json()["total_count"] == 1

    # Bump invalidates cache immediately and refreshes created_at without setting any expiry countdown
    prod = db.query(Product).filter(Product.id == pid).first()
    old_ts = datetime.now(timezone.utc) - timedelta(days=3)
    prod.created_at = old_ts
    db.commit()
    invalidate_public_catalog_cache()
    bumped = client.post(f"/products/{pid}/bump", headers=auth_headers_a)
    assert bumped.status_code == 200
    after_bump = client.get("/products").json()["items"][0]
    assert after_bump["is_expired"] is False
    assert after_bump["days_remaining"] is None
    assert datetime.fromisoformat(after_bump["created_at"].replace("Z", "+00:00")).replace(tzinfo=timezone.utc) > old_ts.replace(tzinfo=timezone.utc)

    # Renew alias invalidates cache immediately and refreshes created_at
    prod = db.query(Product).filter(Product.id == pid).first()
    prod.created_at = old_ts
    db.commit()
    invalidate_public_catalog_cache()
    renewed = client.post(f"/products/{pid}/renew", headers=auth_headers_a)
    assert renewed.status_code == 200
    after_renew = client.get("/products").json()["items"][0]
    assert after_renew["is_expired"] is False
    assert after_renew["days_remaining"] is None
    assert datetime.fromisoformat(after_renew["created_at"].replace("Z", "+00:00")).replace(tzinfo=timezone.utc) > old_ts.replace(tzinfo=timezone.utc)

    # Delete invalidates cache immediately
    deleted = client.delete(f"/products/{pid}", headers=auth_headers_a)
    assert deleted.status_code == 200
    assert client.get("/products").json()["total_count"] == 0


def test_authenticated_products_never_cached_or_poison_public_cache(
    client, db, user_a, user_b, auth_headers_b
):
    confirmed_prod = Product(
        seller_id=user_a.id,
        title="Confirmed Lab Kit",
        category="Lab Equipment & Calculators",
        price=600.0,
        transaction_type=TransactionType.BUY,
        latitude=12.971598,
        longitude=77.594562,
        pickup_area="Secret Hostel B-402",
        status=ProductStatus.ACTIVE,
    )
    open_prod = Product(
        seller_id=user_a.id,
        title="Open Desk Lamp",
        category="Hostel & Room Essentials",
        price=300.0,
        transaction_type=TransactionType.BUY,
        latitude=12.971598,
        longitude=77.594562,
        pickup_area="Private Gate 9",
        status=ProductStatus.ACTIVE,
    )
    db.add_all([confirmed_prod, open_prod])
    db.commit()
    db.refresh(confirmed_prod)
    db.refresh(open_prod)

    db.add(
        Transaction(
            product_id=confirmed_prod.id,
            buyer_id=user_b.id,
            seller_id=user_a.id,
            state=TransactionState.CONFIRMED,
            agreed_price=600.0,
        )
    )
    db.commit()

    # Authenticated request must never write to or hit public cache
    auth_res = client.get("/products", headers=auth_headers_b)
    assert auth_res.status_code == 200
    assert auth_res.headers["cache-control"] == "private, no-store"
    by_id = {p["id"]: p for p in auth_res.json()["items"]}
    assert by_id[confirmed_prod.id]["pickup_area"] == "Secret Hostel B-402"
    assert by_id[open_prod.id]["pickup_area"] is None
    assert public_catalog_cache.stats()["size"] == 0

    # Anonymous request gets masked pickup areas and populates public cache
    anon_res = client.get("/products")
    assert anon_res.status_code == 200
    assert anon_res.headers["cache-control"] == PUBLIC_CACHE_CONTROL
    anon_by_id = {p["id"]: p for p in anon_res.json()["items"]}
    assert anon_by_id[confirmed_prod.id]["pickup_area"] is None
    assert anon_by_id[confirmed_prod.id]["latitude"] == 12.97
    assert anon_by_id[open_prod.id]["pickup_area"] is None
    assert public_catalog_cache.stats()["size"] == 1

    # Blocked-seller isolation must remain intact even while anonymous cache is warm
    db.add(Block(blocker_id=user_b.id, blocked_id=user_a.id))
    db.commit()
    blocked_res = client.get("/products", headers=auth_headers_b)
    assert blocked_res.status_code == 200
    assert blocked_res.headers["cache-control"] == "private, no-store"
    assert blocked_res.json()["items"] == []

    # Anonymous cache still unaffected
    assert client.get("/products").json()["total_count"] == 2

    # Cookie-authenticated requests must also bypass public cache and stay private, no-store
    login_res = client.post("/auth/login", json={"email": user_b.email, "password": "password123"})
    assert login_res.status_code == 200
    assert login_res.headers["cache-control"] == "private, no-store"
    cookie_feed = client.get("/products")
    assert cookie_feed.status_code == 200
    assert cookie_feed.headers["cache-control"] == "private, no-store"
    assert cookie_feed.json()["items"] == []

    me_res = client.get("/auth/me")
    assert me_res.status_code == 200
    assert me_res.headers["cache-control"] == "private, no-store"

    logout_res = client.post("/auth/logout")
    assert logout_res.status_code == 200
    assert logout_res.headers["cache-control"] == "private, no-store"


def test_deferred_columns_and_seller_load_only_across_feed_endpoints(client, db, user_a, user_b, auth_headers_b):
    p1 = Product(
        seller_id=user_a.id,
        title="Deferred Column Book One",
        description="First item",
        category="Textbooks & Study Material",
        condition="Like New",
        price=400.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9716,
        longitude=77.5946,
        location=ST_SetSRID(ST_MakePoint(77.5946, 12.9716), 4326),
        has_3d=True,
        image_angles=json.dumps({"front": "/uploads/front.png"}),
        embedding="[0.1, 0.2, 0.3]",
        ai_suggested_category="Textbooks & Study Material",
        ai_suggested_price=420.0,
        ai_suggested_description="Generated description",
        status=ProductStatus.ACTIVE,
    )
    p2 = Product(
        seller_id=user_a.id,
        title="Deferred Column Book Two",
        description="Second item",
        category="Textbooks & Study Material",
        condition="Good",
        price=300.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9720,
        longitude=77.5950,
        location=ST_SetSRID(ST_MakePoint(77.5950, 12.9720), 4326),
        embedding="[0.4, 0.5, 0.6]",
        ai_suggested_category="Textbooks & Study Material",
        ai_suggested_price=310.0,
        ai_suggested_description="Generated description 2",
        status=ProductStatus.ACTIVE,
    )
    db.add_all([p1, p2])
    db.commit()
    db.refresh(p1)
    db.refresh(p2)

    db.add(SavedProduct(user_id=user_b.id, product_id=p1.id))
    db.add(
        Transaction(
            product_id=p2.id,
            buyer_id=user_b.id,
            seller_id=user_a.id,
            state=TransactionState.PENDING,
            agreed_price=300.0,
        )
    )
    db.commit()

    engine = db.get_bind()
    endpoints = [
        ("/products?skip=1&limit=1", None, True),
        ("/products", auth_headers_b, False),
        ("/products/nearby/search?lat=12.9716&lng=77.5946&radius_km=10", None, False),
        ("/products/nearby/search?lat=12.9716&lng=77.5946&radius_km=10", auth_headers_b, False),
        ("/products/recommended", None, False),
        ("/products/recommended", auth_headers_b, False),
        ("/products/saved", auth_headers_b, False),
    ]

    for url, headers, check_paginated in endpoints:
        with QueryRecorder(engine) as rec:
            res = client.get(url, headers=headers)
        assert res.status_code == 200, f"{url} failed: {res.text}"
        data = res.json()
        items = data["items"] if isinstance(data, dict) else data
        assert len(items) >= 1
        assert items[0]["college"] == user_a.college
        if check_paginated:
            assert data["total_count"] == 2
        if url == "/products/saved":
            assert items[0]["id"] == p1.id
            assert items[0]["is_saved"] is True
            assert items[0]["has_3d"] is True
            assert items[0]["image_angles"] == {"front": "/uploads/front.png"}

        product_selects = [s.lower() for s in rec.statements if "from products" in s.lower()]
        assert product_selects, f"Expected products query for {url}"
        for stmt in product_selects:
            assert "embedding" not in stmt
            assert "ai_suggested_category" not in stmt
            assert "ai_suggested_price" not in stmt
            assert "ai_suggested_description" not in stmt
            # Joined seller column list must never select sensitive columns like password_hash
            assert "password_hash" not in stmt
            assert "session_version" not in stmt
            assert "email" not in stmt
            assert "phone" not in stmt
        # No lazy-load follow-up SELECTs for individual seller rows
        seller_lazy_loads = [
            s for s in rec.statements
            if "from users" in s.lower() and "products" not in s.lower() and "password_hash" in s.lower()
        ]
        if headers is None:
            assert seller_lazy_loads == []
        else:
            # At most the single auth lookup for the authenticated user
            assert len(seller_lazy_loads) <= 1


def test_cross_router_mutations_invalidate_public_cache(
    client, db, user_a, user_b, auth_headers_a, auth_headers_b, auth_headers_admin
):
    prod = Product(
        seller_id=user_a.id,
        title="Cross Router Cache Item",
        category="Textbooks & Study Material",
        price=500.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9716,
        longitude=77.5946,
        status=ProductStatus.ACTIVE,
    )
    db.add(prod)
    db.commit()
    db.refresh(prod)

    # Warm anonymous catalog + campuses caches
    assert client.get("/products").json()["total_count"] == 1
    assert any(c["college"] == user_a.college and c["count"] == 1 for c in client.get("/products/campuses").json())

    # Profile college update invalidates both catalog and campuses immediately
    res_college = client.patch("/auth/me", json={"college": "Updated Campus"}, headers=auth_headers_a)
    assert res_college.status_code == 200
    assert client.get("/products").json()["items"][0]["college"] == "Updated Campus"
    assert any(c["college"] == "Updated Campus" and c["count"] == 1 for c in client.get("/products/campuses").json())

    # Transaction confirm -> cancel invalidates catalog immediately
    tx_res = client.post(
        "/transactions",
        json={"product_id": prod.id, "offer_amount": 450.0},
        headers=auth_headers_b,
    )
    assert tx_res.status_code == 200
    tx_id = tx_res.json()["id"]
    assert client.post(f"/transactions/{tx_id}/action", json={"action": "accept"}, headers=auth_headers_a).status_code == 200
    assert client.get("/products").json()["total_count"] == 1
    assert client.post(f"/transactions/{tx_id}/action", json={"action": "confirm"}, headers=auth_headers_a).status_code == 200
    assert client.get("/products").json()["total_count"] == 0
    assert client.post(f"/transactions/{tx_id}/action", json={"action": "cancel"}, headers=auth_headers_a).status_code == 200
    assert client.get("/products").json()["total_count"] == 1

    # Admin suspend / unsuspend invalidates catalog immediately
    assert client.post(f"/admin/users/{user_a.id}/suspend", headers=auth_headers_admin).status_code == 200
    assert client.get("/products").json()["total_count"] == 0
    assert client.post(f"/admin/users/{user_a.id}/unsuspend", headers=auth_headers_admin).status_code == 200
    assert client.get("/products").json()["total_count"] == 1

    # Account deletion invalidates catalog immediately (mint fresh token after suspend bumped session_version)
    db.refresh(user_a)
    fresh_headers_a = {
        "Authorization": f"Bearer {create_access_token(subject=str(user_a.id), session_version=user_a.session_version)}"
    }
    assert client.delete("/auth/me", headers=fresh_headers_a).status_code == 200
    assert client.get("/products").json()["total_count"] == 0

    # Admin listing removal invalidates catalog immediately
    prod2 = Product(
        seller_id=user_b.id,
        title="Admin Remove Cache Item",
        category="Electronics & Gadgets",
        price=900.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9716,
        longitude=77.5946,
        status=ProductStatus.ACTIVE,
    )
    db.add(prod2)
    db.commit()
    db.refresh(prod2)
    invalidate_public_catalog_cache()
    assert client.get("/products").json()["total_count"] == 1
    assert client.post(f"/admin/listings/{prod2.id}/remove", headers=auth_headers_admin).status_code == 200
    assert client.get("/products").json()["total_count"] == 0


def test_condition_whitespace_and_auth_header_cache_isolation(client, db, user_a):
    null_cond = Product(
        seller_id=user_a.id,
        title="No Condition Field Item",
        category="Other",
        condition=None,
        price=250.0,
        transaction_type=TransactionType.BUY,
        latitude=12.9716,
        longitude=77.5946,
        status=ProductStatus.ACTIVE,
    )
    db.add(null_cond)
    db.commit()

    # Empty and whitespace-only condition values must behave identically (no NULL-row drop or cache poisoning)
    r_space = client.get("/products?condition=%20")
    r_empty = client.get("/products?condition=")
    assert r_space.status_code == 200 and r_empty.status_code == 200
    assert r_space.json()["total_count"] == 1
    assert r_empty.json()["total_count"] == 1
    assert r_space.json() == r_empty.json()

    invalidate_public_catalog_cache()
    r_empty_first = client.get("/products?condition=")
    r_space_second = client.get("/products?condition=%20")
    assert r_empty_first.json()["total_count"] == 1
    assert r_space_second.json()["total_count"] == 1

    # Requests carrying auth headers/cookies stay private, no-store even when get_optional_current_user returns None
    invalidate_public_catalog_cache()
    r_bad_hdr = client.get("/products", headers={"Authorization": "Bearer invalid-token"})
    assert r_bad_hdr.status_code == 200
    assert r_bad_hdr.headers["cache-control"] == "private, no-store"
    assert public_catalog_cache.stats()["size"] == 0

    client.cookies.set("access_token", "expired-token")
    try:
        r_bad_cookie = client.get("/products")
    finally:
        client.cookies.delete("access_token")
    assert r_bad_cookie.status_code == 200
    assert r_bad_cookie.headers["cache-control"] == "private, no-store"
    assert public_catalog_cache.stats()["size"] == 0

