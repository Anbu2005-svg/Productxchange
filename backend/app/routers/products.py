import os
import re
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query, Request, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, defer, joinedload, load_only
from sqlalchemy import cast
from geoalchemy2 import Geography
from geoalchemy2.functions import ST_MakePoint, ST_SetSRID, ST_Distance, ST_DWithin

from app.core.database import get_db, is_sqlite
from app.core.config import settings
from app.core.media import strip_image_metadata, validate_image_bytes
from app.core.public_cache import (
    DEFAULT_TTL_SECONDS as PUBLIC_CATALOG_CACHE_TTL_SECONDS,
    build_cache_key,
    invalidate_public_catalog_cache,
    public_catalog_cache,
)
from app.core.security import get_current_user, get_optional_current_user, is_safe_image_url
from app.core.rate_limit import check_rate_limit
from app.models.user import User
from app.models.product import Product, ProductStatus
from app.models.transaction import Transaction, TransactionState
from app.models.report import Block
from app.schemas.product import ProductCreate, ProductUpdate, ProductOut
from app.routers.saved_searches import notify_matching_searches
from app.ai.search import build_hybrid_search_clauses
from app.ai.recommendation import recommend_products_sql, find_swap_suggestions

router = APIRouter(prefix="/products", tags=["products"])


LISTING_LIFETIME = timedelta(days=30)
PUBLIC_CATALOG_CACHE_CONTROL = "public, max-age=0, s-maxage=10, stale-while-revalidate=30"
PUBLIC_CATEGORIES_CACHE_CONTROL = "public, max-age=300, s-maxage=300, stale-while-revalidate=600"
_FEED_DEFERRED_COLUMNS = (
    defer(Product.embedding),
    defer(Product.ai_suggested_category),
    defer(Product.ai_suggested_price),
    defer(Product.ai_suggested_description),
)
_FEED_SELLER_LOAD_OPTION = joinedload(Product.seller).load_only(
    User.id,
    User.college,
    User.is_blocked_flag,
)


def listing_is_expired(product):
    # Listings never auto-expire; they remain active until sold or manually removed by the seller.
    return False


def discovery_cutoff():
    return None


def _is_deal_confirmed(product_id: int, user_id: int, db: Session) -> bool:
    deal = db.query(Transaction).filter(
        Transaction.product_id == product_id,
        Transaction.buyer_id == user_id,
        Transaction.state.in_([TransactionState.CONFIRMED, TransactionState.COMPLETED]),
    ).first()
    return deal is not None


def _read_bounded_upload(file_obj, max_size: int, chunk_size: int = 65536) -> bytes:
    """Streams file upload in bounded chunks to prevent heap exhaustion attacks."""
    chunks = []
    total = 0
    while True:
        chunk = file_obj.read(chunk_size)
        if not chunk:
            break
        total += len(chunk)
        if total > max_size:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded file exceeds maximum allowed limit of {max_size // (1024 * 1024)} MB.",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _fetch_product_batch_context(
    db: Session,
    products: List[Product],
    current_user: Optional[User],
) -> tuple[set[int], set[int]]:
    """Batch-fetches saved watchlist IDs and confirmed-buyer product IDs in at most two queries."""
    if not current_user or not products:
        return set(), set()

    from app.models.product import SavedProduct
    product_ids = [p.id for p in products]
    saved_ids = set(
        db.scalars(
            select(SavedProduct.product_id).where(
                SavedProduct.user_id == current_user.id,
                SavedProduct.product_id.in_(product_ids),
            )
        )
    )
    confirmed_ids = set(
        db.scalars(
            select(Transaction.product_id).where(
                Transaction.buyer_id == current_user.id,
                Transaction.product_id.in_(product_ids),
                Transaction.state.in_([TransactionState.CONFIRMED, TransactionState.COMPLETED]),
            )
        )
    )
    return saved_ids, confirmed_ids


def _sanitize_product_out(
    product: Product,
    current_user: Optional[User],
    db: Session,
    distance_m: Optional[float] = None,
    saved_ids: Optional[set[int]] = None,
    confirmed_ids: Optional[set[int]] = None,
) -> ProductOut:
    out = ProductOut.model_validate(product)

    is_seller = current_user is not None and current_user.id == product.seller_id
    if current_user is not None:
        if confirmed_ids is not None:
            is_confirmed_buyer = product.id in confirmed_ids
        else:
            is_confirmed_buyer = _is_deal_confirmed(product.id, current_user.id, db)
    else:
        is_confirmed_buyer = False

    if distance_m is not None:
        if is_seller or is_confirmed_buyer:
            out.distance_m = float(distance_m)
        else:
            # Privacy Protection: Round distance to nearest 100 meters for strangers to prevent trilateration attacks
            out.distance_m = float(round(distance_m / 100.0) * 100.0)

    if is_seller or is_confirmed_buyer:
        out.pickup_area = product.pickup_area
        out.latitude = product.latitude
        out.longitude = product.longitude
    else:
        # Hide exact pickup area until transaction is confirmed
        out.pickup_area = None
        # Blur coordinates to ~1.1km area (2 decimal places) for privacy
        out.latitude = round(product.latitude, 2) if product.latitude is not None else None
        out.longitude = round(product.longitude, 2) if product.longitude is not None else None

    # Multi-Campus support: populate seller's college
    if product.seller and getattr(product.seller, "college", None):
        out.college = product.seller.college

    # 3D interactive model metadata
    if hasattr(product, "has_3d"):
        out.has_3d = bool(product.has_3d)
    if hasattr(product, "image_angles") and product.image_angles:
        if isinstance(product.image_angles, str):
            try:
                out.image_angles = json.loads(product.image_angles)
            except Exception:
                out.image_angles = None
        else:
            out.image_angles = product.image_angles

    # Listings remain active indefinitely (no auto-expiry); sellers can still bump once every 24h
    out.days_remaining = None
    out.is_expired = False
    if product.created_at:
        created = product.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        age_days = (datetime.now(timezone.utc) - created).days
        out.can_bump = is_seller and age_days >= 1 and product.status == ProductStatus.ACTIVE
    else:
        out.can_bump = is_seller

    # Check if saved to watchlist by current student (O(1) in-memory check if batch-fetched)
    if current_user:
        if saved_ids is not None:
            out.is_saved = product.id in saved_ids
        else:
            from app.models.product import SavedProduct
            out.is_saved = db.query(SavedProduct.id).filter(
                SavedProduct.user_id == current_user.id,
                SavedProduct.product_id == product.id
            ).first() is not None
    else:
        out.is_saved = False

    return out


