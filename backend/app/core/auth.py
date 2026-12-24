"""
BlockScope API Key Authentication System
Provides secure API key management and authentication
"""

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.core.config import settings
from app.core.database import Base, get_db
from app.core.network import get_client_ip
from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy import Boolean, Column, DateTime, Index, Integer, String
from sqlalchemy.orm import Session

# ==================== Database Models ====================


class APIKey(Base):
    """
    API Key model for storing and managing API keys
    """

    __tablename__ = "api_keys"

    id = Column(Integer, primary_key=True, index=True)

    # API Key details
    key_hash = Column(String(128), unique=True, nullable=False, index=True)
    key_prefix = Column(String(16), nullable=False, index=True)  # First 8 chars for identification
    name = Column(String(255), nullable=False)  # Human-readable name
    description = Column(String(1000), nullable=True)

    # Owner contact (free text, set by the operator who issues the key)
    owner_email = Column(String(255), nullable=True)

    # Status
    is_active = Column(Boolean, default=True, nullable=False)
    is_revoked = Column(Boolean, default=False, nullable=False)

    # Rate limit tier
    tier = Column(String(50), default="free", nullable=False)  # free, pro, enterprise

    # Usage tracking
    total_requests = Column(Integer, default=0, nullable=False)
    last_used_at = Column(DateTime, nullable=True)

    # Timestamps
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    expires_at = Column(DateTime, nullable=True)  # Optional expiration
    revoked_at = Column(DateTime, nullable=True)

    # Optional allow-list of client addresses (comma-separated IPs)
    allowed_ips = Column(String(1000), nullable=True)

    # Indexes for performance
    __table_args__ = (
        Index("idx_api_keys_active", "is_active", "is_revoked"),
        Index("idx_api_keys_tier", "tier"),
        Index("idx_api_keys_created", "created_at"),
    )

    def __repr__(self):
        return f"<APIKey {self.key_prefix}... - {self.name}>"


# ==================== API Key Generation ====================


def generate_api_key() -> tuple[str, str, str]:
    """
    Generate a secure API key.

    Returns:
        tuple: (raw_key, key_hash, key_prefix)
            - raw_key: The actual API key to show user (only once!)
            - key_hash: SHA256 hash to store in database
            - key_prefix: First 8 characters for identification
    """
    # Generate random key
    random_part = secrets.token_urlsafe(settings.API_KEY_LENGTH)

    # Add prefix
    raw_key = f"{settings.API_KEY_PREFIX}{random_part}"

    # Generate hash for storage (never store raw key!)
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

    # Extract prefix for identification
    key_prefix = raw_key[:12]  # prefix + first few chars

    return raw_key, key_hash, key_prefix


def hash_api_key(raw_key: str) -> str:
    """
    Hash an API key for storage or comparison.

    Args:
        raw_key: Raw API key string

    Returns:
        str: SHA256 hash of the key
    """
    return hashlib.sha256(raw_key.encode()).hexdigest()


# ==================== API Key CRUD Operations ====================


def create_api_key(
    db: Session,
    name: str,
    description: Optional[str] = None,
    owner_email: Optional[str] = None,
    tier: str = "free",
    expires_in_days: Optional[int] = None,
    allowed_ips: Optional[list] = None,
) -> tuple[str, APIKey]:
    """
    Create a new API key.

    Args:
        db: Database session
        name: Human-readable name for the key
        description: Optional description
        owner_email: Owner's email
        tier: Rate limit tier (free, pro, enterprise)
        expires_in_days: Optional expiration in days
        allowed_ips: List of allowed IP addresses

    Returns:
        tuple: (raw_key, api_key_model)
            - raw_key: The API key to show user (ONLY ONCE!)
            - api_key_model: Database model
    """
    # Generate key
    raw_key, key_hash, key_prefix = generate_api_key()

    # Calculate expiration
    expires_at = None
    if expires_in_days:
        expires_at = datetime.now(timezone.utc) + timedelta(days=expires_in_days)

    # Create model
    api_key = APIKey(
        key_hash=key_hash,
        key_prefix=key_prefix,
        name=name,
        description=description,
        owner_email=owner_email,
        tier=tier,
        expires_at=expires_at,
        allowed_ips=",".join(allowed_ips) if allowed_ips else None,
    )

    db.add(api_key)
    db.commit()
    db.refresh(api_key)

    return raw_key, api_key


