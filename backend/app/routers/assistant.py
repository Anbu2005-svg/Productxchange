"""Authenticated, rate-limited website RAG chatbot endpoint with Prompt Guard 2 86M and adaptive Groq + Google AI Studio routing."""
from typing import Literal, Optional

import anyio
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.ai.chatbot import (
    CHATBOT_MAX_HISTORY,
    CHATBOT_MAX_MSG_LEN,
    answer_marketplace_question,
)
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import check_rate_limit
from app.core.security import get_current_user
from app.models.user import User

router = APIRouter(prefix="/assistant", tags=["assistant"])


class AssistantHistoryTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=CHATBOT_MAX_MSG_LEN)


class AssistantChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    message: str = Field(..., min_length=1, max_length=CHATBOT_MAX_MSG_LEN)
    history: list[AssistantHistoryTurn] = Field(default_factory=list, max_length=CHATBOT_MAX_HISTORY)
    # Coordinates are used STRICTLY locally inside Postgres/PostGIS and NEVER sent to any AI model.
    lat: Optional[float] = Field(None, ge=-90.0, le=90.0)
    lng: Optional[float] = Field(None, ge=-180.0, le=180.0)
    radius_km: Optional[int] = Field(None, ge=1, le=settings.MAX_SEARCH_RADIUS_KM)

    @model_validator(mode="after")
    def validate_location_tuple(self):
        loc = (self.lat, self.lng)
        if any(v is not None for v in loc) and None in loc:
            raise ValueError("Provide both lat and lng for nearby search, or omit both.")
        if self.lat is not None and self.radius_km is None:
            self.radius_km = settings.DEFAULT_SEARCH_RADIUS_KM
        return self


@router.post("/chat")
async def assistant_chat(
    payload: AssistantChatRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Answer ProductXchange website questions using location-free RAG, Prompt Guard 2 86M, Groq text-only, and Google AI Studio fallbacks."""
    allowed_min, retry_min = check_rate_limit(f"assistant_min:{user.id}", 10, 60)
    if not allowed_min:
        raise HTTPException(
            status_code=429,
            detail=f"Too many assistant requests. Please wait {retry_min} seconds.",
        )
    allowed_day, _ = check_rate_limit(f"assistant_day:{user.id}", 50, 86400)
    if not allowed_day:
        raise HTTPException(
            status_code=429,
            detail="Daily assistant limit reached. Please try again tomorrow.",
        )

    history_dicts = [turn.model_dump() for turn in payload.history]
    return await anyio.to_thread.run_sync(
        answer_marketplace_question,
        db,
        user,
        payload.message,
        history_dicts,
        payload.lat,
        payload.lng,
        payload.radius_km,
    )
