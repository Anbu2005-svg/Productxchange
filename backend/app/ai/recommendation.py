"""
Step 7e — Lightweight SQL rule-based recommendations & EXCHANGE swap suggestions.

Zero ML dependencies, zero extra RAM, zero DB migrations:
- Uses existing tables (products, saved_products, saved_searches, transactions, blocks, users).
- Strictly applies _FEED_DEFERRED_COLUMNS & _FEED_SELLER_LOAD_OPTION to avoid loading
  embeddings, AI drafts, or sensitive user columns (password_hash, email, phone).
- Strictly excludes suspended sellers, own listings, and bidirectional blocks.
"""
import json
import logging
import math
import os
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

MODEL_PATH = os.getenv("RECOMMENDATION_MODEL_PATH", "/app/ai/models/recommendation_model.json")
_model = None

_CANDIDATE_POOL_SIZE = 60
_SIGNAL_LIMIT = 50

_CONDITION_RANK = {
    "brand new": 4,
    "like new": 3,
    "good": 2,
    "fair": 1,
}


def log_interaction(db, user_id: int, product_id: int, interaction_type: str):
    """Reserved no-op hook until an optional interactions table is added."""
    pass


def get_recommendations(user_id: int, top_n: int = 10) -> list[int]:
    global _model
    if _model is None:
        if not os.path.exists(MODEL_PATH) or not os.path.isfile(MODEL_PATH):
            return []
        try:
            with open(MODEL_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError("Recommendation model JSON must be an object")
            _model = data
        except Exception as e:
            logger.error("Failed to safely load recommendation model: %s", e)
            return []
    return []


def _haversine_m(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _recency_bonus(created_at: Optional[datetime], now: datetime) -> float:
    if not created_at:
        return 0.0
    ts = created_at if created_at.tzinfo else created_at.replace(tzinfo=timezone.utc)
    age_days = max(0.0, (now - ts).total_seconds() / 86400.0)
    if age_days <= 3:
        return 1.0
    if age_days <= 14:
        return 0.5
    if age_days <= 30:
        return 0.2
    return 0.0


def recommend_products_sql(
    db: Session,
    current_user,
    feed_seller_load_option,
    feed_deferred_columns,
    limit: int = 6,
):
    """Score active campus listings using saved items, saved searches, transactions, campus, and recency."""
    from app.models.notification import SavedSearch
    from app.models.product import Product, ProductStatus, SavedProduct
    from app.models.report import Block
    from app.models.transaction import Transaction
    from app.models.user import User

    safe_limit = max(1, min(limit, 24))
    query = (
        db.query(Product)
        .options(feed_seller_load_option, *feed_deferred_columns)
        .join(Product.seller)
        .filter(
            Product.status == ProductStatus.ACTIVE,
            User.is_blocked_flag.is_(False),
        )
    )
    if current_user is not None:
        blocked_by_me = select(Block.blocked_id).where(Block.blocker_id == current_user.id)
        blocked_me = select(Block.blocker_id).where(Block.blocked_id == current_user.id)
        query = (
            query.filter(Product.seller_id != current_user.id)
            .filter(Product.seller_id.not_in(blocked_by_me))
            .filter(Product.seller_id.not_in(blocked_me))
        )

    candidates = query.order_by(Product.created_at.desc()).limit(_CANDIDATE_POOL_SIZE).all()
    if not current_user or not candidates:
        return candidates[:safe_limit]

    cat_weights: dict[str, float] = {}
    tx_types: set[str] = set()
    keywords: list[str] = []
    saved_product_ids: set[int] = set()

    # Signal 1: Past deals (strongest intent)
    tx_cats = (
        db.query(Product.category)
        .join(Transaction, Transaction.product_id == Product.id)
        .filter((Transaction.buyer_id == current_user.id) | (Transaction.seller_id == current_user.id))
        .limit(_SIGNAL_LIMIT)
        .all()
    )
    for (cat,) in tx_cats:
        if cat:
            cat_weights[cat] = min(9.0, cat_weights.get(cat, 0.0) + 3.0)

    # Signal 2: Saved watchlist items
    saved_rows = (
        db.query(SavedProduct.product_id, Product.category)
        .join(Product, Product.id == SavedProduct.product_id)
        .filter(SavedProduct.user_id == current_user.id)
        .order_by(SavedProduct.created_at.desc())
        .limit(_SIGNAL_LIMIT)
        .all()
    )
    for pid, cat in saved_rows:
        saved_product_ids.add(pid)
        if cat:
            cat_weights[cat] = min(9.0, cat_weights.get(cat, 0.0) + 2.5)

    # Signal 3: Saved searches
    search_rows = (
        db.query(SavedSearch.category, SavedSearch.q, SavedSearch.transaction_type)
        .filter(SavedSearch.user_id == current_user.id)
        .order_by(SavedSearch.id.desc())
        .limit(20)
        .all()
    )
    for cat, q_str, tx_type in search_rows:
        if cat:
            cat_weights[cat] = min(9.0, cat_weights.get(cat, 0.0) + 2.0)
        if tx_type:
            tx_types.add(str(tx_type).upper())
        if q_str and isinstance(q_str, str):
            for tok in q_str.lower().split():
                if len(tok) >= 3 and len(keywords) < 20:
                    keywords.append(tok)

    user_college = (getattr(current_user, "college", None) or "").strip().lower()
    now = datetime.now(timezone.utc)

    scored = []
    for prod in candidates:
        score = _recency_bonus(prod.created_at, now)
        score += cat_weights.get(prod.category, 0.0)

        prod_tx = prod.transaction_type.value if hasattr(prod.transaction_type, "value") else str(prod.transaction_type)
        if prod_tx.upper() in tx_types:
            score += 1.0

        seller_college = ((prod.seller.college if prod.seller else None) or "").strip().lower()
        if user_college and seller_college and user_college == seller_college:
            score += 1.5

        if keywords:
            haystack = f"{prod.title or ''} {prod.description or ''}".lower()
            hits = sum(1 for kw in keywords if kw in haystack)
            score += min(3.0, hits * 1.2)

        # Slightly deprioritize already-bookmarked items so students discover new gear
        if prod.id in saved_product_ids:
            score -= 2.0

        ts = prod.created_at
        if ts is None:
            ts_key = 0.0
        else:
            ts_key = (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).timestamp()
        scored.append((score, ts_key, prod))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:safe_limit]]


