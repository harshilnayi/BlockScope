"""
BlockScope Rate Limiting Middleware.

Sliding-window rate limiting backed by Redis, with an in-memory fallback
when Redis is unreachable.

Who is being limited:
    - A request that carries an API key which validates against the
      database is limited per key, with the limits of that key's tier.
    - Every other request, including one that carries a key that does not
      validate, is limited per client address with the anonymous limits.
    - The client address is the TCP peer.  ``X-Forwarded-For`` is read only
      when the peer is listed in ``TRUSTED_PROXIES`` (see ``app.core.network``).
    - IPv6 clients are counted per /64 network, not per address.

Storage:
    - Primary: one Redis sorted set per identifier and window (minute, hour,
      day).  Recording a request and counting the window happen in a single
      MULTI/EXEC transaction, so concurrent requests cannot all pass a
      check made before any of them was recorded.
    - Fallback: per-process, per-minute counter.  It is not shared between
      worker processes and does not enforce the hour and day windows.
    - Recovery: after a Redis error the limiter retries Redis at most once
      every ``RedisManager.RECOVERY_INTERVAL`` seconds.
"""

import collections
import ipaddress
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

import redis.asyncio as aioredis
from app.core.auth import get_rate_limits
from app.core.config import settings
from app.core.network import get_client_ip
from fastapi import Request, Response, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

logger = logging.getLogger("blockscope.ratelimit")

# ==================== In-Memory Fallback ====================


class _InMemoryRateLimiter:
    """
    Simple in-memory rate limiter used when Redis is unavailable.

    Uses a sliding window counter per identifier (IP/API key).
    Only tracks per-minute limits to keep memory bounded.

    Note: ``is_rate_limited()`` is synchronous and acquires a
    ``threading.Lock``.  This is safe in async context because
    the critical section is sub-microsecond (dict lookups + deque
    operations), so event-loop blocking is negligible.
    """

    # Hard cap on tracked identifiers to prevent memory exhaustion
    # under DDoS with many unique IPs.
    MAX_IDENTIFIERS: int = 10_000

    def __init__(self) -> None:
        self._windows: dict[str, collections.deque] = {}
        self._lock = threading.Lock()
        # Clean up stale entries every 500 calls
        self._cleanup_counter = 0

    def is_rate_limited(
        self, identifier: str, per_minute: int, burst: int = 0
    ) -> tuple[bool, dict]:
        """
        Check if the identifier has exceeded per-minute limit.

        Args:
            identifier: Unique identifier (API key id or client address)
            per_minute: Requests allowed per minute
            burst: Extra requests accepted on top of ``per_minute``

        Returns:
            (is_limited, info_dict)
        """
        now = time.time()
        cutoff = now - 60.0
        allowed = per_minute + burst

        with self._lock:
            # Periodic cleanup of stale identifiers
            self._cleanup_counter += 1
            if self._cleanup_counter >= 500:
                self._cleanup(cutoff)
                self._cleanup_counter = 0

            if identifier not in self._windows:
                # Enforce hard cap to prevent memory exhaustion
                if len(self._windows) >= self.MAX_IDENTIFIERS:
                    self._evict_oldest()
                self._windows[identifier] = collections.deque()

            window = self._windows[identifier]

            # Remove expired entries
            while window and window[0] < cutoff:
                window.popleft()

            count = len(window)

            if count >= allowed:
                retry_after = int(window[0] + 60 - now) if window else 1
                return True, {
                    "limited": True,
                    "retry_after": max(1, retry_after),
                    "limit": per_minute,
                    "remaining": 0,
                    "reset": int(now + 60),
                    "window": "minute",
                }

            # Record this request
            window.append(now)

            return False, {
                "limited": False,
                "retry_after": 0,
                "limit": per_minute,
                "remaining": max(0, allowed - count - 1),
                "reset": int(now + 60),
                "window": "minute",
            }

    def _cleanup(self, cutoff: float) -> None:
        """Remove identifiers with no recent requests."""
        stale = [
            k for k, v in self._windows.items()
            if not v or v[-1] < cutoff
        ]
        for k in stale:
            del self._windows[k]

    def _evict_oldest(self) -> None:
        """Evict the identifier with the oldest last-seen timestamp."""
        if not self._windows:
            return
        oldest_key = min(
            self._windows,
            key=lambda k: self._windows[k][-1] if self._windows[k] else 0.0,
        )
        del self._windows[oldest_key]


