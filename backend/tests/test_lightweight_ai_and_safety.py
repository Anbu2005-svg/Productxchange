"""Tests for lightweight pg_trgm hybrid search, SQL recommendations, swap suggestions,
fair price ranges, NL filter parsing, safety heuristics, and single-call AI metadata."""
import io
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import httpx
from geoalchemy2.functions import ST_MakePoint, ST_SetSRID

from app.ai import pricing, search
from app.core.config import settings
from app.core.public_cache import invalidate_public_catalog_cache
from app.core.safety import detect_chat_safety_warning, detect_listing_safety_flag
from app.models.notification import SavedSearch
from app.models.product import Product, ProductStatus, SavedProduct, TransactionType
from app.models.report import Block
from app.models.transaction import Transaction, TransactionState

VALID_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def _mock_resp(content: str) -> Mock:
    resp = Mock(spec=httpx.Response)
    resp.status_code = 200
    resp.raise_for_status.return_value = None
    resp.json.return_value = {"choices": [{"message": {"content": content}}]}
    return resp


def _make_product(db, seller_id: int, **kwargs) -> Product:
    defaults = {
        "seller_id": seller_id,
        "title": "Sample Campus Item",
        "description": "Clean used item",
        "category": "Textbooks & Study Material",
        "condition": "Good",
        "price": 400.0,
        "transaction_type": TransactionType.BUY,
        "latitude": 12.9716,
        "longitude": 77.5946,
        "location": ST_SetSRID(ST_MakePoint(77.5946, 12.9716), 4326),
        "pickup_area": "Private Dorm 301",
        "status": ProductStatus.ACTIVE,
    }
    defaults.update(kwargs)
    p = Product(**defaults)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def test_pricing_tiers_and_ai_bound_sanitization(db, user_a, user_b):
    # Reject unsafe / malformed AI bounds
    for bad in (None, True, False, -10, 0, float("nan"), float("inf"), 99_999_999, "abc"):
        assert pricing.sanitize_ai_price_bound(bad) is None
    assert pricing.sanitize_ai_price_bound("₹1,250") == 1250.0

    # Tier 3: AI estimate (inverted bounds swapped cleanly)
    ai_only = pricing.suggest_price_range(db, "Sports & Fitness", "Good", ai_min=900, ai_max=600)
    assert ai_only is not None
    assert ai_only["source"] == "ai_estimate"
    assert ai_only["min"] == 600
    assert ai_only["max"] == 900
    assert ai_only["suggested"] == 750

    # Tier 2: Active market listings adjusted by condition (>= 3 listings)
    for price, cond in ((1000.0, "Brand New"), (850.0, "Like New"), (700.0, "Good")):
        _make_product(db, user_a.id, category="Sports & Fitness", price=price, condition=cond)
    market = pricing.suggest_price_range(db, "Sports & Fitness", "Good", ai_min=100, ai_max=200)
    assert market is not None
    assert market["source"] == "market_active"
    assert market["sample_size"] == 3
    assert market["suggested"] == 700

    # Fair condition should scale lower than Brand New
    market_fair = pricing.suggest_price_range(db, "Sports & Fitness", "Fair")
    market_new = pricing.suggest_price_range(db, "Sports & Fitness", "Brand New")
    assert market_fair["suggested"] < market["suggested"] < market_new["suggested"]

    # Tier 1: Completed deals (>= 5 transactions) override active listings
    prod = _make_product(db, user_a.id, category="Sports & Fitness", price=500.0)
    for amt in (400, 450, 500, 550, 600):
        db.add(
            Transaction(
                product_id=prod.id,
                buyer_id=user_b.id,
                seller_id=user_a.id,
                state=TransactionState.COMPLETED,
                agreed_price=float(amt),
            )
        )
    db.commit()
    completed = pricing.suggest_price_range(db, "Sports & Fitness", "Good")
    assert completed["source"] == "completed_deals"
    assert completed["sample_size"] == 5
    assert completed["suggested"] == 500.0
    assert pricing.suggest_price(db, "Sports & Fitness", "Good") == 500.0