def _as_utc(value: datetime) -> datetime:
    """
    Return ``value`` as an aware UTC datetime.

    The ``DateTime`` columns are stored without a time zone, so values read
    back from the database are naive.  They are always written in UTC.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def find_valid_api_key(
    db: Session, raw_key: str, client_ip: Optional[str] = None
) -> Optional[APIKey]:
    """
    Look up a presented key without recording usage.

    A key is valid when its hash is stored, it is active, it is not revoked,
    it has not expired and, if it carries an IP allow-list, the client
    address is on that list.

    Args:
        db: Database session
        raw_key: Raw API key from request
        client_ip: Client address, checked against the key's allow-list

    Returns:
        APIKey: API key model if valid, None otherwise
    """
    if not raw_key:
        return None

    api_key = (
        db.query(APIKey)
        .filter(
            APIKey.key_hash == hash_api_key(raw_key),
            APIKey.is_active.is_(True),
            APIKey.is_revoked.is_(False),
        )
        .first()
    )

    if not api_key:
        return None

    # Check expiration
    if api_key.expires_at and _as_utc(api_key.expires_at) <= datetime.now(timezone.utc):
        return None

    # Check IP restriction.  A key with an allow-list is refused when the
    # client address is unknown.
    if api_key.allowed_ips:
        allowed = [ip.strip() for ip in api_key.allowed_ips.split(",") if ip.strip()]
        if not client_ip or client_ip not in allowed:
            return None

    return api_key


def validate_api_key(
    db: Session, raw_key: str, client_ip: Optional[str] = None
) -> Optional[APIKey]:
    """
    Validate an API key, record its use and return the model if valid.

    Args:
        db: Database session
        raw_key: Raw API key from request
        client_ip: Client IP address for IP validation

    Returns:
        APIKey: API key model if valid, None otherwise
    """
    api_key = find_valid_api_key(db, raw_key, client_ip)
    if api_key is None:
        return None

    # Update usage
    api_key.total_requests += 1
    api_key.last_used_at = datetime.now(timezone.utc)
    db.commit()

    return api_key


def revoke_api_key(db: Session, key_id: int) -> bool:
    """
    Revoke an API key.

    Args:
        db: Database session
        key_id: API key ID

    Returns:
        bool: True if revoked successfully
    """
    api_key = db.query(APIKey).filter(APIKey.id == key_id).first()
    if not api_key:
        return False

    api_key.is_revoked = True
    api_key.is_active = False
    api_key.revoked_at = datetime.now(timezone.utc)
    db.commit()

    return True


def list_api_keys(db: Session, include_revoked: bool = False) -> list[APIKey]:
    """
    List API keys.

    Args:
        db: Database session
        include_revoked: Include revoked keys

    Returns:
        list: List of API key models
    """
    query = db.query(APIKey)

    if not include_revoked:
        query = query.filter(APIKey.is_revoked.is_(False))

    return query.order_by(APIKey.created_at.desc()).all()


# ==================== FastAPI Authentication ====================

# API Key header dependency
api_key_header = APIKeyHeader(name=settings.API_KEY_HEADER_NAME, auto_error=False)


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "ApiKey"},
    )


async def get_api_key(
    request: Request,
    api_key: str = Security(api_key_header),
    db: Session = Depends(get_db),
) -> APIKey:
    """
    FastAPI dependency to validate API key from header.

    Args:
        request: Incoming request (for the client address)
        api_key: API key from header
        db: Database session

    Returns:
        APIKey: Validated API key model

    Raises:
        HTTPException: If API key is invalid or missing
    """
    if not api_key:
        raise _unauthorized(
            "API key required. Please provide a valid API key in the X-API-Key header."
        )

    validated_key = validate_api_key(db, api_key, get_client_ip(request))

    if not validated_key:
        raise _unauthorized("Invalid or expired API key")

    return validated_key


async def get_optional_api_key(
    request: Request,
    api_key: Optional[str] = Security(api_key_header),
    db: Session = Depends(get_db),
) -> Optional[APIKey]:
    """
    Optional API key authentication.

    Returns None when no key is sent.  A key that is sent but does not
    validate is an error: the request is refused rather than handled as
    anonymous, so a caller never silently loses the identity it asked for.

    Args:
        request: Incoming request (for the client address)
        api_key: Optional API key from header
        db: Database session

    Returns:
        Optional[APIKey]: Validated API key or None

    Raises:
        HTTPException: 401 if a key is sent and is not valid
    """
    if not api_key:
        return None

    validated_key = validate_api_key(db, api_key, get_client_ip(request))

    if not validated_key:
        raise _unauthorized("Invalid or expired API key")

    return validated_key


async def require_operator_key(
    request: Request,
    api_key: Optional[str] = Security(api_key_header),
    db: Session = Depends(get_db),
) -> Optional[APIKey]:
    """
    Guard for operational endpoints (metrics, runtime info, cache control).

    A valid API key is required.  With ``DEBUG=True`` the endpoints are open
    so they can be used during local development; a key that is sent is
    still validated.

    Raises:
        HTTPException: 401 if the key is missing (outside debug) or invalid
    """
    if not api_key:
        if settings.DEBUG:
            return None
        raise _unauthorized("A valid API key is required for this endpoint.")

    validated_key = validate_api_key(db, api_key, get_client_ip(request))

    if not validated_key:
        raise _unauthorized("Invalid or expired API key")

    return validated_key


# ==================== Rate Limit Helper ====================


def get_rate_limits(tier: Optional[str] = None) -> dict:
    """
    Get rate limits for an API key tier, or the anonymous limits.

    Args:
        tier: Tier of a validated API key, or None for a request without one

    Returns:
        dict: Rate limits {per_minute, per_hour, per_day}
    """
    if tier is None:
        # Unauthenticated limits
        return {
            "per_minute": settings.RATE_LIMIT_PER_MINUTE,
            "per_hour": settings.RATE_LIMIT_PER_HOUR,
            "per_day": settings.RATE_LIMIT_PER_DAY,
        }

    # Tier-based limits
    tier_limits = {
        "free": {
            "per_minute": settings.API_KEY_RATE_LIMIT_PER_MINUTE,
            "per_hour": settings.API_KEY_RATE_LIMIT_PER_HOUR,
            "per_day": settings.API_KEY_RATE_LIMIT_PER_DAY,
        },
        "pro": {"per_minute": 100, "per_hour": 1000, "per_day": 10000},
        "enterprise": {"per_minute": 500, "per_hour": 5000, "per_day": 50000},
    }

    return tier_limits.get(tier, tier_limits["free"])