_fallback_limiter = _InMemoryRateLimiter()


# ==================== Rate Limiting Logic ====================


class RateLimiter:
    """
    Sliding window rate limiter using Redis sorted sets.

    Each accepted request is one member of a sorted set scored by its
    arrival time; the size of the set after dropping entries older than the
    window is the number of requests in that window.
    """

    def __init__(self, redis_client: Optional[aioredis.Redis] = None, prefix: str = "ratelimit"):
        self._redis = redis_client
        self.prefix = prefix

    async def _get_redis(self) -> Optional[aioredis.Redis]:
        """
        Get Redis client, returning None if unavailable.

        This enables graceful degradation to the in-memory fallback.  When
        the shared connection has been marked unavailable, a reconnect is
        attempted here, rate-limited by the manager.
        """
        if self._redis:
            return self._redis
        try:
            from app.core.redis import redis_manager

            if redis_manager.is_available or await redis_manager.try_recover():
                return redis_manager.redis
        except Exception:
            pass
        return None

    def _get_key(self, identifier: str, window: str) -> str:
        """
        Generate Redis key for rate limit.

        Args:
            identifier: Unique identifier (API key id or client address)
            window: Time window (minute, hour, day)

        Returns:
            str: Redis key
        """
        return f"{self.prefix}:{identifier}:{window}"

    async def is_rate_limited(
        self, identifier: str, limits: dict, burst_allowance: int = 0
    ) -> tuple[bool, dict]:
        """
        Record a request and report whether it exceeds a limit.

        Falls back to in-memory limiting when Redis is unreachable.

        Args:
            identifier: Unique identifier
            limits: Rate limits dict {per_minute, per_hour, per_day}
            burst_allowance: Allow burst requests beyond limit

        Returns:
            tuple: (is_limited, limit_info)
        """
        redis_client = await self._get_redis()

        # ── Fallback: in-memory rate limiting ──
        if redis_client is None:
            per_min = limits.get("per_minute", 60)
            return _fallback_limiter.is_rate_limited(identifier, per_min, burst_allowance)

        try:
            return await self._check_redis(redis_client, identifier, limits, burst_allowance)
        except Exception as exc:
            # Redis error — mark unavailable and fall back to in-memory
            logger.warning("Redis rate-limit error, falling back to in-memory: %s", exc)
            if self._redis is None:
                try:
                    from app.core.redis import redis_manager

                    redis_manager.mark_unavailable(str(exc))
                except Exception:
                    pass
            per_min = limits.get("per_minute", 60)
            return _fallback_limiter.is_rate_limited(identifier, per_min, burst_allowance)

    async def _check_redis(
        self,
        redis_client: aioredis.Redis,
        identifier: str,
        limits: dict,
        burst_allowance: int,
    ) -> tuple[bool, dict]:
        """
        Sliding-window check against Redis.

        The request is added to every window and the windows are counted in
        one MULTI/EXEC transaction.  Each request therefore sees its own
        entry in the count, and of N concurrent requests at most ``limit``
        are accepted.  A rejected request is removed again so that it does
        not extend the time the caller stays limited.
        """
        current_time = time.time()
        windows = [
            (name, seconds, limits.get(f"per_{name}", 0))
            for name, seconds in (("minute", 60), ("hour", 3600), ("day", 86400))
            if limits.get(f"per_{name}", 0) > 0
        ]

        limit_info = {
            "limited": False,
            "retry_after": 0,
            "limit": 0,
            "remaining": 0,
            "reset": 0,
            "window": "",
        }
        if not windows:
            return False, limit_info

        member = f"{current_time:.6f}:{uuid.uuid4().hex}"

        pipe = redis_client.pipeline(transaction=True)
        for name, seconds, _limit in windows:
            key = self._get_key(identifier, name)
            pipe.zremrangebyscore(key, "-inf", current_time - seconds)
            pipe.zadd(key, {member: current_time})
            pipe.zcard(key)
            pipe.expire(key, seconds + 60)  # Extra buffer
        results = await pipe.execute()

        # Four commands were queued per window; the third is the count.
        counts = [int(results[index * 4 + 2]) for index in range(len(windows))]

        for (name, seconds, limit), count in zip(windows, counts):
            if count <= limit + burst_allowance:
                continue

            # Over the limit: take this request back out of every window.
            undo = redis_client.pipeline(transaction=True)
            for other_name, _seconds, _limit in windows:
                undo.zrem(self._get_key(identifier, other_name), member)
            await undo.execute()

            oldest = await redis_client.zrange(
                self._get_key(identifier, name), 0, 0, withscores=True
            )
            oldest_time = float(oldest[0][1]) if oldest else current_time
            limit_info.update(
                {
                    "limited": True,
                    "retry_after": max(1, int(oldest_time + seconds - current_time)),
                    "limit": limit,
                    "remaining": 0,
                    "reset": int(oldest_time + seconds),
                    "window": name,
                }
            )
            return True, limit_info

        # Not limited.  Report the first configured window in the headers.
        name, seconds, limit = windows[0]
        limit_info.update(
            {
                "limit": limit,
                "remaining": max(0, limit + burst_allowance - counts[0]),
                "reset": int(current_time + seconds),
                "window": name,
            }
        )
        return False, limit_info

    async def get_usage(self, identifier: str) -> dict:
        """
        Get current usage for an identifier.

        Args:
            identifier: Unique identifier

        Returns:
            dict: Usage statistics
        """
        redis_client = await self._get_redis()
        if redis_client is None:
            return {"minute": 0, "hour": 0, "day": 0, "source": "unavailable"}

        current_time = time.time()
        usage = {}
        windows = {"minute": 60, "hour": 3600, "day": 86400}

        try:
            for window_name, window_seconds in windows.items():
                key = self._get_key(identifier, window_name)
                cutoff_time = current_time - window_seconds
                await redis_client.zremrangebyscore(key, "-inf", cutoff_time)
                count = await redis_client.zcard(key)
                usage[window_name] = count
        except Exception:
            return {"minute": 0, "hour": 0, "day": 0, "source": "error"}

        return usage

    async def reset(self, identifier: str) -> bool:
        """
        Reset rate limit for an identifier.

        Args:
            identifier: Unique identifier

        Returns:
            bool: True if reset successful
        """
        redis_client = await self._get_redis()
        if redis_client is None:
            return False

        windows = ["minute", "hour", "day"]
        try:
            for window in windows:
                key = self._get_key(identifier, window)
                await redis_client.delete(key)
        except Exception:
            return False

        return True