def find_swap_suggestions(
    db: Session,
    source_product,
    current_user,
    feed_seller_load_option,
    feed_deferred_columns,
    limit: int = 6,
):
    """Find active EXCHANGE listings of comparable value/category/campus for barter swaps."""
    from app.models.product import Product, ProductStatus, TransactionType
    from app.models.report import Block
    from app.models.user import User

    safe_limit = max(1, min(limit, 12))
    query = (
        db.query(Product)
        .options(feed_seller_load_option, *feed_deferred_columns)
        .join(Product.seller)
        .filter(
            Product.status == ProductStatus.ACTIVE,
            Product.transaction_type == TransactionType.EXCHANGE,
            Product.id != source_product.id,
            Product.seller_id != source_product.seller_id,
            User.is_blocked_flag.is_(False),
        )
    )

    # Exclude users blocked with the source listing owner
    owner_blocked_by = select(Block.blocked_id).where(Block.blocker_id == source_product.seller_id)
    owner_blocked_me = select(Block.blocker_id).where(Block.blocked_id == source_product.seller_id)
    query = query.filter(Product.seller_id.not_in(owner_blocked_by)).filter(Product.seller_id.not_in(owner_blocked_me))

    if current_user is not None:
        viewer_blocked_by = select(Block.blocked_id).where(Block.blocker_id == current_user.id)
        viewer_blocked_me = select(Block.blocker_id).where(Block.blocked_id == current_user.id)
        query = (
            query.filter(Product.seller_id != current_user.id)
            .filter(Product.seller_id.not_in(viewer_blocked_by))
            .filter(Product.seller_id.not_in(viewer_blocked_me))
        )

    candidates = query.order_by(Product.created_at.desc()).limit(_CANDIDATE_POOL_SIZE).all()
    if not candidates:
        return []

    src_price = float(source_product.price) if source_product.price is not None and float(source_product.price) > 0 else None
    src_college = ((source_product.seller.college if source_product.seller else None) or "").strip().lower()
    src_cond_rank = _CONDITION_RANK.get((source_product.condition or "").strip().lower(), 2)
    src_lat = source_product.latitude
    src_lng = source_product.longitude
    now = datetime.now(timezone.utc)

    scored = []
    for cand in candidates:
        score = _recency_bonus(cand.created_at, now)

        # Comparable value tier (up to +3.0)
        cand_price = float(cand.price) if cand.price is not None and float(cand.price) > 0 else None
        if src_price is not None and cand_price is not None:
            ratio = min(src_price, cand_price) / max(src_price, cand_price)
            score += 3.0 * ratio
        else:
            score += 1.0

        # Category relevance
        if cand.category == source_product.category:
            score += 1.5

        # Same campus bonus
        cand_college = ((cand.seller.college if cand.seller else None) or "").strip().lower()
        if src_college and cand_college and src_college == cand_college:
            score += 1.5

        # Geographic proximity (up to +1.5 within 15 km)
        if src_lat is not None and src_lng is not None and cand.latitude is not None and cand.longitude is not None:
            dist_m = _haversine_m(src_lat, src_lng, cand.latitude, cand.longitude)
            score += 1.5 * max(0.0, min(1.0, 1.0 - dist_m / 15000.0))

        # Comparable/better condition
        cand_cond_rank = _CONDITION_RANK.get((cand.condition or "").strip().lower(), 2)
        if cand_cond_rank >= src_cond_rank:
            score += 0.5

        ts = cand.created_at
        ts_key = 0.0 if ts is None else (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).timestamp()
        scored.append((score, ts_key, cand))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:safe_limit]]
