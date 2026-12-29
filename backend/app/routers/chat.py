import asyncio
import logging
from typing import Optional
import json
import time
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect, status
from sqlalchemy import or_, and_
from sqlalchemy.orm import Session, load_only

from app.core.database import get_db
from app.core.config import settings
from app.core.media import MAX_VOICE_NOTE_BYTES, MAX_VOICE_NOTE_SECONDS, audio_ext_for_mime, validate_audio_bytes
from app.core.voice_crypto import decrypt_voice_bytes, encrypt_voice_bytes
from app.core.security import get_current_user, decode_session, session_user_query, is_safe_image_url, sanitize_text
from app.core.rate_limit import rate_limit_dependency, check_rate_limit
from app.core.websocket import manager
from app.models.user import User
from app.models.message import Conversation, Message, VoiceNote
from app.models.report import Block
from app.schemas.transaction import MessageCreate

router = APIRouter(prefix="/chat", tags=["chat"])
logger = logging.getLogger("productxchange.chat")
MAX_WS_MESSAGE_LENGTH = 5000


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


@router.get("/inbox")
def get_chat_inbox(
    skip: int = 0,
    limit: int = 50,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Batched inbox summary with counterparty names, last message preview, and unread counts without marking messages read."""
    from sqlalchemy import func
    from app.models.product import Product

    safe_skip = max(0, skip)
    safe_limit = min(max(1, limit), 100)
    convos = (
        db.query(Conversation)
        .filter(or_(Conversation.user_a_id == user.id, Conversation.user_b_id == user.id))
        .order_by(Conversation.created_at.desc())
        .offset(safe_skip)
        .limit(safe_limit)
        .all()
    )
    if not convos:
        return []

    convo_ids = [c.id for c in convos]
    other_ids = list({c.user_b_id if c.user_a_id == user.id else c.user_a_id for c in convos})
    product_ids = list({c.product_id for c in convos if c.product_id is not None})

    users_map = {
        u.id: u for u in db.query(User).filter(User.id.in_(other_ids)).all()
    } if other_ids else {}
    products_map = {
        p.id: p for p in db.query(Product).filter(Product.id.in_(product_ids)).all()
    } if product_ids else {}

    # Latest message ID per conversation in a single grouped query
    latest_subq = (
        db.query(
            Message.conversation_id,
            func.max(Message.id).label("max_id"),
        )
        .filter(Message.conversation_id.in_(convo_ids))
        .group_by(Message.conversation_id)
        .subquery()
    )
    latest_msgs = {
        m.conversation_id: m
        for m in db.query(Message).join(latest_subq, Message.id == latest_subq.c.max_id).all()
    }

    # Unread count per conversation in a single grouped query
    unread_rows = (
        db.query(Message.conversation_id, func.count(Message.id))
        .filter(
            Message.conversation_id.in_(convo_ids),
            Message.sender_id != user.id,
            Message.read == False,  # noqa: E712
        )
        .group_by(Message.conversation_id)
        .all()
    )
    unread_map = {cid: cnt for cid, cnt in unread_rows}

    inbox = []
    for c in convos:
        other_id = c.user_b_id if c.user_a_id == user.id else c.user_a_id
        other = users_map.get(other_id)
        prod = products_map.get(c.product_id) if c.product_id else None
        last_msg = latest_msgs.get(c.id)
        inbox.append({
            "id": c.id,
            "product_id": c.product_id,
            "product_title": prod.title if prod else None,
            "user_a_id": c.user_a_id,
            "user_b_id": c.user_b_id,
            "created_at": c.created_at,
            "other_user": {
                "id": other_id,
                "name": (other.full_name if other and other.full_name else f"Student #{other_id}"),
                "avatar_url": other.avatar_url if other else None,
                "college": other.college if other else None,
            },
            "last_message": {
                "content": last_msg.content,
                "sender_id": last_msg.sender_id,
                "created_at": last_msg.created_at,
            } if last_msg else None,
            "unread_count": unread_map.get(c.id, 0),
        })

    inbox.sort(
        key=lambda item: (
            item["last_message"]["created_at"] if item["last_message"] else item["created_at"]
        ),
        reverse=True,
    )
    return inbox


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


_DISALLOWED_FETCH_DESTS = {"image", "audio", "video", "object", "embed", "script", "style"}
_ALLOWED_SDP_TYPES = {"offer", "answer", "pranswer", "rollback"}


def _sanitize_webrtc_sdp(raw_sdp: object) -> Optional[dict]:
    if not isinstance(raw_sdp, dict):
        return None
    sdp_type = raw_sdp.get("type")
    sdp_text = raw_sdp.get("sdp")
    if sdp_type not in _ALLOWED_SDP_TYPES or not isinstance(sdp_text, str) or len(sdp_text) > 12000:
        return None
    return {"type": sdp_type, "sdp": sdp_text}


def _sanitize_webrtc_candidate(raw_candidate: object) -> Optional[dict]:
    if not isinstance(raw_candidate, dict):
        return None
    cand = raw_candidate.get("candidate")
    if not isinstance(cand, str) or len(cand) > 1024:
        return None
    cleaned: dict = {"candidate": cand}
    sdp_mid = raw_candidate.get("sdpMid")
    if isinstance(sdp_mid, str) and len(sdp_mid) <= 64:
        cleaned["sdpMid"] = sdp_mid
    mline = raw_candidate.get("sdpMLineIndex")
    if isinstance(mline, int) and not isinstance(mline, bool) and 0 <= mline <= 32:
        cleaned["sdpMLineIndex"] = mline
    ufrag = raw_candidate.get("usernameFragment")
    if isinstance(ufrag, str) and len(ufrag) <= 64:
        cleaned["usernameFragment"] = ufrag
    return cleaned


@router.post("/conversations/{conversation_id}/read")
def mark_conversation_read(
    conversation_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Explicit POST endpoint to mark incoming conversation messages as read."""
    convo = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not convo or user.id not in (convo.user_a_id, convo.user_b_id):
        raise HTTPException(status_code=403, detail="Not part of this conversation")

    updated = db.query(Message).filter(
        Message.conversation_id == conversation_id,
        Message.sender_id != user.id,
        Message.read == False,  # noqa: E712
    ).update({"read": True}, synchronize_session=False)
    db.commit()
    return {"marked_read": updated}


def _voice_note_meta(vn: Optional[VoiceNote]) -> Optional[dict]:
    if not vn:
        return None
    return {
        "id": vn.id,
        "duration_seconds": vn.duration_seconds,
        "content_type": vn.content_type,
        "size_bytes": vn.size_bytes,
    }


def _serialize_message(msg: Message, voice_note: Optional[VoiceNote] = None) -> dict:
    return {
        "id": msg.id,
        "conversation_id": msg.conversation_id,
        "sender_id": msg.sender_id,
        "content": msg.content,
        "image_url": msg.image_url,
        "is_offer_message": bool(msg.is_offer_message),
        "read": bool(msg.read),
        "created_at": msg.created_at.isoformat() if msg.created_at else None,
        "voice_note": _voice_note_meta(voice_note),
    }


def _format_voice_label(duration_seconds: Optional[int]) -> str:
    if duration_seconds is None or duration_seconds <= 0:
        return "Voice message"
    mins, secs = divmod(duration_seconds, 60)
    return f"Voice message ({mins}:{secs:02d})"


def _parse_single_byte_range(range_header: str, total_size: int) -> Optional[tuple[int, int]]:
    """Parse a single RFC 9110 bytes=start-end Range header; return (start, end) inclusive or None if invalid."""
    if not range_header or not range_header.startswith("bytes="):
        return None
    spec = range_header[6:].strip()
    if "," in spec or "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start_s, end_s = start_s.strip(), end_s.strip()
    try:
        if start_s == "" and end_s != "":
            suffix = int(end_s)
            if suffix <= 0:
                return None
            return max(0, total_size - suffix), total_size - 1
        start = int(start_s)
        end = int(end_s) if end_s != "" else total_size - 1
    except ValueError:
        return None
    if start < 0 or end < start or start >= total_size:
        return None
    return start, min(end, total_size - 1)


@router.get(
    "/conversations/{conversation_id}/messages",
    dependencies=[Depends(rate_limit_dependency(max_requests=60, window_seconds=60))],
)
def get_messages(
    conversation_id: int,
    request: Request,
    skip: int = 0,
    limit: int = 100,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Reject subresource loads (e.g., <img src="/api/chat/conversations/1/messages">) to prevent GET side effects
    if (request.headers.get("sec-fetch-dest") or "").lower() in _DISALLOWED_FETCH_DESTS:
        raise HTTPException(status_code=403, detail="Direct subresource access to chat messages is forbidden")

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
    msgs = (
        db.query(Message)
        .filter(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
        .offset(safe_skip)
        .limit(safe_limit)
        .all()
    )
    voice_map: dict[int, VoiceNote] = {}
    if msgs:
        msg_ids = [m.id for m in msgs]
        notes = (
            db.query(VoiceNote)
            .options(
                load_only(
                    VoiceNote.id,
                    VoiceNote.message_id,
                    VoiceNote.duration_seconds,
                    VoiceNote.content_type,
                    VoiceNote.size_bytes,
                )
            )
            .filter(VoiceNote.conversation_id == conversation_id, VoiceNote.message_id.in_(msg_ids))
            .all()
        )
        voice_map = {n.message_id: n for n in notes}
    return [_serialize_message(m, voice_map.get(m.id)) for m in msgs]


@router.post("/conversations/{conversation_id}/voice")
async def upload_voice_message(
    conversation_id: int,
    file: UploadFile = File(...),
    duration_seconds: Optional[int] = Form(None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Upload a private encrypted-in-transit chat voice note (strict magic-byte + per-conversation ACL)."""
    from app.routers.products import _read_bounded_upload

    allowed_min, retry_min = check_rate_limit(f"voice_upload_min:{user.id}", 10, 60)
    if not allowed_min:
        raise HTTPException(
            status_code=429,
            detail=f"Too many voice messages. Please wait {retry_min} seconds.",
        )
    allowed_day, _ = check_rate_limit(f"voice_upload_day:{user.id}", 100, 86400)
    if not allowed_day:
        raise HTTPException(status_code=429, detail="Daily voice message limit reached. Please try again later.")

    convo = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not convo or user.id not in (convo.user_a_id, convo.user_b_id):
        raise HTTPException(status_code=403, detail="Not part of this conversation")

    other_id = convo.user_b_id if user.id == convo.user_a_id else convo.user_a_id
    other_user = db.query(User).filter(User.id == other_id).first()
    if not other_user or other_user.is_blocked_flag:
        raise HTTPException(status_code=403, detail="Cannot message a suspended or unavailable user")
    if _blocked_between(db, user.id, other_id):
        raise HTTPException(status_code=403, detail="Cannot message this user")

    content = _read_bounded_upload(file.file, MAX_VOICE_NOTE_BYTES)
    canonical_mime = validate_audio_bytes(content, file.content_type or "")
    if not canonical_mime:
        raise HTTPException(
            status_code=400,
            detail="Unsupported or invalid audio file. Record a WebM, OGG, M4A/MP4, or MP3 voice message (max 2 MB).",
        )

    safe_duration: Optional[int] = None
    if duration_seconds is not None:
        if duration_seconds < 0 or duration_seconds > MAX_VOICE_NOTE_SECONDS:
            raise HTTPException(status_code=400, detail=f"Voice message duration must be between 0 and {MAX_VOICE_NOTE_SECONDS} seconds.")
        safe_duration = duration_seconds

    label = _format_voice_label(safe_duration)
    msg = Message(conversation_id=conversation_id, sender_id=user.id, content=label)
    db.add(msg)
    db.flush()

    encrypted_audio = encrypt_voice_bytes(content, conversation_id, msg.id)
    vn = VoiceNote(
        conversation_id=conversation_id,
        sender_id=user.id,
        message_id=msg.id,
        content_type=canonical_mime,
        duration_seconds=safe_duration,
        size_bytes=len(content),
        audio_bytes=encrypted_audio,
    )
    db.add(vn)

    from app.routers.notifications import create_notification
    create_notification(
        db,
        other_id,
        "NEW_MESSAGE",
        "New voice message",
        label,
        f"/chat/{conversation_id}",
    )
    db.commit()
    db.refresh(msg)
    db.refresh(vn)

    serialized = _serialize_message(msg, vn)
    await manager.broadcast_chat(conversation_id, serialized)
    return serialized


@router.get(
    "/conversations/{conversation_id}/voice/{voice_id}",
    dependencies=[Depends(rate_limit_dependency(max_requests=120, window_seconds=60))],
)
def stream_voice_message(
    conversation_id: int,
    voice_id: int,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Stream a private voice note strictly to authenticated, unblocked participants (supports HTTP Range seeking)."""
    convo = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if not convo or user.id not in (convo.user_a_id, convo.user_b_id):
        raise HTTPException(status_code=403, detail="Not part of this conversation")

    other_id = convo.user_b_id if user.id == convo.user_a_id else convo.user_a_id
    if _blocked_between(db, user.id, other_id):
        raise HTTPException(status_code=403, detail="Cannot access messages from a blocked user")

    vn = (
        db.query(VoiceNote)
        .filter(VoiceNote.id == voice_id, VoiceNote.conversation_id == conversation_id)
        .first()
    )
    if not vn:
        raise HTTPException(status_code=404, detail="Voice message not found")

    try:
        audio_data = decrypt_voice_bytes(
            bytes(vn.audio_bytes),
            conversation_id=vn.conversation_id,
            message_id=vn.message_id,
            expected_mime=vn.content_type,
        )
    except ValueError as exc:
        logger.error("Failed to decrypt voice note %s in conversation %s: %s", voice_id, conversation_id, exc)
        raise HTTPException(status_code=500, detail="Unable to decrypt voice message.") from exc
    total_size = len(audio_data)
    ext = audio_ext_for_mime(vn.content_type)
    base_headers = {
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Content-Disposition": f'inline; filename="voice-note.{ext}"',
        "Accept-Ranges": "bytes",
    }

    range_header = request.headers.get("range")
    if range_header:
        parsed = _parse_single_byte_range(range_header, total_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={**base_headers, "Content-Range": f"bytes */{total_size}"},
            )
        start, end = parsed
        chunk = audio_data[start : end + 1]
        return Response(
            content=chunk,
            status_code=206,
            media_type=vn.content_type,
            headers={
                **base_headers,
                "Content-Range": f"bytes {start}-{end}/{total_size}",
                "Content-Length": str(len(chunk)),
            },
        )

    return Response(
        content=audio_data,
        status_code=200,
        media_type=vn.content_type,
        headers={**base_headers, "Content-Length": str(total_size)},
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
    ticket: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Real-time bi-directional chat socket (supports HttpOnly cookie, single-use ticket, or Bearer token fallback)."""
    origin = websocket.headers.get("origin")
    allowed_origins = {o.rstrip("/") for o in settings.CORS_ORIGINS}
    if origin and origin.rstrip("/") not in allowed_origins:
        await websocket.close(code=1008)
        return
    auth_token = token
    ticket_identity = None
    using_cookie = False
    if ticket:
        from app.routers.auth import consume_ws_ticket
        ticket_identity = consume_ws_ticket(ticket)
        if not ticket_identity:
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    elif not auth_token:
        cookie_token = websocket.cookies.get("access_token")
        if cookie_token:
            using_cookie = True
            auth_token = cookie_token[7:] if cookie_token.startswith("Bearer ") else cookie_token

    # Require an explicit allowed Origin header in production when authenticating via cookie (CSWSH defense)
    if using_cookie and settings.is_prod_env and not origin:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    if not ticket_identity and not auth_token:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    try:
        identity = ticket_identity or decode_session(auth_token)
        user_id = identity.user_id
        user = session_user_query(db, identity).first()
        if not user or user.is_blocked_flag:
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

    caller_name = user.full_name or f"Student #{user.id}"
    await manager.connect_chat(conversation_id, websocket)
    last_msg_time = 0.0
    recent_msg_count = 0
    last_typing_time = 0.0
    last_signal_window = 0.0
    recent_signal_count = 0

    def _check_session_active() -> bool:
        try:
            query = session_user_query(db, identity).filter(User.is_blocked_flag.is_(False))
            return query.with_entities(User.id).first() is not None
        finally:
            db.rollback()

    def _is_blocked() -> bool:
        try:
            return _blocked_between(db, user_id, other_id)
        finally:
            db.rollback()

    def _notify_call_offer() -> None:
        try:
            from app.routers.notifications import create_notification
            create_notification(
                db,
                other_id,
                "NEW_MESSAGE",
                f"Incoming voice call from {caller_name}",
                "Tap to open chat and answer the call.",
                f"/chat/{conversation_id}",
            )
            db.commit()
        finally:
            db.rollback()

    def _persist_chat_message(msg_content: str, msg_image_url: Optional[str]) -> Optional[dict]:
        try:
            if _blocked_between(db, user_id, other_id):
                return None
            msg = Message(
                conversation_id=conversation_id,
                sender_id=user_id,
                content=msg_content,
                image_url=msg_image_url,
            )
            db.add(msg)
            from app.routers.notifications import create_notification
            create_notification(
                db, other_id, "NEW_MESSAGE",
                "New message received 💬",
                f"{msg_content[:80]}{'...' if len(msg_content) > 80 else ''}",
                f"/chat/{conversation_id}"
            )
            db.commit()
            db.refresh(msg)
            return {
                "id": msg.id,
                "conversation_id": msg.conversation_id,
                "sender_id": msg.sender_id,
                "content": msg.content,
                "image_url": msg.image_url,
                "created_at": msg.created_at.isoformat() if msg.created_at else None,
            }
        finally:
            db.rollback()

    db.rollback()
    try:
        while True:
            try:
                packet = await asyncio.wait_for(websocket.receive_text(), timeout=30)
            except asyncio.TimeoutError:
                packet = None
            try:
                if not await asyncio.to_thread(_check_session_active):
                    await websocket.close(code=1008)
                    break
            except HTTPException:
                await websocket.close(code=1008)
                break
            if packet is None:
                continue
            raw = packet
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, ValueError) as exc:
                logger.debug("Ignored malformed WS chat payload: %s", type(exc).__name__)
                continue
            if not isinstance(data, dict):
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
                if await asyncio.to_thread(_is_blocked):
                    await websocket.close(code=1008)
                    break
                if len(raw) > 16384:
                    continue
                forward_payload = {
                    "type": "webrtc_signal",
                    "sender_id": user_id,
                    "signal": signal,
                }
                if "sdp" in data:
                    safe_sdp = _sanitize_webrtc_sdp(data["sdp"])
                    if safe_sdp is None:
                        continue
                    forward_payload["sdp"] = safe_sdp
                if "candidate" in data:
                    safe_cand = _sanitize_webrtc_candidate(data["candidate"])
                    if safe_cand is None:
                        continue
                    forward_payload["candidate"] = safe_cand
                if isinstance(data.get("call_id"), str) and len(data["call_id"]) <= 64:
                    forward_payload["call_id"] = data["call_id"]
                if isinstance(data.get("remaining_ms"), int):
                    forward_payload["remaining_ms"] = min(60000, max(0, data["remaining_ms"]))

                if signal == "offer":
                    call_allowed, _ = check_rate_limit(f"ws_call_offer:{conversation_id}:{user_id}", 1, 10)
                    if call_allowed:
                        await asyncio.to_thread(_notify_call_offer)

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

            raw_content = data.get("content")
            if not isinstance(raw_content, str):
                continue
            raw_content = raw_content.strip().replace("\x00", "")
            if not raw_content:
                continue
            if len(raw_content) > MAX_WS_MESSAGE_LENGTH:
                await websocket.send_text(json.dumps({"error": f"Message exceeds maximum length of {MAX_WS_MESSAGE_LENGTH} characters."}))
                continue
            content = sanitize_text(raw_content) or ""
            if not content:
                continue

            image_url = data.get("image_url")
            if image_url:
                from app.routers.products import _is_safe_image_url
                if not _is_safe_image_url(str(image_url)):
                    image_url = None

            msg_dict = await asyncio.to_thread(_persist_chat_message, content, image_url)
            if msg_dict is None:
                await websocket.close(code=1008)
                break
            await manager.broadcast_chat(conversation_id, msg_dict)
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect_chat(conversation_id, websocket)

