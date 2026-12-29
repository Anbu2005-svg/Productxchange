from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey, LargeBinary, func, Text, Index, CheckConstraint
from sqlalchemy.orm import relationship

from app.core.database import Base


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_user_a", "user_a_id"),
        Index("ix_conversations_user_b", "user_b_id"),
        Index("ix_conversations_product", "product_id"),
        Index("ix_conversations_created", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    product_id = Column(Integer, ForeignKey("products.id"), nullable=True)
    user_a_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    user_b_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    messages = relationship("Message", back_populates="conversation", order_by="Message.created_at")


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        Index("ix_messages_convo_created", "conversation_id", "created_at"),
        Index("ix_messages_convo_sender_read", "conversation_id", "sender_id", "read"),
    )

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=False, index=True)
    sender_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    content = Column(Text, nullable=False)
    image_url = Column(String, nullable=True)
    is_offer_message = Column(Boolean, default=False)
    read = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    conversation = relationship("Conversation", back_populates="messages")


class VoiceNote(Base):
    """Private chat voice message stored securely behind authenticated conversation ACLs."""
    __tablename__ = "voice_notes"
    __table_args__ = (
        Index("ix_voice_notes_convo", "conversation_id"),
        Index("ix_voice_notes_sender_created", "sender_id", "created_at"),
        CheckConstraint("size_bytes > 0 AND size_bytes <= 2097152", name="ck_voice_notes_size_bounds"),
        CheckConstraint(
            "duration_seconds IS NULL OR (duration_seconds >= 0 AND duration_seconds <= 120)",
            name="ck_voice_notes_duration_bounds",
        ),
        CheckConstraint(
            "content_type IN ('audio/webm', 'audio/ogg', 'audio/mp4', 'audio/mpeg')",
            name="ck_voice_notes_content_type",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    sender_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    message_id = Column(Integer, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False, unique=True)
    content_type = Column(String(32), nullable=False)
    duration_seconds = Column(Integer, nullable=True)
    size_bytes = Column(Integer, nullable=False)
    audio_bytes = Column(LargeBinary, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