def test_hybrid_search_relevance_escaping_and_sort_cache(client, db, user_a):
    invalidate_public_catalog_cache()
    desc_only = _make_product(
        db,
        user_a.id,
        title="Hostel Study Lamp",
        description="Comes with free calculator pouch",
        price=300.0,
        created_at=datetime.now(timezone.utc),
    )
    title_match = _make_product(
        db,
        user_a.id,
        title="Casio Scientific Calculator",
        description="Barely used fx-991EX",
        price=850.0,
        created_at=datetime.now(timezone.utc) - timedelta(days=5),
    )
    _make_product(
        db,
        user_a.id,
        title="100% Cotton Bedsheet",
        description="Clean hostel sheet",
        price=250.0,
    )

    # Default sort when q is set is relevance: title match beats newer description-only match
    res = client.get("/products?q=calculator")
    assert res.status_code == 200
    ids = [item["id"] for item in res.json()["items"]]
    assert ids == [title_match.id, desc_only.id]

    # Explicit sort=recent flips back to newest first
    res_recent = client.get("/products?q=calculator&sort=recent")
    assert res_recent.status_code == 200
    assert [item["id"] for item in res_recent.json()["items"]] == [desc_only.id, title_match.id]

    # LIKE wildcard % must be treated literally (only matches "100% Cotton Bedsheet")
    res_pct = client.get("/products?q=%25")
    assert res_pct.status_code == 200
    assert len(res_pct.json()["items"]) == 1
    assert "100%" in res_pct.json()["items"][0]["title"]

    # Nearby relevance sort blends text score + proximity
    res_nearby = client.get("/products/nearby/search?lat=12.9716&lng=77.5946&radius_km=10&q=calculator&sort=relevance")
    assert res_nearby.status_code == 200
    assert res_nearby.json()[0]["id"] == title_match.id

    # Invalid sort rejected cleanly by query validator
    assert client.get("/products?sort=drop_table").status_code == 422


def test_sql_recommendations_and_exchange_swap_suggestions(client, db, user_a, user_b, admin_user, auth_headers_a, auth_headers_b):
    user_a.college = "SREC"
    user_b.college = "SREC"
    admin_user.college = "Other College"
    db.commit()

    # User A owns an EXCHANGE item
    my_swap = _make_product(
        db,
        user_a.id,
        title="Arduino Starter Kit",
        category="Lab Equipment & Calculators",
        price=1200.0,
        transaction_type=TransactionType.EXCHANGE,
    )
    # Strong swap candidate: EXCHANGE, same campus, similar price (₹1100), same category
    best_swap = _make_product(
        db,
        user_b.id,
        title="Scientific Graphing Calculator",
        category="Lab Equipment & Calculators",
        price=1100.0,
        transaction_type=TransactionType.EXCHANGE,
    )
    # Weaker swap candidate: EXCHANGE, far price (₹9000), different campus, different category
    weak_swap = _make_product(
        db,
        admin_user.id,
        title="Road Bicycle",
        category="Cycles & Mobility",
        price=9000.0,
        transaction_type=TransactionType.EXCHANGE,
        latitude=13.0827,
        longitude=80.2707,
        location=ST_SetSRID(ST_MakePoint(80.2707, 13.0827), 4326),
    )
    # Non-EXCHANGE listing must never appear in swap suggestions
    buy_item = _make_product(
        db,
        user_b.id,
        title="Digital Multimeter",
        category="Lab Equipment & Calculators",
        price=1150.0,
        transaction_type=TransactionType.BUY,
    )

    swaps = client.get(f"/products/{my_swap.id}/swap-suggestions", headers=auth_headers_a)
    assert swaps.status_code == 200
    swap_ids = [item["id"] for item in swaps.json()]
    assert swap_ids[0] == best_swap.id
    assert weak_swap.id in swap_ids
    assert my_swap.id not in swap_ids
    assert buy_item.id not in swap_ids
    # Privacy check: pickup_area stays masked
    assert swaps.json()[0]["pickup_area"] is None

    # Recommendations use saved searches & saved items and exclude own/blocked items
    db.add(SavedSearch(user_id=user_a.id, signature="sig-lab-1", category="Lab Equipment & Calculators", q="multimeter"))
    db.add(SavedProduct(user_id=user_a.id, product_id=weak_swap.id))
    db.commit()

    rec_res = client.get("/products/recommended", headers=auth_headers_a)
    assert rec_res.status_code == 200
    rec_ids = [item["id"] for item in rec_res.json()]
    assert rec_ids[0] == buy_item.id
    assert my_swap.id not in rec_ids

    # Block user_b -> both swap suggestions and recommendations must hide user_b's items immediately
    db.add(Block(blocker_id=user_a.id, blocked_id=user_b.id))
    db.commit()
    swaps_after = client.get(f"/products/{my_swap.id}/swap-suggestions", headers=auth_headers_a)
    assert best_swap.id not in [item["id"] for item in swaps_after.json()]
    rec_after = client.get("/products/recommended", headers=auth_headers_a)
    assert buy_item.id not in [item["id"] for item in rec_after.json()]