# ==================== Middleware ====================


@dataclass(frozen=True)
class RateLimitIdentity:
    """Who a request is counted against, and with which limits."""

    identifier: str
    limits: dict
    api_key_id: Optional[int] = None


# (raw key, client address) -> (key id, tier) for a valid key, else None
KeyLookup = Callable[[str, str], Optional[Tuple[int, str]]]


def address_bucket(client_ip: str) -> str:
    """
    Name the rate limit bucket for a client address.

    An IPv4 address is its own bucket.  An IPv6 subscriber is normally
    given a whole /64 and can use any address in it, so all addresses of
    one /64 share a bucket; counted per address, such a client would get a
    fresh allowance with every new source address.  An IPv4-mapped IPv6
    address (``::ffff:203.0.113.5``) is counted as the IPv4 address.
    """
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return client_ip
    if address.version == 4:
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    return str(ipaddress.IPv6Network((int(address), 64), strict=False))


def lookup_api_key(raw_key: str, client_ip: str) -> Optional[Tuple[int, str]]:
    """
    Check a presented API key against the database.

    Read-only: usage counters are updated by the endpoint dependency, not
    here.  Runs in a worker thread because the database driver is blocking.
    """
    from app.core.auth import find_valid_api_key
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        api_key = find_valid_api_key(db, raw_key, client_ip)
        if api_key is None:
            return None
        return api_key.id, api_key.tier
    finally:
        db.close()


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    FastAPI middleware for rate limiting.
    Checks rate limits before processing requests.
    """

    # Paths that are never limited (the health check and the API docs).
    # /metrics is not on the list: it checks an API key, and an exempt path
    # that checks keys would be an unthrottled key-guessing endpoint.
    EXEMPT_PATHS = frozenset({"/health", "/docs", "/redoc", "/openapi.json"})

    def __init__(
        self,
        app: ASGIApp,
        redis_client: Optional[aioredis.Redis] = None,
        enabled: bool = True,
        key_lookup: Optional[KeyLookup] = None,
    ):
        super().__init__(app)
        self.limiter = RateLimiter(redis_client)
        self.enabled = enabled and settings.RATE_LIMIT_ENABLED
        self._key_lookup: KeyLookup = key_lookup or lookup_api_key

    async def _resolve_identity(self, request: Request) -> RateLimitIdentity:
        """
        Decide which bucket a request is counted in.

        The API key header only selects a key bucket when the key validates.
        The header value itself is never part of the bucket name, so sending
        a different value on every request cannot create new buckets.
        """
        client_ip = get_client_ip(request)

        raw_key = request.headers.get(settings.API_KEY_HEADER_NAME)
        if raw_key:
            try:
                found = await run_in_threadpool(self._key_lookup, raw_key, client_ip)
            except Exception as exc:
                # Database trouble must not lift the limit: count by address.
                logger.warning("API key lookup failed, limiting by client address: %s", exc)
                found = None
            if found is not None:
                key_id, tier = found
                return RateLimitIdentity(
                    identifier=f"apikey:{key_id}",
                    limits=get_rate_limits(tier),
                    api_key_id=key_id,
                )

        return RateLimitIdentity(
            identifier=f"ip:{address_bucket(client_ip)}", limits=get_rate_limits(None)
        )

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """
        Process request through rate limiting.

        Args:
            request: FastAPI request
            call_next: Next middleware/endpoint

        Returns:
            Response: HTTP response
        """
        # Skip if disabled
        if not self.enabled:
            return await call_next(request)

        # Skip for the health check and the API docs.  The path is taken from the
        # ASGI scope, which is what the router matches on.  ``request.url``
        # is rebuilt from the Host header, so a client that sends
        # ``Host: x/health?`` could otherwise make any request look exempt.
        if request.scope["path"] in self.EXEMPT_PATHS:
            return await call_next(request)

        identity = await self._resolve_identity(request)

        # Check rate limit
        is_limited, limit_info = await self.limiter.is_rate_limited(
            identity.identifier, identity.limits, burst_allowance=settings.RATE_LIMIT_BURST
        )

        # Add rate limit headers
        response_headers = {
            "X-RateLimit-Limit": str(limit_info.get("limit", 0)),
            "X-RateLimit-Remaining": str(limit_info.get("remaining", 0)),
            "X-RateLimit-Reset": str(limit_info.get("reset", 0)),
        }

        if is_limited:
            # Return 429 Too Many Requests
            response_headers["Retry-After"] = str(limit_info["retry_after"])

            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={
                    "error": "rate_limit_exceeded",
                    "message": f"Rate limit exceeded. Please try again in {limit_info['retry_after']} seconds.",
                    "retry_after": limit_info["retry_after"],
                    "limit": limit_info["limit"],
                    "window": limit_info["window"],
                },
                headers=response_headers,
            )

        # Process request
        response = await call_next(request)

        # Add rate limit headers to response
        for header, value in response_headers.items():
            response.headers[header] = value

        return response
