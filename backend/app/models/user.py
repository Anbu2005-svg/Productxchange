from sqlalchemy import BigInteger, Column, Index, Integer, String, Boolean, Float, DateTime, func
from geoalchemy2 import Geography

from app.core.database import Base


class RevokedSession(Base):
    """A signed session's random identifier, never its bearer credential."""
    __tablename__ = "revoked_sessions"

    jti = Column(String(64), primary_key=True)
    expires_at = Column(BigInteger, nullable=False, index=True)


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    phone = Column(String, unique=True, index=True, nullable=True)
    password_hash = Column(String, nullable=False)
    session_version = Column(Integer, nullable=False, default=0, server_default="0")
    full_name = Column(String, nullable=True)
    avatar_url = Column(String, nullable=True)
    upi_id = Column(String(120), nullable=True)

    college = Column(String, nullable=True)  # optional metadata, not a gate
    verification_method = Column(String, nullable=True)  # college_email | phone_otp | gov_id
    is_verified = Column(Boolean, default=False, index=True)
    is_admin = Column(Boolean, default=False)
    is_blocked_flag = Column(Boolean, default=False, index=True)  # admin-level suspension

    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    location = Column(Geography(geometry_type="POINT", srid=4326), nullable=True)
    location_radius_pref_km = Column(Integer, default=10)

    avg_rating = Column(Float, default=0.0)
    rating_count = Column(Integer, default=0)

    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


Index("uq_users_email_lower", func.lower(User.email), unique=True)