def test_natural_language_search_parser_local_and_ai_sanitization(client, auth_headers_a, monkeypatch):
    # Unauthenticated request rejected
    assert client.post("/ai/parse-search", json={"query": "book under 300"}).status_code == 401
    # Extra fields rejected (ConfigDict extra='forbid')
    assert client.post("/ai/parse-search", json={"query": "book", "evil": 1}, headers=auth_headers_a).status_code == 422

    # Deterministic local parsing (0 external HTTP calls)
    def fail_if_called(*args, **kwargs):
        raise AssertionError("External AI must not be called when local parser matches filters!")

    monkeypatch.setattr(httpx, "post", fail_if_called)
    r1 = client.post(
        "/ai/parse-search",
        json={"query": "engineering chemistry book under 400 good condition"},
        headers=auth_headers_a,
    )
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["source"] == "local"
    assert d1["category"] == "Textbooks & Study Material"
    assert d1["condition"] == "Good"
    assert d1["max_price"] == 400.0
    assert "chemistry" in (d1["q"] or "").lower()

    r2 = client.post(
        "/ai/parse-search",
        json={"query": "casio calculator for swap between 300 and 900 3d"},
        headers=auth_headers_a,
    )
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["category"] == "Lab Equipment & Calculators"
    assert d2["transaction_type"] == "EXCHANGE"
    assert d2["min_price"] == 300.0
    assert d2["max_price"] == 900.0
    assert d2["has_3d"] is True

    # Ambiguous query falls back to AI and strictly allowlists / sanitizes untrusted model output
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key-nl")
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *args, **kwargs: _mock_resp(
            '{"q":"<script>x</script>drafter","category":"INVALID_CATEGORY",'
            '"condition":"like new","transaction_type":"DROP TABLE","min_price":-5,"max_price":500,"has_3d":"yes"}'
        ),
    )
    r3 = client.post("/ai/parse-search", json={"query": "drafting gear"}, headers=auth_headers_a)
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["source"] == "ai"
    assert "<script>" not in (d3["q"] or "")
    assert d3["category"] is None
    assert d3["condition"] == "Like New"
    assert d3["transaction_type"] is None
    assert d3["min_price"] is None
    assert d3["max_price"] == 500.0
    assert d3["has_3d"] is None