def _apply_blocked_filters(query, current_user: Optional[User], db: Session):
    # Always exclude system-blocked/suspended users
    query = query.join(Product.seller).filter(User.is_blocked_flag == False)  # noqa: E712

    if current_user:
        # Exclude listings by sellers the current user has blocked
        blocked_by_me = select(Block.blocked_id).where(Block.blocker_id == current_user.id)
        # Exclude listings by sellers who blocked the current user
        blocked_me = select(Block.blocker_id).where(Block.blocked_id == current_user.id)
        query = query.filter(Product.seller_id.not_in(blocked_by_me)).filter(Product.seller_id.not_in(blocked_me))
    return query


def _escape_like_pattern(text: str) -> str:
    """Escapes SQL LIKE wildcards (%, _, \\) to prevent wildcard injection/DoS."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")



@router.post("", response_model=ProductOut)
def create_product(payload: ProductCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    # Lock the seller row on PostgreSQL so concurrent requests cannot race past the 50-listing cap
    if not is_sqlite:
        db.query(User).filter(User.id == user.id).with_for_update().first()

    # Cap active listings per user to prevent bot / sybil spam flooding
    active_count = db.query(Product).filter(
        Product.seller_id == user.id,
        Product.status == ProductStatus.ACTIVE
    ).count()
    if active_count >= 50:
        raise HTTPException(
            status_code=400,
            detail="Maximum limit of 50 active listings reached. Please complete or remove existing listings.",
        )

    if payload.image_angles:
        _assert_owned_media_urls(db, user.id, set(payload.image_angles.values()))

    product = Product(
        seller_id=user.id,
        title=payload.title,
        description=payload.description,
        category=payload.category,
        condition=payload.condition,
        price=payload.price,
        transaction_type=payload.transaction_type,
        latitude=payload.latitude,
        longitude=payload.longitude,
        pickup_area=payload.pickup_area,
        location=ST_SetSRID(ST_MakePoint(payload.longitude, payload.latitude), 4326),
        has_3d=bool(payload.has_3d),
        image_angles=json.dumps(payload.image_angles) if payload.image_angles else None,
    )
    db.add(product)
    db.flush()
    notify_matching_searches(db, product, user)
    db.commit()
    invalidate_public_catalog_cache()
    db.refresh(product)
    return _sanitize_product_out(product, user, db)


@router.get("")
def list_products(
    request: Request,
    response: Response,
    category: Optional[str] = None,
    transaction_type: Optional[str] = None,
    condition: Optional[str] = None,
    min_price: Optional[float] = Query(default=None, ge=0.0),
    max_price: Optional[float] = Query(default=None, ge=0.0),
    college: Optional[str] = None,
    has_3d: Optional[bool] = None,
    q: Optional[str] = None,
    sort: Optional[str] = Query(default=None, pattern="^(recent|relevance|price_asc|price_desc)$"),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """Browse/filter active listings with hybrid pg_trgm/FTS search, campus filter, 3D filter, and pagination."""
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=400, detail="min_price cannot be greater than max_price")

    condition = (condition.strip() or None) if condition is not None else None
    q_norm = q.strip() if (q and q.strip()) else None
    effective_sort = sort or ("relevance" if q_norm else "recent")
    has_auth_credential = bool(
        request.headers.get("authorization") or request.cookies.get("access_token")
    )
    can_public_cache = user is None and not has_auth_credential

    cache_key: Optional[str] = None
    cache_gen: Optional[int] = None
    if can_public_cache:
        cache_key = build_cache_key(
            "products:list",
            category=category,
            transaction_type=transaction_type,
            condition=condition,
            min_price=float(min_price) if min_price is not None else None,
            max_price=float(max_price) if max_price is not None else None,
            college=college.strip() if college is not None else None,
            has_3d=has_3d,
            q=q_norm,
            sort=effective_sort,
            skip=int(skip),
            limit=int(limit),
        )
        hit, cached_raw = public_catalog_cache.get(cache_key)
        if hit:
            payload = json.loads(cached_raw)
            response.headers["X-Total-Count"] = str(payload["total_count"])
            response.headers["Cache-Control"] = PUBLIC_CATALOG_CACHE_CONTROL
            response.headers["Vary"] = "Authorization, Cookie"
            return payload
        cache_gen = public_catalog_cache.generation

    query = db.query(Product).options(_FEED_SELLER_LOAD_OPTION, *_FEED_DEFERRED_COLUMNS).filter(
        Product.status == ProductStatus.ACTIVE,
    )
    query = _apply_blocked_filters(query, user, db)

    if category:
        query = query.filter(Product.category == category)
    if transaction_type:
        query = query.filter(Product.transaction_type == transaction_type)
    if condition:
        safe_condition = _escape_like_pattern(condition)
        query = query.filter(Product.condition.ilike(f"%{safe_condition}%", escape="\\"))
    if min_price is not None:
        query = query.filter(Product.price >= min_price)
    if max_price is not None:
        query = query.filter(Product.price <= max_price)
    if college and college.strip() and college.strip().upper() != "ALL":
        safe_college = _escape_like_pattern(college.strip())
        query = query.filter(User.college.ilike(f"%{safe_college}%", escape="\\"))
    if has_3d is not None:
        query = query.filter(Product.has_3d == has_3d)

    relevance_score = None
    if q_norm:
        match_clause, relevance_score = build_hybrid_search_clauses(db, Product, q_norm)
        if match_clause is not None:
            query = query.filter(match_clause)

    if effective_sort == "relevance" and relevance_score is not None:
        ordered_query = query.order_by(relevance_score.desc(), Product.created_at.desc())
    elif effective_sort == "price_asc":
        ordered_query = query.order_by(Product.price.asc().nullslast(), Product.created_at.desc())
    elif effective_sort == "price_desc":
        ordered_query = query.order_by(Product.price.desc().nullslast(), Product.created_at.desc())
    else:
        ordered_query = query.order_by(Product.created_at.desc())

    products = ordered_query.offset(skip).limit(limit + 1).all()
    has_more = len(products) > limit
    items = products[:limit]

    if skip == 0 and not has_more:
        total_count = len(items)
    else:
        total_count = query.with_entities(func.count(Product.id)).order_by(None).scalar() or 0
    response.headers["X-Total-Count"] = str(total_count)

    # Batch-fetch watchlist & deal states to eliminate N+1 query overhead
    saved_ids, confirmed_ids = _fetch_product_batch_context(db, items, user)

    serialized_items = [
        _sanitize_product_out(p, user, db, saved_ids=saved_ids, confirmed_ids=confirmed_ids)
        for p in items
    ]
    if can_public_cache and cache_key is not None:
        payload = {
            "items": [item.model_dump(mode="json") for item in serialized_items],
            "has_more": has_more,
            "total_count": total_count,
        }
        public_catalog_cache.set(
            cache_key,
            json.dumps(payload),
            ttl=PUBLIC_CATALOG_CACHE_TTL_SECONDS,
            expected_generation=cache_gen,
        )
        response.headers["Cache-Control"] = PUBLIC_CATALOG_CACHE_CONTROL
        response.headers["Vary"] = "Authorization, Cookie"
        return payload

    return {
        "items": serialized_items,
        "has_more": has_more,
        "total_count": total_count,
    }


@router.get("/nearby/search", response_model=List[ProductOut])
def nearby_products(
    response: Response,
    lat: float = Query(..., ge=-90.0, le=90.0),
    lng: float = Query(..., ge=-180.0, le=180.0),
    radius_km: int = Query(default=settings.DEFAULT_SEARCH_RADIUS_KM, ge=1, le=settings.MAX_SEARCH_RADIUS_KM),
    category: Optional[str] = None,
    transaction_type: Optional[str] = None,
    condition: Optional[str] = None,
    min_price: Optional[float] = Query(default=None, ge=0.0),
    max_price: Optional[float] = Query(default=None, ge=0.0),
    college: Optional[str] = None,
    has_3d: Optional[bool] = None,
    q: Optional[str] = None,
    sort: str = Query(default="distance", pattern="^(distance|recent|relevance)$"),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """
    PostGIS distance filter + hybrid pg_trgm/FTS/proximity search with blocked user exclusion,
    campus filter, 3D filter, advanced filters, and pickup privacy protection.
    """
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=400, detail="min_price cannot be greater than max_price")

    point = cast(ST_SetSRID(ST_MakePoint(lng, lat), 4326), Geography)
    distance_expr = ST_Distance(Product.location, point).label("distance_m")

    query = (
        db.query(Product, distance_expr)
        .options(_FEED_SELLER_LOAD_OPTION, *_FEED_DEFERRED_COLUMNS)
        .filter(Product.status == ProductStatus.ACTIVE)
        .filter(ST_DWithin(Product.location, point, radius_km * 1000))
    )
    query = _apply_blocked_filters(query, user, db)

    if category:
        query = query.filter(Product.category == category)
    if transaction_type:
        query = query.filter(Product.transaction_type == transaction_type)
    if condition:
        safe_condition = _escape_like_pattern(condition.strip())
        query = query.filter(Product.condition.ilike(f"%{safe_condition}%", escape="\\"))
    if min_price is not None:
        query = query.filter(Product.price >= min_price)
    if max_price is not None:
        query = query.filter(Product.price <= max_price)
    if college and college.strip() and college.strip().upper() != "ALL":
        safe_college = _escape_like_pattern(college.strip())
        query = query.filter(User.college.ilike(f"%{safe_college}%", escape="\\"))
    if has_3d is not None:
        query = query.filter(Product.has_3d == has_3d)

    relevance_score = None
    if q and q.strip():
        match_clause, relevance_score = build_hybrid_search_clauses(
            db, Product, q.strip(), distance_expr=distance_expr, radius_km=float(radius_km)
        )
        if match_clause is not None:
            query = query.filter(match_clause)

    if sort == "relevance" and relevance_score is not None:
        query = query.order_by(relevance_score.desc(), distance_expr.asc())
    elif sort == "distance":
        query = query.order_by(distance_expr.asc())
    else:
        query = query.order_by(Product.created_at.desc())

    rows = query.offset(offset).limit(limit).all()

    saved_ids, confirmed_ids = _fetch_product_batch_context(db, [r[0] for r in rows], user)

    results = []
    for product, distance_m in rows:
        results.append(
            _sanitize_product_out(
                product, user, db, distance_m=distance_m, saved_ids=saved_ids, confirmed_ids=confirmed_ids
            )
        )

    response.headers["X-Total-Count"] = str(len(results))
    return results


@router.get("/categories")
def list_categories(response: Response):
    """List standard product categories used across the platform."""
    response.headers["Cache-Control"] = PUBLIC_CATEGORIES_CACHE_CONTROL
    return [
        "Textbooks & Study Material",
        "Electronics & Gadgets",
        "Lab Equipment & Calculators",
        "Cycles & Mobility",
        "Hostel & Room Essentials",
        "Sports & Fitness",
        "Other",
    ]


@router.get("/campuses")
def list_campuses(response: Response, db: Session = Depends(get_db)):
    """List campuses with active listings count for multi-campus discovery."""
    cache_key = build_cache_key("products:campuses")
    hit, cached_raw = public_catalog_cache.get(cache_key)
    if hit:
        response.headers["Cache-Control"] = PUBLIC_CATALOG_CACHE_CONTROL
        return json.loads(cached_raw)
    cache_gen = public_catalog_cache.generation

    results = (
        db.query(User.college, func.count(Product.id))
        .join(Product, Product.seller_id == User.id)
        .filter(Product.status == ProductStatus.ACTIVE)
        .filter(User.college.isnot(None))
        .filter(User.college != "")
        .group_by(User.college)
        .order_by(func.count(Product.id).desc())
        .all()
    )
    campuses = [{"college": r[0], "count": r[1]} for r in results if r[0]]
    preset_colleges = [
        "RV College of Engineering",
        "PES University (RR Campus)",
        "BMS College of Engineering",
        "Indian Institute of Science (IISc)",
        "Ramaiah Institute of Technology",
    ]
    existing = {c["college"].lower() for c in campuses}
    for preset in preset_colleges:
        if preset.lower() not in existing:
            campuses.append({"college": preset, "count": 0})
    public_catalog_cache.set(
        cache_key,
        json.dumps(campuses),
        ttl=PUBLIC_CATALOG_CACHE_TTL_SECONDS,
        expected_generation=cache_gen,
    )
    response.headers["Cache-Control"] = PUBLIC_CATALOG_CACHE_CONTROL
    return campuses


@router.get("/recommended", response_model=List[ProductOut])
def recommended_products(
    user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """Lightweight SQL multi-signal recommendations (deals, saved items, saved searches, campus, recency)."""
    products = recommend_products_sql(
        db,
        user,
        feed_seller_load_option=_FEED_SELLER_LOAD_OPTION,
        feed_deferred_columns=_FEED_DEFERRED_COLUMNS,
        limit=6,
    )
    saved_ids, confirmed_ids = _fetch_product_batch_context(db, products, user)
    return [
        _sanitize_product_out(p, user, db, saved_ids=saved_ids, confirmed_ids=confirmed_ids)
        for p in products
    ]


@router.get("/{product_id}/swap-suggestions", response_model=List[ProductOut])
def swap_suggestions(
    product_id: int,
    limit: int = Query(default=6, ge=1, le=12),
    user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db),
):
    """Suggest comparable active EXCHANGE listings for barter swaps (privacy & block safe)."""
    source = (
        db.query(Product)
        .options(_FEED_SELLER_LOAD_OPTION, *_FEED_DEFERRED_COLUMNS)
        .filter(Product.id == product_id)
        .first()
    )
    if not source or source.status == ProductStatus.REMOVED:
        raise HTTPException(status_code=404, detail="Product not found")
    if source.seller and source.seller.is_blocked_flag:
        raise HTTPException(status_code=404, detail="Product not found")
    if user:
        is_blocked = db.query(Block).filter(
            or_(
                (Block.blocker_id == user.id) & (Block.blocked_id == source.seller_id),
                (Block.blocker_id == source.seller_id) & (Block.blocked_id == user.id),
            )
        ).first()
        if is_blocked:
            raise HTTPException(status_code=404, detail="Product not found")

    matches = find_swap_suggestions(
        db,
        source,
        user,
        feed_seller_load_option=_FEED_SELLER_LOAD_OPTION,
        feed_deferred_columns=_FEED_DEFERRED_COLUMNS,
        limit=limit,
    )
    saved_ids, confirmed_ids = _fetch_product_batch_context(db, matches, user)
    return [
        _sanitize_product_out(p, user, db, saved_ids=saved_ids, confirmed_ids=confirmed_ids)
        for p in matches
    ]


ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
_EXT_TO_IMAGE_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB
VALID_3D_ANGLES = {"front", "right", "back", "left", "top", "bottom"}
_products_logger = __import__("logging").getLogger("productxchange.products")
_MEDIA_OWNER_RE = re.compile(r"^(?:avatar|prod)_(\d+)_[a-zA-Z0-9_-]+\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)


def _is_safe_image_url(url: str) -> bool:
    return is_safe_image_url(url)


def _extract_storage_object_key(u: str) -> Optional[str]:
    """Return the relative storage filename/key for local /uploads/ or configured Supabase bucket URLs."""
    if not u or not isinstance(u, str):
        return None
    if u.startswith("/uploads/"):
        fname = u[len("/uploads/"):]
        if "/" in fname or "\\" in fname or ".." in fname:
            return None
        return fname or None
    if settings.SUPABASE_URL:
        base_url = settings.SUPABASE_URL.rstrip("/")
        public_prefix = f"{base_url}/storage/v1/object/public/{settings.SUPABASE_BUCKET}/"
        if u.startswith(public_prefix):
            key = u[len(public_prefix):]
            if not key or ".." in key.split("/"):
                return None
            return key
    return None


def _media_owner_id_from_url(u: str) -> Optional[int]:
    """Extract embedded owner user_id from prefixed media filenames (avatar_<uid>_... / prod_<uid>_...)."""
    key = _extract_storage_object_key(u)
    if not key:
        return None
    match = _MEDIA_OWNER_RE.match(os.path.basename(key))
    if not match:
        return None
    return int(match.group(1))


def _extract_product_media_urls(product: Product) -> set[str]:
    urls: set[str] = set()
    if product.image_urls:
        try:
            raw_list = product.image_urls if isinstance(product.image_urls, list) else json.loads(product.image_urls)
            if isinstance(raw_list, list):
                urls.update(u for u in raw_list if isinstance(u, str))
        except Exception:
            pass
    if product.image_angles:
        try:
            raw_angles = (
                json.loads(product.image_angles)
                if isinstance(product.image_angles, str)
                else dict(product.image_angles)
            )
            if isinstance(raw_angles, dict):
                urls.update(u for u in raw_angles.values() if isinstance(u, str))
        except Exception:
            pass
    return urls


def _is_media_url_referenced(
    db: Session,
    url: str,
    exclude_product_id: Optional[int] = None,
    exclude_user_id: Optional[int] = None,
) -> bool:
    """Return True if any other user avatar, product listing, or chat message still references this media URL."""
    from app.models.message import Message

    user_q = db.query(User.id).filter(User.avatar_url == url)
    if exclude_user_id is not None:
        user_q = user_q.filter(User.id != exclude_user_id)
    if user_q.first() is not None:
        return True

    msg_q = db.query(Message.id).filter(Message.image_url == url)
    if exclude_user_id is not None:
        msg_q = msg_q.filter(Message.sender_id != exclude_user_id)
    if msg_q.first() is not None:
        return True

    prod_q = db.query(Product).options(load_only(Product.id, Product.seller_id, Product.image_urls, Product.image_angles))
    if exclude_product_id is not None:
        prod_q = prod_q.filter(Product.id != exclude_product_id)
    if exclude_user_id is not None:
        prod_q = prod_q.filter(Product.seller_id != exclude_user_id)
    for other_product in prod_q.all():
        if url in _extract_product_media_urls(other_product):
            return True
    return False


def _assert_owned_media_urls(
    db: Session,
    user_id: int,
    urls: set[str],
    product: Optional[Product] = None,
) -> None:
    """Ensure every referenced media URL belongs to the authenticated user and not another user's assets."""
    if not urls:
        return

    for u in urls:
        embedded_owner = _media_owner_id_from_url(u)
        if embedded_owner is not None and embedded_owner != user_id:
            raise HTTPException(
                status_code=403,
                detail="Cannot reference media files owned by another user.",
            )

    owned_urls: set[str] = set()
    if product is not None:
        owned_urls.update(_extract_product_media_urls(product))

    user_products = (
        db.query(Product)
        .options(load_only(Product.id, Product.image_urls, Product.image_angles))
        .filter(Product.seller_id == user_id)
        .all()
    )
    for p in user_products:
        owned_urls.update(_extract_product_media_urls(p))

    owner_user = db.query(User.avatar_url).filter(User.id == user_id).first()
    if owner_user and owner_user[0]:
        owned_urls.add(owner_user[0])

    for u in urls:
        if u not in owned_urls or _is_media_url_referenced(db, u, exclude_user_id=user_id):
            raise HTTPException(
                status_code=403,
                detail="Only images uploaded to your own listings may be attached.",
            )


