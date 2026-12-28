import logging
import os
import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, UploadFile, File
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.security import get_current_user, sanitize_text
from app.models.user import User
from app.ai import vision, description, pricing

router = APIRouter(prefix="/ai", tags=["ai"])
logger = logging.getLogger("productxchange.ai")

ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_IMAGE_MIMES = {"image/jpeg", "image/png", "image/webp"}
MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5 MB


def _validate_image_bytes(data: bytes, ext: str) -> bool:
    if not data or len(data) < 12:
        return False
    if ext in (".jpg", ".jpeg") and data.startswith(b"\xff\xd8\xff"):
        return True
    if ext == ".png" and data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if ext == ".webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    return False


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

    price = pricing.suggest_price(db, safe_attrs.get("category", ""), safe_attrs.get("condition")) if safe_attrs else None
    return {
        "attributes": safe_attrs,
        "title": safe_text.get("title"),
        "description": safe_text.get("description"),
        "suggested_price": price,
    }
