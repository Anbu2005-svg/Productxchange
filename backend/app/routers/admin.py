from typing import Optional, Any
import csv
import io
from fastapi import APIRouter, Depends, HTTPException, Response, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session
from sqlalchemy import func, or_

from app.core.database import get_db
from app.core.public_cache import invalidate_public_catalog_cache
from app.core.safety import detect_listing_safety_flag
from app.core.security import get_current_admin, sanitize_text
from app.models.user import User
from app.models.product import Product, ProductStatus
from app.models.transaction import Transaction
from app.models.report import Report

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(get_current_admin)])


@router.get("/stats")
def stats(db: Session = Depends(get_db)):
    return {
        "total_users": db.query(func.count(User.id)).scalar(),
        "verified_users": db.query(func.count(User.id)).filter(User.is_verified == True).scalar(),  # noqa: E712
        "active_listings": db.query(func.count(Product.id)).filter(Product.status == ProductStatus.ACTIVE).scalar(),
        "total_transactions": db.query(func.count(Transaction.id)).scalar(),
        "open_reports": db.query(func.count(Report.id)).filter(Report.resolved == False).scalar(),  # noqa: E712
    }


@router.get("/analytics/breakdown")
def analytics_breakdown(db: Session = Depends(get_db)):
    """Aggregate statistics for admin dashboard charts."""
    categories = (
        db.query(Product.category, func.count(Product.id))
        .filter(Product.status != ProductStatus.REMOVED)
        .group_by(Product.category)
        .all()
    )
    tx_states = (
        db.query(Transaction.state, func.count(Transaction.id))
        .group_by(Transaction.state)
        .all()
    )
    tx_types = (
        db.query(Product.transaction_type, func.count(Product.id))
        .filter(Product.status != ProductStatus.REMOVED)
        .group_by(Product.transaction_type)
        .all()
    )
    return {
        "categories": [{"category": c[0] or "Uncategorized", "count": c[1]} for c in categories],
        "transaction_states": [{"state": str(s[0].value if hasattr(s[0], "value") else s[0]), "count": s[1]} for s in tx_states],
        "transaction_types": [{"type": str(t[0].value if hasattr(t[0], "value") else t[0]), "count": t[1]} for t in tx_types],
    }


@router.get("/users")
def list_users(
    q: Optional[str] = None,
    blocked: Optional[bool] = None,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
):
    query = db.query(User)
    if q and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        safe_q = f"%{escaped}%"
        query = query.filter(or_(User.email.ilike(safe_q, escape="\\"), User.full_name.ilike(safe_q, escape="\\"), User.college.ilike(safe_q, escape="\\")))
    if blocked is not None:
        query = query.filter(User.is_blocked_flag == blocked)

    total = query.count()
    users = query.order_by(User.id.desc()).offset(skip).limit(min(limit, 100)).all()
    return {
        "total": total,
        "users": [
            {
                "id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "avatar_url": u.avatar_url,
                "college": u.college,
                "is_verified": u.is_verified,
                "is_admin": u.is_admin,
                "is_blocked_flag": u.is_blocked_flag,
                "avg_rating": u.avg_rating,
                "rating_count": u.rating_count,
                "created_at": str(u.created_at) if u.created_at else None,
            }
            for u in users
        ],
    }