def test_suggest_listing_returns_price_range_condition_notes_and_safety_flag(client, auth_headers_a, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-key-ai-plus")
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *args, **kwargs: _mock_resp(
            '{"title":"Chemistry Book","description":"Used textbook.",'
            '"category":"Textbooks & Study Material","condition":"Good",'
            '"condition_notes":["Minor cover crease","<b>Clean pages</b>","a","b","c","d","overflow"],'
            '"price_min_inr":250,"price_max_inr":400,'
            '"safety_flag":"ok","safety_reason":""}'
        ),
    )
    res = client.post(
        "/ai/suggest-listing",
        files={"file": ("book.png", io.BytesIO(VALID_PNG), "image/png")},
        headers=auth_headers_a,
    )
    assert res.status_code == 200
    data = res.json()
    assert data["suggested_price_range"] == {
        "min": 250,
        "max": 400,
        "suggested": 320,
        "source": "ai_estimate",
        "sample_size": 0,
    }
    assert data["suggested_price"] == 320
    assert len(data["condition_notes"]) == 6
    assert "<b>" not in data["condition_notes"][1]
    assert data["safety_flag"] == "ok"
    assert data["safety_reason"] is None

    # Prohibited item triggers advisory review flag (heuristic catches even if AI says ok)
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *args, **kwargs: _mock_resp(
            '{"title":"Nicotine Vape Pod","description":"Lightly used.","product_type":"vape",'
            '"category":"Other","condition":"Good","safety_flag":"ok","safety_reason":""}'
        ),
    )
    res2 = client.post(
        "/ai/suggest-listing",
        files={"file": ("item.png", io.BytesIO(VALID_PNG), "image/png")},
        headers=auth_headers_a,
    )
    assert res2.status_code == 200
    assert res2.json()["safety_flag"] == "review"
    assert "age-restricted" in res2.json()["safety_reason"].lower()


def test_chat_scam_warnings_and_admin_flagged_listings(client, db, user_a, user_b, auth_headers_a, auth_headers_b, auth_headers_admin):
    # Pure unit checks
    assert detect_chat_safety_warning("Can we meet at the library at 4 pm?") is None
    assert detect_chat_safety_warning("Please send OTP first to verify")["code"] == "otp_or_pin_phish"
    assert detect_chat_safety_warning("Pay advance amount via UPI before meeting")["code"] == "advance_payment"
    assert detect_chat_safety_warning("Pay here https://bit.ly/3fake")["code"] == "suspicious_link"
    assert detect_chat_safety_warning("Let's move to WhatsApp")["code"] == "off_platform"
    assert detect_listing_safety_flag("Engineering Maths Textbook", "Clean pages") is None
    assert detect_listing_safety_flag("Fake ID card printing", "Fast delivery") is not None

    # End-to-end chat: warning attached without blocking/altering message
    convo_id = client.post(f"/chat/conversations/start?other_user_id={user_b.id}", headers=auth_headers_a).json()["conversation_id"]
    sent = client.post(
        f"/chat/conversations/{convo_id}/messages",
        json={"content": "Send advance via UPI before meeting me"},
        headers=auth_headers_a,
    )
    assert sent.status_code == 200
    assert sent.json()["safety_warning"]["level"] == "high"
    assert sent.json()["safety_warning"]["code"] == "advance_payment"

    fetched = client.get(f"/chat/conversations/{convo_id}/messages", headers=auth_headers_b)
    assert fetched.status_code == 200
    assert fetched.json()[0]["safety_warning"]["code"] == "advance_payment"

    # Admin flagged-listings endpoint is admin-only and advisory-only
    flagged_prod = _make_product(db, user_a.id, title="Disposable Vape Pen", description="Mint flavor", category="Other")
    assert client.get("/admin/flagged-listings", headers=auth_headers_a).status_code == 403
    adm = client.get("/admin/flagged-listings", headers=auth_headers_admin)
    assert adm.status_code == 200
    assert any(item["id"] == flagged_prod.id for item in adm.json()["flagged"])
    # Product must remain ACTIVE (never auto-deleted)
    db.refresh(flagged_prod)
    assert flagged_prod.status == ProductStatus.ACTIVE


def test_pg_trgm_schema_validation_rejects_unsafe_identifier():
    assert search._SCHEMA_IDENT_RE.fullmatch("extensions")
    assert search._SCHEMA_IDENT_RE.fullmatch("public")
    assert not search._SCHEMA_IDENT_RE.fullmatch("public; DROP TABLE users;--")
    assert not search._SCHEMA_IDENT_RE.fullmatch("1invalid")