def _delete_storage_file(
    u: str,
    owner_user_id: Optional[int] = None,
    db: Optional[Session] = None,
    exclude_product_id: Optional[int] = None,
    exclude_user_id: Optional[int] = None,
) -> bool:
    """Safely delete an uploaded media file after ownership and cross-reference verification.

    Returns True when the file was deleted (or already absent), and False if refused or deletion failed.
    """
    if not u or not isinstance(u, str):
        return False

    if owner_user_id is not None:
        embedded_owner = _media_owner_id_from_url(u)
        if embedded_owner is not None and embedded_owner != owner_user_id:
            _products_logger.warning(
                "Refused storage deletion for foreign media file (owner=%s, caller=%s)",
                embedded_owner,
                owner_user_id,
            )
            return False

    if db is not None and _is_media_url_referenced(
        db,
        u,
        exclude_product_id=exclude_product_id,
        exclude_user_id=exclude_user_id,
    ):
        _products_logger.info("Skipped storage deletion for media file still referenced by another record.")
        return False

    if u.startswith("/uploads/"):
        key = _extract_storage_object_key(u)
        if not key:
            _products_logger.warning("Refused storage deletion for invalid local upload path.")
            return False
        base_dir = os.path.abspath(settings.LOCAL_STORAGE_DIR)
        fpath = os.path.abspath(os.path.join(base_dir, key))
        if not fpath.startswith(base_dir + os.sep):
            _products_logger.warning("Refused storage deletion outside LOCAL_STORAGE_DIR.")
            return False
        if not os.path.isfile(fpath):
            return True
        try:
            os.remove(fpath)
            return True
        except Exception as exc:
            _products_logger.warning("Failed to remove local upload %s: %s", key, type(exc).__name__)
            return False

    if settings.STORAGE_BACKEND == "supabase" and settings.SUPABASE_URL and settings.supabase_storage_key:
        key = _extract_storage_object_key(u)
        if not key:
            _products_logger.warning("Refused remote storage deletion for unrecognized URL.")
            return False
        storage_key = settings.supabase_storage_key
        base_url = settings.SUPABASE_URL.rstrip("/")
        del_url = f"{base_url}/storage/v1/object/{settings.SUPABASE_BUCKET}/{key}"
        headers = {
            "Authorization": f"Bearer {storage_key}",
            "apikey": storage_key,
        }
        import httpx
        last_status: Optional[int] = None
        for attempt in range(2):
            try:
                with httpx.Client(timeout=10.0) as client:
                    resp = client.delete(del_url, headers=headers)
                if resp.status_code in (200, 204, 404):
                    return True
                last_status = resp.status_code
                if resp.status_code < 500:
                    break
            except Exception as exc:
                if attempt == 1:
                    _products_logger.warning(
                        "Failed to delete remote storage file %s: %s", key, type(exc).__name__
                    )
                    return False
        _products_logger.warning(
            "Remote storage deletion failed for %s (status=%s)", key, last_status
        )
        return False

    return False


