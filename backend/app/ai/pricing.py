"""Step 7c: price suggestion & fair price range (₹).

Tiered lightweight approach (zero extra RAM / zero ML dependencies):
1. Completed deals median & spread when >= 5 completed transactions exist in the category.
2. Active similar listings in the same category, condition-adjusted when >= 3 priced listings exist.
3. Bounded AI vision estimate (price_min_inr / price_max_inr) from the existing single photo call.
"""
import math
import os
from statistics import median
from typing import Any, Optional

_model = None
MODEL_PATH = os.getenv("PRICE_MODEL_PATH", "models/price_xgb.json")

MIN_COMPLETED_DEALS = 5
MIN_ACTIVE_LISTINGS = 3
MAX_PRICE_INR = 1_000_000.0

CONDITION_MULTIPLIERS: dict[str, float] = {
    "Brand New": 1.00,
    "Like New": 0.85,
    "Good": 0.70,
    "Fair": 0.50,
}


def _load():
    global _model
    if _model is None and os.path.exists(MODEL_PATH):
        # pyrefly: ignore[missing-import]
        import xgboost as xgb
        _model = xgb.XGBRegressor()
        _model.load_model(MODEL_PATH)
    return _model


def _condition_factor(condition: Optional[str]) -> float:
    if not condition or not isinstance(condition, str):
        return CONDITION_MULTIPLIERS["Good"]
    low = condition.strip().lower()
    for label, factor in CONDITION_MULTIPLIERS.items():
        if label.lower() == low:
            return factor
    return CONDITION_MULTIPLIERS["Good"]


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def sanitize_ai_price_bound(value: Any) -> Optional[float]:
    """Validate an untrusted AI price estimate; reject booleans, NaN, Inf, negatives, and huge values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "").replace("₹", "").strip()
        if not cleaned:
            return None
        try:
            num = float(cleaned)
        except ValueError:
            return None
    elif isinstance(value, (int, float)):
        num = float(value)
    else:
        return None
    if not math.isfinite(num) or num <= 0 or num > MAX_PRICE_INR:
        return None
    return round(num, 2)


def _round_inr(value: float) -> int:
    if value >= 100:
        return int(round(value / 10.0) * 10)
    return max(1, int(round(value)))


def suggest_price(db, category: str, condition: str | None) -> float | None:
    """Backward-compatible single median price from completed deals (None if < 5 deals)."""
    if not category:
        return None
    from app.models.transaction import Transaction, TransactionState
    from app.models.product import Product

    rows = (
        db.query(Transaction.agreed_price)
        .join(Product, Product.id == Transaction.product_id)
        .filter(
            Product.category == category,
            Transaction.state == TransactionState.COMPLETED,
            Transaction.agreed_price.isnot(None),
            Transaction.agreed_price > 0,
        )
        .limit(200)
        .all()
    )
    prices = [float(r[0]) for r in rows if r[0] is not None and math.isfinite(float(r[0])) and float(r[0]) > 0]
    return round(median(prices), 2) if len(prices) >= MIN_COMPLETED_DEALS else None


def suggest_price_range(
    db,
    category: str,
    condition: Optional[str] = None,
    ai_min: Any = None,
    ai_max: Any = None,
) -> Optional[dict[str, Any]]:
    """Return a fair price range {min, max, suggested, source, sample_size} or None."""
    from app.models.product import Product, ProductStatus, TransactionType
    from app.models.transaction import Transaction, TransactionState
    from app.models.user import User

    clean_ai_min = sanitize_ai_price_bound(ai_min)
    clean_ai_max = sanitize_ai_price_bound(ai_max)
    if clean_ai_min is not None and clean_ai_max is not None and clean_ai_min > clean_ai_max:
        clean_ai_min, clean_ai_max = clean_ai_max, clean_ai_min

    if category:
        # 1. Completed transactions (strongest ground truth)
        completed_rows = (
            db.query(Transaction.agreed_price)
            .join(Product, Product.id == Transaction.product_id)
            .filter(
                Product.category == category,
                Transaction.state == TransactionState.COMPLETED,
                Transaction.agreed_price.isnot(None),
                Transaction.agreed_price > 0,
            )
            .limit(200)
            .all()
        )
        completed_prices = sorted(
            float(r[0]) for r in completed_rows if r[0] is not None and math.isfinite(float(r[0])) and float(r[0]) > 0
        )
        if len(completed_prices) >= MIN_COMPLETED_DEALS:
            med = median(completed_prices)
            p25 = _percentile(completed_prices, 0.25)
            p75 = _percentile(completed_prices, 0.75)
            low = min(p25, med * 0.85)
            high = max(p75, med * 1.15)
            return {
                "min": _round_inr(max(1.0, low)),
                "max": _round_inr(min(MAX_PRICE_INR, high)),
                "suggested": round(med, 2),
                "source": "completed_deals",
                "sample_size": len(completed_prices),
            }

        # 2. Active campus listings adjusted by condition factor
        target_factor = _condition_factor(condition)
        active_rows = (
            db.query(Product.price, Product.condition)
            .join(User, Product.seller_id == User.id)
            .filter(
                Product.category == category,
                Product.status == ProductStatus.ACTIVE,
                Product.transaction_type == TransactionType.BUY,
                Product.price.isnot(None),
                Product.price > 0,
                User.is_blocked_flag.is_(False),
            )
            .limit(200)
            .all()
        )
        adjusted: list[float] = []
        for raw_price, raw_cond in active_rows:
            if raw_price is None:
                continue
            price_val = float(raw_price)
            if not math.isfinite(price_val) or price_val <= 0 or price_val > MAX_PRICE_INR:
                continue
            src_factor = _condition_factor(raw_cond)
            scaled = (price_val / src_factor) * target_factor
            adjusted.append(min(MAX_PRICE_INR, max(1.0, scaled)))
        adjusted.sort()
        if len(adjusted) >= MIN_ACTIVE_LISTINGS:
            med = median(adjusted)
            p25 = _percentile(adjusted, 0.25)
            p75 = _percentile(adjusted, 0.75)
            low = min(p25, med * 0.85)
            high = max(p75, med * 1.15)
            return {
                "min": _round_inr(max(1.0, low)),
                "max": _round_inr(min(MAX_PRICE_INR, high)),
                "suggested": _round_inr(med),
                "source": "market_active",
                "sample_size": len(adjusted),
            }

    # 3. Validated AI vision estimate (zero extra calls)
    if clean_ai_min is not None or clean_ai_max is not None:
        if clean_ai_min is None:
            clean_ai_min = max(1.0, clean_ai_max * 0.75)
        elif clean_ai_max is None:
            clean_ai_max = min(MAX_PRICE_INR, clean_ai_min * 1.25)
        low_i = _round_inr(clean_ai_min)
        high_i = max(low_i, _round_inr(clean_ai_max))
        mid = _round_inr((low_i + high_i) / 2.0)
        return {
            "min": low_i,
            "max": high_i,
            "suggested": mid,
            "source": "ai_estimate",
            "sample_size": 0,
        }

    return None