@router.get("/reports")
def list_reports(
    resolved: bool = False,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
):
    return (
        db.query(Report)
        .filter(Report.resolved == resolved)
        .order_by(Report.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )


@router.post("/reports/{report_id}/resolve")
def resolve_report(report_id: int, admin_notes: str = "", db: Session = Depends(get_db)):
    report = db.query(Report).filter(Report.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")
    report.resolved = True
    report.admin_notes = sanitize_text(admin_notes[:2000]) if admin_notes else ""
    db.commit()
    return {"message": "Report resolved"}


@router.post("/users/{user_id}/suspend")
def suspend_user(user_id: int, current_admin: User = Depends(get_current_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.id == current_admin.id:
        raise HTTPException(status_code=400, detail="Cannot suspend your own admin account.")
    if user.is_admin:
        raise HTTPException(status_code=400, detail="Cannot suspend an administrator account.")
    user.is_blocked_flag = True
    user.session_version = (user.session_version or 0) + 1
    db.commit()
    invalidate_public_catalog_cache()
    return {"message": "User suspended"}


@router.post("/users/{user_id}/unsuspend")
def unsuspend_user(user_id: int, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.is_blocked_flag = False
    db.commit()
    invalidate_public_catalog_cache()
    return {"message": "User reinstated"}


@router.get("/flagged-listings")
def flagged_listings(
    limit: int = Query(default=100, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Advisory moderation queue scanning recent active listings with local safety heuristics (never auto-deletes)."""
    recent = (
        db.query(Product.id, Product.seller_id, Product.title, Product.description, Product.category, Product.created_at)
        .filter(Product.status == ProductStatus.ACTIVE)
        .order_by(Product.created_at.desc())
        .limit(limit)
        .all()
    )
    flagged = []
    for pid, seller_id, title, desc, category, created_at in recent:
        reason = detect_listing_safety_flag(title or "", desc or "")
        if reason:
            flagged.append({
                "id": pid,
                "seller_id": seller_id,
                "title": title,
                "category": category,
                "safety_reason": reason,
                "created_at": str(created_at) if created_at else None,
            })
    return {"flagged": flagged, "scanned_count": len(recent)}


@router.post("/listings/{product_id}/remove")
def remove_listing(product_id: int, db: Session = Depends(get_db)):
    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    product.status = ProductStatus.REMOVED
    db.commit()
    invalidate_public_catalog_cache()
    return {"message": "Listing removed"}


def _sanitize_csv_cell(val: Any) -> str:
    """Neutralize spreadsheet formula injection (CWE-1236) by escaping formula prefixes."""
    s = str(val) if val is not None else ""
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{s}"
    return s


@router.get("/export/{resource}")
def export_data(resource: str, db: Session = Depends(get_db)):
    """Export tabular datasets to streaming CSV to eliminate memory exhaustion / OOM risks."""
    if resource not in ("users", "products", "transactions", "reports"):
        raise HTTPException(status_code=400, detail="Invalid resource. Choose from: users, products, transactions, reports")

    def csv_generator():
        output = io.StringIO()
        writer = csv.writer(output)

        if resource == "users":
            writer.writerow(["ID", "Email", "Full Name", "College", "Verified", "Admin", "Suspended", "Rating", "Joined At"])
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)

            for u in db.query(User).order_by(User.id.asc()).yield_per(100):
                writer.writerow([
                    _sanitize_csv_cell(u.id),
                    _sanitize_csv_cell(u.email),
                    _sanitize_csv_cell(u.full_name or ""),
                    _sanitize_csv_cell(u.college or ""),
                    _sanitize_csv_cell(u.is_verified),
                    _sanitize_csv_cell(u.is_admin),
                    _sanitize_csv_cell(u.is_blocked_flag),
                    _sanitize_csv_cell(u.avg_rating),
                    _sanitize_csv_cell(str(u.created_at)),
                ])
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)

        elif resource == "products":
            writer.writerow(["ID", "Seller ID", "Title", "Category", "Type", "Price", "Condition", "Status", "Created At"])
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)

            for p in db.query(Product).order_by(Product.id.asc()).yield_per(100):
                writer.writerow([
                    _sanitize_csv_cell(p.id),
                    _sanitize_csv_cell(p.seller_id),
                    _sanitize_csv_cell(p.title),
                    _sanitize_csv_cell(p.category),
                    _sanitize_csv_cell(p.transaction_type.value if hasattr(p.transaction_type, "value") else str(p.transaction_type)),
                    _sanitize_csv_cell(p.price or 0),
                    _sanitize_csv_cell(p.condition or ""),
                    _sanitize_csv_cell(p.status.value if hasattr(p.status, "value") else str(p.status)),
                    _sanitize_csv_cell(str(p.created_at)),
                ])
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)

        elif resource == "transactions":
            writer.writerow(["ID", "Product ID", "Buyer ID", "Seller ID", "State", "Agreed Price", "Created At", "Updated At"])
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)

            for t in db.query(Transaction).order_by(Transaction.id.asc()).yield_per(100):
                writer.writerow([
                    _sanitize_csv_cell(t.id),
                    _sanitize_csv_cell(t.product_id),
                    _sanitize_csv_cell(t.buyer_id),
                    _sanitize_csv_cell(t.seller_id),
                    _sanitize_csv_cell(t.state.value if hasattr(t.state, "value") else str(t.state)),
                    _sanitize_csv_cell(t.agreed_price or ""),
                    _sanitize_csv_cell(str(t.created_at)),
                    _sanitize_csv_cell(str(t.updated_at)),
                ])
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)

        elif resource == "reports":
            writer.writerow(["ID", "Reporter ID", "Reported User ID", "Reported Product ID", "Reason", "Details", "Resolved", "Created At"])
            yield output.getvalue()
            output.seek(0)
            output.truncate(0)

            for r in db.query(Report).order_by(Report.id.asc()).yield_per(100):
                writer.writerow([
                    _sanitize_csv_cell(r.id),
                    _sanitize_csv_cell(r.reporter_id),
                    _sanitize_csv_cell(r.reported_user_id or ""),
                    _sanitize_csv_cell(r.reported_product_id or ""),
                    _sanitize_csv_cell(r.reason),
                    _sanitize_csv_cell(r.details or ""),
                    _sanitize_csv_cell(r.resolved),
                    _sanitize_csv_cell(str(r.created_at)),
                ])
                yield output.getvalue()
                output.seek(0)
                output.truncate(0)

    return StreamingResponse(
        csv_generator(),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename=productxchange_{resource}.csv"},
    )