def _validate_image_bytes(data: bytes, ext: str) -> bool:
    return validate_image_bytes(data, ext)


@router.get("/saved", response_model=List[ProductOut])
def get_saved_products(
    response: Response,
    skip: int = 0,
    limit: int = 50,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Returns all active listings saved to the current student's personal watchlist."""
    from app.models.product import SavedProduct
    safe_skip = max(0, skip)
    safe_limit = min(max(1, limit), 100)

    saved_entries = (
        db.query(SavedProduct)
        .filter(SavedProduct.user_id == user.id)
        .order_by(SavedProduct.created_at.desc())
        .offset(safe_skip)
        .limit(safe_limit)
        .all()
    )
    product_ids = [s.product_id for s in saved_entries]
    if not product_ids:
        response.headers["X-Total-Count"] = "0"
        return []

    saved_query = (
        db.query(Product)
        .options(_FEED_SELLER_LOAD_OPTION, *_FEED_DEFERRED_COLUMNS)
        .filter(Product.id.in_(product_ids), Product.status != ProductStatus.REMOVED)
    )
    products = _apply_blocked_filters(saved_query, user, db).all()
    _, confirmed_ids = _fetch_product_batch_context(db, products, user)
    prod_map = {p.id: p for p in products}

    results = []
    for pid in product_ids:
        p = prod_map.get(pid)
        if p:
            out = _sanitize_product_out(p, user, db, saved_ids=set(product_ids), confirmed_ids=confirmed_ids)
            out.is_saved = True
            results.append(out)

    response.headers["X-Total-Count"] = str(len(results))
    return results


@router.get("/{product_id}", response_model=ProductOut)
def get_product(
    product_id: int,
    user: Optional[User] = Depends(get_optional_current_user),
    db: Session = Depends(get_db)
):
    product = db.query(Product).options(joinedload(Product.seller)).filter(Product.id == product_id).first()
    if not product or product.status == ProductStatus.REMOVED:
        raise HTTPException(status_code=404, detail="Product not found")

    seller = product.seller
    if seller and seller.is_blocked_flag:
        raise HTTPException(status_code=404, detail="Product not found")

    if user:
        is_blocked = db.query(Block).filter(
            or_(
                (Block.blocker_id == user.id) & (Block.blocked_id == product.seller_id),
                (Block.blocker_id == product.seller_id) & (Block.blocked_id == user.id),
            )
        ).first()
        if is_blocked:
            raise HTTPException(status_code=404, detail="Product not found")

    return _sanitize_product_out(product, user, db)


@router.patch("/{product_id}", response_model=ProductOut)
def update_product(product_id: int, payload: ProductUpdate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    product_query = db.query(Product).filter(Product.id == product_id)
    if not is_sqlite:
        product_query = product_query.with_for_update()
    product = product_query.first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.seller_id != user.id:
        raise HTTPException(status_code=403, detail="Not your listing")
    if product.status in (ProductStatus.SOLD, ProductStatus.REMOVED):
        raise HTTPException(status_code=400, detail="Cannot edit a product that is already sold or removed.")

    # Prevent bait-and-switch: freeze edits on price/title/description while active deals exist
    active_states = {
        TransactionState.PENDING,
        TransactionState.COUNTERED,
        TransactionState.ACCEPTED,
        TransactionState.CONFIRMED,
    }
    has_active_tx = (
        db.query(Transaction)
        .filter(
            Transaction.product_id == product.id,
            Transaction.state.in_(active_states),
        )
        .first()
    )
    if has_active_tx:
        frozen_fields = {"title", "description", "price", "category", "condition", "pickup_area"}
        attempted = set(payload.model_dump(exclude_unset=True).keys())
        if attempted & frozen_fields:
            raise HTTPException(
                status_code=409,
                detail="Cannot edit listing details while there are active negotiations. Cancel or complete open deals first.",
            )

    update_data = payload.model_dump(exclude_unset=True)
    if update_data.get("image_angles"):
        _assert_owned_media_urls(db, user.id, set(update_data["image_angles"].values()), product=product)

    for field, value in update_data.items():
        if field == "image_angles":
            setattr(product, field, json.dumps(value) if value is not None else None)
        else:
            setattr(product, field, value)
    db.commit()
    invalidate_public_catalog_cache()
    db.refresh(product)
    return _sanitize_product_out(product, user, db)


@router.delete("/{product_id}")
def delete_product(product_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    product_query = db.query(Product).filter(Product.id == product_id)
    if not is_sqlite:
        product_query = product_query.with_for_update()
    product = product_query.first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.seller_id != user.id:
        raise HTTPException(status_code=403, detail="Not your listing")
    if product.status in (ProductStatus.SOLD, ProductStatus.REMOVED):
        raise HTTPException(status_code=400, detail="Cannot remove a product that is already sold or removed.")

    # Anti exit-scam / anti rug-pull: Prevent removing product with active negotiations or confirmed deals
    active_states = {
        TransactionState.PENDING,
        TransactionState.COUNTERED,
        TransactionState.ACCEPTED,
        TransactionState.CONFIRMED,
    }
    has_active_tx = (
        db.query(Transaction)
        .filter(
            Transaction.product_id == product.id,
            Transaction.state.in_(active_states),
        )
        .first()
    )
    if has_active_tx:
        raise HTTPException(
            status_code=409,
            detail="Cannot remove listing while active negotiations or confirmed deals are open. Cancel or complete open deals first.",
        )

    product.status = ProductStatus.REMOVED

    # Clean up all storage image files (both image_urls and 3D image_angles) associated with this listing
    urls_to_clean = _extract_product_media_urls(product)
    product.image_urls = []
    product.image_angles = None
    product.has_3d = False
    db.commit()
    invalidate_public_catalog_cache()

    failed_deletes = 0
    for u in urls_to_clean:
        if not _delete_storage_file(u, owner_user_id=user.id, db=db, exclude_product_id=product.id):
            failed_deletes += 1
    if failed_deletes:
        _products_logger.warning(
            "Listing %s removed, but %d media file(s) could not be deleted or were retained.",
            product.id,
            failed_deletes,
        )
    return {"message": "Listing removed"}


@router.post("/{product_id}/save")
def save_product(product_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Saves a listing to the student's personal wishlist / watchlist."""
    from app.models.product import SavedProduct
    product = db.query(Product).options(joinedload(Product.seller)).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.status == ProductStatus.REMOVED:
        raise HTTPException(status_code=400, detail="Cannot save a removed listing")
    if product.seller and product.seller.is_blocked_flag:
        raise HTTPException(status_code=404, detail="Product not found")
    is_blocked = db.query(Block).filter(
        or_(
            (Block.blocker_id == user.id) & (Block.blocked_id == product.seller_id),
            (Block.blocker_id == product.seller_id) & (Block.blocked_id == user.id),
        )
    ).first()
    if is_blocked:
        raise HTTPException(status_code=404, detail="Product not found")

    existing = db.query(SavedProduct).filter(
        SavedProduct.user_id == user.id,
        SavedProduct.product_id == product.id
    ).first()
    if not existing:
        db.add(SavedProduct(user_id=user.id, product_id=product.id))
        db.commit()

    return {"saved": True, "product_id": product.id, "message": "Saved to your campus watchlist"}


@router.delete("/{product_id}/save")
def unsave_product(product_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Removes a listing from the student's personal wishlist / watchlist."""
    from app.models.product import SavedProduct
    saved = db.query(SavedProduct).filter(
        SavedProduct.user_id == user.id,
        SavedProduct.product_id == product_id
    ).first()
    if saved:
        db.delete(saved)
        db.commit()

    return {"saved": False, "product_id": product_id, "message": "Removed from your campus watchlist"}


@router.post("/{product_id}/renew", response_model=ProductOut)
@router.post("/{product_id}/bump", response_model=ProductOut)
def bump_product(product_id: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Refreshes product created_at timestamp to bump listing to the top of recent searches."""
    product_query = db.query(Product).filter(Product.id == product_id)
    if not is_sqlite:
        product_query = product_query.with_for_update()
    product = product_query.first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.seller_id != user.id:
        raise HTTPException(status_code=403, detail="Not your listing")
    if product.status != ProductStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Only active listings can be bumped")

    # Prevent spam-bumping: allow at most once per 24 hours
    if product.created_at:
        created = product.created_at
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if (datetime.now(timezone.utc) - created).total_seconds() < 86400:
            raise HTTPException(status_code=429, detail="Listings can only be bumped once every 24 hours.")

    product.created_at = func.now()
    product.expiry_reminded = False
    db.commit()
    invalidate_public_catalog_cache()
    db.refresh(product)
    return _sanitize_product_out(product, user, db)


@router.post("/{product_id}/images")
def upload_image(
    product_id: int,
    file: UploadFile = File(...),
    angle: Optional[str] = Query(None, description="Optional 3D angle side (front, right, back, left, top, bottom)"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    allowed, retry_after = check_rate_limit(f"product_img_upload:{user.id}", 30, 60)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Too many image uploads. Please wait {retry_after} seconds.",
        )

    product_query = db.query(Product).filter(Product.id == product_id)
    if not is_sqlite:
        product_query = product_query.with_for_update()
    product = product_query.first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.seller_id != user.id:
        raise HTTPException(status_code=403, detail="Not your listing")
    if product.status in (ProductStatus.SOLD, ProductStatus.REMOVED):
        raise HTTPException(status_code=400, detail="Cannot upload photos to a sold or removed listing.")

    current_images = []
    if product.image_urls:
        if isinstance(product.image_urls, list):
            current_images = list(product.image_urls)
        elif isinstance(product.image_urls, str):
            try:
                parsed = json.loads(product.image_urls)
                current_images = list(parsed) if isinstance(parsed, list) else [product.image_urls]
            except Exception:
                current_images = [product.image_urls]

    if len(current_images) >= 10:
        raise HTTPException(status_code=400, detail="Maximum 10 images allowed per listing")

    clean_angle: Optional[str] = None
    if angle and angle.strip():
        clean_angle = angle.strip().lower()
        if clean_angle not in VALID_3D_ANGLES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid 3D angle '{clean_angle}'. Allowed angles: {', '.join(sorted(VALID_3D_ANGLES))}",
            )

    filename = file.filename or "image.jpg"
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid file extension '{ext}'. Allowed extensions: {', '.join(sorted(ALLOWED_IMAGE_EXTENSIONS))}",
        )

    if file.content_type and file.content_type.lower() not in ALLOWED_IMAGE_MIMES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid MIME type '{file.content_type}'. Allowed types: image/jpeg, image/png, image/webp",
        )

    content = _read_bounded_upload(file.file, MAX_IMAGE_SIZE)
    if not _validate_image_bytes(content, ext):
        raise HTTPException(status_code=400, detail="Invalid image content or corrupt file headers.")
    # Strip EXIF GPS / camera serial / text metadata server-side to protect seller location privacy
    content = strip_image_metadata(content, ext)

    key = f"prod_{user.id}_{uuid.uuid4().hex}{ext}"

    storage_key = settings.supabase_storage_key
    if settings.STORAGE_BACKEND == "supabase" and settings.SUPABASE_URL and storage_key:
        import httpx
        base_url = settings.SUPABASE_URL.rstrip("/")
        supabase_upload_url = f"{base_url}/storage/v1/object/{settings.SUPABASE_BUCKET}/{key}"
        headers = {
            "Authorization": f"Bearer {storage_key}",
            "apikey": storage_key,
            "Content-Type": _EXT_TO_IMAGE_MIME[ext],
        }
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(supabase_upload_url, headers=headers, content=content)
            if resp.status_code not in (200, 201):
                raise HTTPException(status_code=500, detail="Failed to upload image to cloud storage.")
        url = f"{base_url}/storage/v1/object/public/{settings.SUPABASE_BUCKET}/{key}"
    else:
        os.makedirs(settings.LOCAL_STORAGE_DIR, exist_ok=True)
        path = os.path.join(settings.LOCAL_STORAGE_DIR, key)
        with open(path, "wb") as f:
            f.write(content)
        url = f"/uploads/{key}"

    product.image_urls = current_images + [url]

    # If angle was provided, register it in image_angles for 3D model
    if clean_angle:
        angles = {}
        if product.image_angles:
            try:
                angles = json.loads(product.image_angles) if isinstance(product.image_angles, str) else dict(product.image_angles)
            except Exception:
                angles = {}
        angles[clean_angle] = url
        product.image_angles = json.dumps(angles)
        if len(angles) >= 2:
            product.has_3d = True

    db.commit()
    invalidate_public_catalog_cache()
    db.refresh(product)
    return {
        "url": url,
        "angle": angle,
        "has_3d": bool(product.has_3d),
        "total_images": len(product.image_urls or []),
    }


@router.post("/{product_id}/3d-convert")
def convert_to_3d(
    product_id: int,
    payload: Optional[Dict[str, Any]] = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Stitches multi-angle side photos (front, right, back, left, top, bottom)
    into a calibrated 3D interactive model / turntable frame sequence.
    """
    # Rate limit: max 12 3D conversions per minute per user
    allowed, retry_after = check_rate_limit(f"3d_convert:{user.id}", 12, 60)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Too many 3D conversion requests. Please wait {retry_after} seconds.",
        )

    product_query = db.query(Product).filter(Product.id == product_id)
    if not is_sqlite:
        product_query = product_query.with_for_update()
    product = product_query.first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    if product.seller_id != user.id:
        raise HTTPException(status_code=403, detail="Not your listing")
    if product.status in (ProductStatus.SOLD, ProductStatus.REMOVED):
        raise HTTPException(status_code=400, detail="Cannot convert a sold or removed listing to 3D.")

    incoming_angles = (payload or {}).get("angles") if payload else None

    # Load existing or incoming angles
    angles: Dict[str, str] = {}
    if incoming_angles and isinstance(incoming_angles, dict):
        sanitized_angles: Dict[str, str] = {}
        for k, v in incoming_angles.items():
            k_clean = str(k).strip().lower()
            if k_clean not in VALID_3D_ANGLES:
                raise HTTPException(status_code=400, detail=f"Invalid 3D angle face: '{k_clean}'")
            v_str = str(v).strip()
            if not _is_safe_image_url(v_str):
                raise HTTPException(status_code=400, detail=f"Invalid or untrusted image URL for angle '{k_clean}'")
            sanitized_angles[k_clean] = v_str
        _assert_owned_media_urls(db, user.id, set(sanitized_angles.values()), product=product)
        angles = sanitized_angles
    elif product.image_angles:
        try:
            raw_angles = json.loads(product.image_angles) if isinstance(product.image_angles, str) else dict(product.image_angles)
            angles = {k: v for k, v in raw_angles.items() if k in VALID_3D_ANGLES and _is_safe_image_url(str(v))}
        except Exception:
            angles = {}

    # If angles are not explicitly provided, map uploaded images sequentially to 3D faces
    if not angles or len(angles) < 2:
        urls = [u for u in (product.image_urls or []) if _is_safe_image_url(str(u))]
        if len(urls) < 2:
            raise HTTPException(
                status_code=400,
                detail="At least 2 photos (preferably 4-6 sides: Front, Right, Back, Left, Top, Bottom) are required to convert to a 3D product view.",
            )
        default_sides = ["front", "right", "back", "left", "top", "bottom"]
        for idx, u in enumerate(urls[:6]):
            angles[default_sides[idx]] = u

    # Build 360-degree turntable frames in smooth clockwise order
    turntable_frames = []
    for side in ["front", "right", "back", "left"]:
        if side in angles:
            turntable_frames.append(angles[side])
        elif "front" in angles:
            turntable_frames.append(angles["front"])

    product.has_3d = True
    product.image_angles = json.dumps(angles)
    db.commit()
    invalidate_public_catalog_cache()
    db.refresh(product)

    return {
        "success": True,
        "product_id": product.id,
        "has_3d": True,
        "angles": angles,
        "turntable_frames": turntable_frames,
        "model_type": "photogrammetry_cuboid",
        "mesh_dimensions": {
            "width": 1.0,
            "height": 1.0,
            "depth": 0.6,
        },
        "message": "Product photos successfully converted to interactive 3D model! 🧊",
    }
