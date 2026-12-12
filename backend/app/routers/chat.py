import asyncio
from typing import Optional
import json
import time
from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, Query, status
from sqlalchemy import or_, and_
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.config import settings
from app.core.security import get_current_user, decode_session, is_safe_image_url
from app.core.rate_limit import rate_limit_dependency
from app.core.websocket import manager
from app.models.user import User
from app.models.message import Conversation, Message
from app.models.report import Block
from app.schemas.transaction import MessageCreate

router = APIRouter(prefix="/chat", tags=["chat"])


def _blocked_between(db: Session, a: int, b: int) -> bool:
    return db.query(Block).filter(
        or_(
            and_(Block.blocker_id == a, Block.blocked_id == b),
            and_(Block.blocker_id == b, Block.blocked_id == a),
        )
    ).first() is not None


@router.post("/conversations/start")
def start_conversation(other_user_id: int, product_id: Optional[int] = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if other_user_id == user.id:
        raise HTTPException(status_code=400, detail="Cannot start a conversation with yourself")

    other_user = db.query(User).filter(User.id == other_user_id).first()
    if not other_user or other_user.is_blocked_flag:
        raise HTTPException(status_code=404, detail="User not found")

    if _blocked_between(db, user.id, other_user_id):
        raise HTTPException(status_code=403, detail="Cannot message this user")

    if product_id is not None:
        from app.models.product import Product, ProductStatus
        prod = db.query(Product).filter(Product.id == product_id).first()
        if not prod:
            raise HTTPException(status_code=404, detail="Product not found")
        if prod.status == ProductStatus.REMOVED:
            raise HTTPException(status_code=400, detail="Cannot initiate conversation on a removed listing")
        if user.id != prod.seller_id and other_user_id != prod.seller_id:
            raise HTTPException(status_code=400, detail="One of the conversation participants must be the listing owner")

    existing = db.query(Conversation).filter(
        or_(
            and_(Conversation.user_a_id == user.id, Conversation.user_b_id == other_user_id),
            and_(Conversation.user_a_id == other_user_id, Conversation.user_b_id == user.id),
        ),
        Conversation.product_id == product_id,
    ).first()
    if existing:
        return {"conversation_id": existing.id}

    convo = Conversation(product_id=product_id, user_a_id=user.id, user_b_id=other_user_id)
    db.add(convo)
    db.commit()
    db.refresh(convo)
    return {"conversation_id": convo.id}


@router.get("/conversations")
def list_conversations(
    skip: int = 0,
    limit: int = 50,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    safe_skip = max(0, skip)
    safe_limit = min(max(1, limit), 100)
    return (
        db.query(Conversation)
        .filter(or_(Conversation.user_a_id == user.id, Conversation.user_b_id == user.id))
        .order_by(Conversation.created_at.desc())
        .offset(safe_skip)
        .limit(safe_limit)
        .all()
    )


@router.get("/unread-count")
def get_unread_count(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Returns total count of unread messages across all user conversations in a single indexed JOIN query."""
    from sqlalchemy import func
    unread = (
        db.query(func.count(Message.id))
        .join(Conversation, Message.conversation_id == Conversation.id)
        .filter(
            or_(Conversation.user_a_id == user.id, Conversation.user_b_id == user.id),
            Message.sender_id != user.id,
            Message.read == False,  # noqa: E712
        )
        .scalar()
    ) or 0
    return {"unread_count": unread}


@router.get("/conversations/{conversation_id}")
def get_conversation_details(
    conversation_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    convo = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not convo or user.id not in (convo.user_a_id, convo.user_b_id):
        raise HTTPException(status_code=403, detail="Not part of this conversation")
    
    other_id = convo.user_b_id if user.id == convo.user_a_id else convo.user_a_id
    other_user = db.query(User).filter(User.id == other_id).first()
    return {
        "id": convo.id,
        "product_id": convo.product_id,
        "user_a_id": convo.user_a_id,
        "user_b_id": convo.user_b_id,
        "other_user_name": other_user.full_name if other_user else None,
        "other_user_avatar": other_user.avatar_url if other_user else None,
        "other_user_college": other_user.college if other_user else None,
    }


@router.get(
    "/conversations/{conversation_id}/messages",
    dependencies=[Depends(rate_limit_dependency(max_requests=60, window_seconds=60))],
)
def get_messages(
    conversation_id: int,
    skip: int = 0,
    limit: int = 100,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    convo = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not convo or user.id not in (convo.user_a_id, convo.user_b_id):
        raise HTTPException(status_code=403, detail="Not part of this conversation")

    # Mark all incoming messages in this conversation as read
    db.query(Message).filter(
        Message.conversation_id == conversation_id,
        Message.sender_id != user.id,
        Message.read == False,  # noqa: E712
    ).update({"read": True}, synchronize_session=False)
    db.commit()

    safe_skip = max(0, skip)
    safe_limit = min(max(1, limit), 200)
    return (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
        .offset(safe_skip)
        .limit(safe_limit)
        .all()
    )


@router.post("/conversations/{conversation_id}/messages")
async def send_message(conversation_id: int, payload: MessageCreate, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    convo = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not convo or user.id not in (convo.user_a_id, convo.user_b_id):
        raise HTTPException(status_code=403, detail="Not part of this conversation")

    other_id = convo.user_b_id if user.id == convo.user_a_id else convo.user_a_id
    other_user = db.query(User).filter(User.id == other_id).first()
    if not other_user or other_user.is_blocked_flag:
        raise HTTPException(status_code=403, detail="Cannot message a suspended or unavailable user")

    if _blocked_between(db, user.id, other_id):
        raise HTTPException(status_code=403, detail="Cannot message this user")

    content = payload.content.strip().replace("\x00", "")
    if not content:
        raise HTTPException(status_code=400, detail="Message content cannot be blank")

    if payload.image_url and not is_safe_image_url(payload.image_url):
        raise HTTPException(status_code=400, detail="Untrusted image URL. Only uploaded campus images are permitted.")

    msg = Message(conversation_id=conversation_id, sender_id=user.id, content=content, image_url=payload.image_url)
    db.add(msg)

    # Notify the recipient
    from app.routers.notifications import create_notification
    create_notification(
        db, other_id, "NEW_MESSAGE",
        "New message received 💬",
        f"{content[:80]}{'...' if len(content) > 80 else ''}",
        f"/chat/{conversation_id}"
    )
    if other_user and other_user.email:
        from app.services.email_service import send_new_message_alert
        send_new_message_alert(
            other_user.email,
            user.full_name or "Campus student",
            content[:120],
            settings.frontend_link(f"/chat/{conversation_id}"),
        )

    db.commit()
    db.refresh(msg)

    # Broadcast real-time message to active WebSocket listeners
    msg_dict = {
        "id": msg.id,
        "conversation_id": msg.conversation_id,
        "sender_id": msg.sender_id,
        "content": msg.content,
        "image_url": msg.image_url,
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
    }
    await manager.broadcast_chat(conversation_id, msg_dict)

    return msg


@router.websocket("/ws/{conversation_id}")
async def websocket_chat(
    websocket: WebSocket,
    conversation_id: int,
    token: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Real-time bi-directional chat socket."""
    # Allow authentication via query param OR secure HttpOnly cookie
    origin = websocket.headers.get("origin")
    if origin and origin not in settings.CORS_ORIGINS:
        await websocket.close(code=1008)
        return
    auth_token = token
    if not auth_token:
        cookie_token = websocket.cookies.get("access_token")
        if cookie_token:
            auth_token = cookie_token[7:] if cookie_token.startswith("Bearer ") else cookie_token

    if not auth_token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        subject, version = decode_session(auth_token)
        user_id = int(subject)
        user = db.query(User).filter(User.id == user_id).first()
        if not user or user.is_blocked_flag or user.session_version != version:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    except Exception:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    convo = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not convo or user.id not in (convo.user_a_id, convo.user_b_id):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    other_id = convo.user_b_id if user.id == convo.user_a_id else convo.user_a_id
    if _blocked_between(db, user.id, other_id):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await manager.connect_chat(conversation_id, websocket)
    last_msg_time = 0.0
    recent_msg_count = 0
    last_typing_time = 0.0
    last_call_offer_time = 0.0
    last_signal_window = 0.0
    recent_signal_count = 0

    db.rollback()
    try:
        while True:
            try:
                packet = await asyncio.wait_for(websocket.receive_text(), timeout=30)
            except asyncio.TimeoutError:
                packet = None
            try:
                _, current_version = decode_session(auth_token)
                current = db.query(User.session_version, User.is_blocked_flag).filter(User.id == user_id).first()
                if not current or current[0] != current_version or current[1]:
                    await websocket.close(code=1008)
                    break
            except HTTPException:
                await websocket.close(code=1008)
                break
            finally:
                db.rollback()
            if packet is None:
                continue
            raw = packet
            try:
                data = json.loads(raw)
            except Exception:
                continue

            if data.get("type") == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
                continue

            if data.get("type") == "typing":
                now = time.time()
                if now - last_typing_time < 1.0:
                    continue
                last_typing_time = now
                await manager.broadcast_chat(conversation_id, {
                    "type": "typing",
                    "sender_id": user_id,
                    "is_typing": bool(data.get("is_typing", True)),
                })
                continue

            if data.get("type") == "webrtc_signal":
                now = time.time()
                if now - last_signal_window < 1.0:
                    recent_signal_count += 1
                    if recent_signal_count > 30:
                        continue
                else:
                    recent_signal_count = 1
                    last_signal_window = now
                signal = data.get("signal")
                if signal not in ("offer", "ringing", "check-ringing", "answer", "ice-candidate", "hangup", "decline"):
                    continue
                if _blocked_between(db, user_id, other_id):
                    await websocket.close(code=1008)
                    break
                if len(raw) > 16384:
                    continue
                forward_payload = {
                    "type": "webrtc_signal",
                    "sender_id": user_id,
                    "signal": signal,
                }
                if "sdp" in data and isinstance(data["sdp"], dict):
                    forward_payload["sdp"] = data["sdp"]
                if "candidate" in data and isinstance(data["candidate"], dict):
                    forward_payload["candidate"] = data["candidate"]
                if isinstance(data.get("call_id"), str) and len(data["call_id"]) <= 64:
                    forward_payload["call_id"] = data["call_id"]
                if isinstance(data.get("remaining_ms"), int):
                    forward_payload["remaining_ms"] = min(60000, max(0, data["remaining_ms"]))

                if signal == "offer":
                    now = time.time()
                    if now - last_call_offer_time >= 10.0:
                        last_call_offer_time = now
                        from app.routers.notifications import create_notification
                        caller_name = user.full_name or f"Student #{user.id}"
                        create_notification(
                            db,
                            other_id,
                            "NEW_MESSAGE",
                            f"Incoming voice call from {caller_name}",
                            "Tap to open chat and answer the call.",
                            f"/chat/{conversation_id}",
                        )
                        db.commit()
                        db.rollback()

                await manager.broadcast_chat(conversation_id, forward_payload)
                continue

            now = time.time()
            if now - last_msg_time < 3.0:
                recent_msg_count += 1
                if recent_msg_count > 6:
                    await websocket.send_text(json.dumps({"error": "Rate limit exceeded. Please wait a few seconds."}))
                    continue
            else:
                recent_msg_count = 1
                last_msg_time = now

            content = (data.get("content") or "").strip().replace("\x00", "")
            if not content:
                continue

            image_url = data.get("image_url")
            if image_url:
                from app.routers.products import _is_safe_image_url
                if not _is_safe_image_url(str(image_url)):
                    image_url = None

            msg = Message(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=content,
                image_url=image_url,
            )
            db.add(msg)
            from app.routers.notifications import create_notification
            create_notification(
                db, other_id, "NEW_MESSAGE",
                "New message received 💬",
                f"{content[:80]}{'...' if len(content) > 80 else ''}",
                f"/chat/{conversation_id}"
            )
            db.commit()
            db.refresh(msg)

            msg_dict = {
                "id": msg.id,
                "conversation_id": msg.conversation_id,
                "sender_id": msg.sender_id,
                "content": msg.content,
                "image_url": msg.image_url,
                "created_at": msg.created_at.isoformat() if msg.created_at else None,
            }
            db.rollback()
            await manager.broadcast_chat(conversation_id, msg_dict)
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect_chat(conversation_id, websocket)

