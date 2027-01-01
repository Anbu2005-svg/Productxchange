import logging
import os
import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.media import strip_image_metadata, validate_image_bytes
from app.core.safety import detect_listing_safety_flag
from app.core.security import get_current_user, sanitize_text
from app.models.user import User
from app.ai import vision, description, pricing, search

router = APIRouter(prefix="/ai", tags=["ai"])
logger = logging.getLogger("productxchange.ai")

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB


class ParseSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., min_length=1, max_length=200)


@router.post("/parse-search")
async def parse_search(
    payload: ParseSearchRequest,
    user: User = Depends(get_current_user),
):
    """Parse natural-language marketplace queries into validated, allowlisted Product filter parameters."""
    return await anyio.to_thread.run_sync(search.parse_natural_search, payload.query, True)


def _validate_image_bytes(data: bytes, ext: str) -> bool:
    return validate_image_bytes(data, ext)


@router.post("/suggest-listing")
async def suggest_listing(file: UploadFile = File(...), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """AI suggests; the student reviews/edits before publishing (nothing is saved here)."""
    filename = file.filename or "image.jpg"
    ext = os.path.splitext(filename)[1].lower()
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        raise HTTPException(status_code=400, detail="Only JPG, PNG, and WebP images are supported for AI suggestion.")

    if file.content_type and file.content_type.lower() not in ALLOWED_IMAGE_MIMES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid MIME type '{file.content_type}'. Allowed: image/jpeg, image/png, image/webp",
        )

    content = await file.read(MAX_IMAGE_SIZE + 1)
    if len(content) > MAX_IMAGE_SIZE:
        raise HTTPException(status_code=413, detail="File too large. Maximum size is 5 MB.")

    if not _validate_image_bytes(content, ext):
        raise HTTPException(status_code=400, detail="Corrupt or invalid image format.")
    # Strip EXIF GPS / camera metadata before sending images to external AI providers
    content = strip_image_metadata(content, ext)

    try:
        attrs = await anyio.to_thread.run_sync(vision.analyze_image, content)
    except httpx.HTTPStatusError as exc:
        logger.warning("AI vision upstream HTTP %s", exc.response.status_code)
        raise HTTPException(
            status_code=502,
            detail=f"AI image analysis failed (upstream HTTP {exc.response.status_code}). Check your AI API key/model or quota.",
        ) from exc
    except httpx.RequestError as exc:
        logger.warning("AI vision upstream request failed: %s", type(exc).__name__)
        raise HTTPException(
            status_code=502,
            detail="AI image analysis service could not be reached. Please try again.",
        ) from exc

    # Sanitize AI output to prevent XSS from malicious/compromised AI endpoints
    def _sanitize_dict(d: dict) -> dict:
        sanitized = {}
        for k, v in d.items():
            if isinstance(v, str):
                sanitized[k] = sanitize_text(v)
            elif isinstance(v, list):
                sanitized[k] = [sanitize_text(item) if isinstance(item, str) else item for item in v]
            else:
                sanitized[k] = v
        return sanitized

    safe_attrs = _sanitize_dict(attrs) if attrs else {}
    # Restore exact allowlisted category/condition strings so '&' isn't turned into '&amp;'
    # (prevents breaking pricing queries and frontend dropdown matching while staying XSS-safe).
    raw_category = (attrs.get("category") or "").strip() if isinstance(attrs, dict) and isinstance(attrs.get("category"), str) else ""
    matched_category = next((c for c in vision.CATEGORIES if c.lower() == raw_category.lower()), None)
    if matched_category:
        safe_attrs["category"] = matched_category

    raw_condition = (attrs.get("condition") or "").strip() if isinstance(attrs, dict) and isinstance(attrs.get("condition"), str) else ""
    matched_condition = next(
        (c for c in ("Brand New", "Like New", "Good", "Fair") if c.lower() == raw_condition.lower()),
        None,
    )
    if matched_condition:
        safe_attrs["condition"] = matched_condition

    # Condition / defect checklist (strictly bounded and XSS-sanitized)
    raw_notes = attrs.get("condition_notes") if isinstance(attrs, dict) else None
    condition_notes: list[str] = []
    if isinstance(raw_notes, list):
        for item in raw_notes:
            if isinstance(item, str) and item.strip():
                cleaned_note = sanitize_text(item.replace("\x00", "").strip()[:80])
                if cleaned_note:
                    condition_notes.append(cleaned_note)
            if len(condition_notes) >= 6:
                break
        safe_attrs["condition_notes"] = condition_notes

    # Keep only valid bounded AI price fields on attributes
    raw_ai_min = attrs.get("price_min_inr") if isinstance(attrs, dict) else None
    raw_ai_max = attrs.get("price_max_inr") if isinstance(attrs, dict) else None
    ai_min_clean = pricing.sanitize_ai_price_bound(raw_ai_min)
    ai_max_clean = pricing.sanitize_ai_price_bound(raw_ai_max)
    if ai_min_clean is not None:
        safe_attrs["price_min_inr"] = ai_min_clean
    else:
        safe_attrs.pop("price_min_inr", None)
    if ai_max_clean is not None:
        safe_attrs["price_max_inr"] = ai_max_clean
    else:
        safe_attrs.pop("price_max_inr", None)

    # Smart listing quality & safety flag (advisory only — never auto-deletes)
    raw_flag = (attrs.get("safety_flag") or "").strip().lower() if isinstance(attrs, dict) and isinstance(attrs.get("safety_flag"), str) else ""
    ai_reason = (
        sanitize_text(attrs.get("safety_reason", "").replace("\x00", "").strip()[:160])
        if isinstance(attrs, dict) and isinstance(attrs.get("safety_reason"), str)
        else ""
    )
    heuristic_reason = detect_listing_safety_flag(
        str(safe_attrs.get("title") or ""),
        str(safe_attrs.get("description") or ""),
        str(safe_attrs.get("product_type") or ""),
    )
    if raw_flag == "review" or heuristic_reason:
        safety_flag = "review"
        safety_reason = heuristic_reason or ai_reason or "Flagged for manual review against campus marketplace rules."
    else:
        safety_flag = "ok"
        safety_reason = None
    safe_attrs["safety_flag"] = safety_flag
    if safety_reason:
        safe_attrs["safety_reason"] = safety_reason
    else:
        safe_attrs.pop("safety_reason", None)

    vision_title = safe_attrs.get("title") or ""
    vision_desc = safe_attrs.get("description") or ""
    if vision_title and vision_desc:
        safe_text = {"title": vision_title, "description": vision_desc}
    else:
        try:
            text = await anyio.to_thread.run_sync(description.generate_listing_text, safe_attrs)
        except httpx.HTTPError as exc:
            logger.warning("AI description generation failed: %s", type(exc).__name__)
            text = {"title": vision_title, "description": vision_desc}
        safe_text = _sanitize_dict(text) if text else {}
        if vision_title and not safe_text.get("title"):
            safe_text["title"] = vision_title
        if vision_desc and not safe_text.get("description"):
            safe_text["description"] = vision_desc

    price_range = (
        pricing.suggest_price_range(
            db,
            safe_attrs.get("category", ""),
            safe_attrs.get("condition"),
            ai_min=ai_min_clean,
            ai_max=ai_max_clean,
        )
        if safe_attrs
        else None
    )
    price = (
        price_range["suggested"]
        if price_range
        else (pricing.suggest_price(db, safe_attrs.get("category", ""), safe_attrs.get("condition")) if safe_attrs else None)
    )
    return {
        "attributes": safe_attrs,
        "title": safe_text.get("title"),
        "description": safe_text.get("description"),
        "suggested_price": price,
        "suggested_price_range": price_range,
        "condition_notes": condition_notes,
        "safety_flag": safety_flag,
        "safety_reason": safety_reason,
    }
