"""
Tests for the rate limiter and for client address resolution.

The limiter decides two things for every request: which bucket it is counted
in, and whether that bucket is full.  These tests attack the first decision,
because that is where a limiter is bypassed:

  * a random ``X-API-Key`` value must not open a new bucket,
  * a different random value on every request must not either,
  * a forged ``X-Forwarded-For`` must not change the client address,
  * only a key that validates gets the per-key bucket and its tier limits.

Three layers are covered:

  1. ``get_client_ip`` and the two limiter back ends in isolation,
  2. ``RateLimitMiddleware`` on a small app with an injected key lookup,
  3. the real application with a key stored in the test database.

The Redis back end is exercised against an in-test stand-in everywhere, and
against a real Redis server when one is reachable (always in CI).
"""

import asyncio
import os
import time
import uuid

import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.core import rate_limit as rate_limit_module
from app.core.config import Settings, settings
from app.core.network import get_client_ip
from app.core.rate_limit import (
    RateLimiter,
    RateLimitMiddleware,
    _InMemoryRateLimiter,
    address_bucket,
)
from app.core.redis import redis_manager

ANON_LIMITS = {"per_minute": 3, "per_hour": 1000, "per_day": 10000}

VALID_SOL = "pragma solidity ^0.8.0; contract Safe { uint256 public x; }"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class PeerAddress:
    """ASGI wrapper that sets the TCP peer address the application sees."""

    def __init__(self, app, host):
        self.app = app
        self.host = host

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope = dict(scope, client=(self.host, 50000))
        await self.app(scope, receive, send)


def make_request(peer, forwarded=None):
    """Build a Starlette request with the given peer and X-Forwarded-For lines."""
    headers = [(b"x-forwarded-for", value.encode()) for value in (forwarded or [])]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": headers,
        "client": (peer, 50000) if peer else None,
    }
    return Request(scope)


class FakePipeline:
    """Queues sorted-set commands and applies them together, like MULTI/EXEC."""

    def __init__(self, store):
        self._store = store
        self._commands = []

    def zremrangebyscore(self, key, low, high):
        self._commands.append(("zremrangebyscore", key, high))

    def zadd(self, key, mapping):
        self._commands.append(("zadd", key, mapping))

    def zcard(self, key):
        self._commands.append(("zcard", key))

    def expire(self, key, seconds):
        self._commands.append(("expire", key, seconds))

    def zrem(self, key, member):
        self._commands.append(("zrem", key, member))

    async def execute(self):
        results = []
        for name, key, *args in self._commands:
            members = self._store.setdefault(key, {})
            if name == "zremrangebyscore":
                stale = [m for m, score in members.items() if score <= args[0]]
                for member in stale:
                    del members[member]
                results.append(len(stale))
            elif name == "zadd":
                members.update(args[0])
                results.append(len(args[0]))
            elif name == "zcard":
                results.append(len(members))
            elif name == "expire":
                results.append(True)
            elif name == "zrem":
                results.append(1 if members.pop(args[0], None) is not None else 0)
        self._commands = []
        return results


class FakeRedis:
    """The subset of the async Redis client that the limiter uses."""

    def __init__(self):
        self.store = {}

    def pipeline(self, transaction=True):
        assert transaction is True, "the limiter must use a MULTI/EXEC transaction"
        return FakePipeline(self.store)

    async def zrange(self, key, start, end, withscores=False):
        ordered = sorted(self.store.get(key, {}).items(), key=lambda item: item[1])
        return ordered[start : end + 1] if end >= 0 else ordered[start:]

    async def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0


class BrokenRedis:
    """A Redis client whose every command fails."""

    def pipeline(self, transaction=True):
        raise ConnectionError("redis is down")


@pytest.fixture(autouse=True)
def _isolated_limiter_state(monkeypatch):
    """
    Start every test with an empty in-memory limiter and no shared Redis.

    Without a shared Redis connection the middleware uses the in-memory
    back end, so these tests behave the same with or without a Redis server.
    """
    rate_limit_module._fallback_limiter._windows.clear()
    monkeypatch.setattr(redis_manager, "_redis", None)
    monkeypatch.setattr(redis_manager, "_available", False)
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_PER_MINUTE", 3)
    monkeypatch.setattr(settings, "RATE_LIMIT_BURST", 0)
    monkeypatch.setattr(settings, "API_KEY_RATE_LIMIT_PER_MINUTE", 6)
    monkeypatch.setattr(settings, "TRUSTED_PROXIES", [])
    yield
    rate_limit_module._fallback_limiter._windows.clear()


def build_app(key_lookup, peer="198.51.100.10"):
    """A one-route app behind the rate limit middleware, seen from ``peer``."""
    inner = FastAPI()

    @inner.get("/ping")
    def ping():
        return {"ok": True}

    @inner.get("/health")
    def health():
        return {"status": "healthy"}

    inner.add_middleware(RateLimitMiddleware, enabled=True, key_lookup=key_lookup)
    return TestClient(PeerAddress(inner, peer))


def no_keys(raw_key, client_ip):
    """Key lookup for a deployment in which no API key exists."""
    return None


def statuses(client, count, **kwargs):
    return [client.get("/ping", **kwargs).status_code for _ in range(count)]


# ---------------------------------------------------------------------------
# 1a. Client address resolution
# ---------------------------------------------------------------------------


class TestClientAddress:
    def test_forwarded_header_ignored_without_trusted_proxies(self):
        request = make_request("198.51.100.10", ["203.0.113.5"])
        assert get_client_ip(request, trusted_proxies=[]) == "198.51.100.10"

    def test_forwarded_header_ignored_from_untrusted_peer(self):
        request = make_request("198.51.100.10", ["203.0.113.5"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.1"]) == "198.51.100.10"

    def test_forwarded_header_used_from_trusted_proxy(self):
        request = make_request("10.0.0.1", ["203.0.113.5"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.1"]) == "203.0.113.5"

    def test_trusted_proxy_given_as_cidr(self):
        request = make_request("172.18.0.7", ["203.0.113.5"])
        assert get_client_ip(request, trusted_proxies=["172.18.0.0/16"]) == "203.0.113.5"

    def test_client_supplied_entries_are_ignored(self):
        """The proxy appends the real address; whatever the client sent is to its left."""
        request = make_request("10.0.0.1", ["1.1.1.1, 8.8.8.8, 203.0.113.5"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.1"]) == "203.0.113.5"

    def test_chain_of_trusted_proxies_is_skipped(self):
        request = make_request("10.0.0.1", ["6.6.6.6, 203.0.113.5, 10.0.0.2"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.0/24"]) == "203.0.113.5"

    def test_all_hops_trusted_returns_leftmost(self):
        request = make_request("10.0.0.1", ["10.0.0.3, 10.0.0.2"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.0/24"]) == "10.0.0.3"

    def test_malformed_entry_is_never_returned(self):
        request = make_request("10.0.0.1", ["not-an-ip"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.1"]) == "10.0.0.1"

    def test_malformed_entry_stops_the_walk(self):
        request = make_request("10.0.0.1", ["203.0.113.5, <script>, 10.0.0.2"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.0/24"]) == "10.0.0.2"

    def test_repeated_header_lines_are_read_in_order(self):
        request = make_request("10.0.0.1", ["6.6.6.6", "203.0.113.5"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.1"]) == "203.0.113.5"

    def test_ipv6(self):
        request = make_request("fd00::1", ["2001:db8::7"])
        assert get_client_ip(request, trusted_proxies=["fd00::/8"]) == "2001:db8::7"

    def test_trusted_proxy_without_header_returns_peer(self):
        request = make_request("10.0.0.1")
        assert get_client_ip(request, trusted_proxies=["10.0.0.1"]) == "10.0.0.1"

    def test_missing_peer(self):
        assert get_client_ip(make_request(None), trusted_proxies=["10.0.0.1"]) == "unknown"

    def test_non_ip_peer_is_not_trusted(self):
        request = make_request("testclient", ["203.0.113.5"])
        assert get_client_ip(request, trusted_proxies=["10.0.0.1"]) == "testclient"

    def test_setting_defaults_to_no_trusted_proxies(self):
        assert Settings.model_fields["TRUSTED_PROXIES"].default == []

    def test_setting_rejects_values_that_are_not_addresses(self):
        with pytest.raises(ValueError):
            Settings(
                DATABASE_URL="sqlite:///./x.db",
                TRUSTED_PROXIES=["*"],
            )

    def test_setting_accepts_addresses_and_ranges(self):
        configured = Settings(
            DATABASE_URL="sqlite:///./x.db",
            TRUSTED_PROXIES=["10.0.0.1", "172.18.0.0/16"],
        )
        assert configured.TRUSTED_PROXIES == ["10.0.0.1", "172.18.0.0/16"]


# ---------------------------------------------------------------------------
# 1b. In-memory back end
# ---------------------------------------------------------------------------


class TestInMemoryLimiter:
    def test_blocks_after_limit(self):
        limiter = _InMemoryRateLimiter()
        results = [limiter.is_rate_limited("ip:a", 3)[0] for _ in range(5)]
        assert results == [False, False, False, True, True]

    def test_burst_is_added_to_the_limit(self):
        limiter = _InMemoryRateLimiter()
        results = [limiter.is_rate_limited("ip:a", 3, burst=2)[0] for _ in range(6)]
        assert results == [False] * 5 + [True]

    def test_identifiers_are_independent(self):
        limiter = _InMemoryRateLimiter()
        for _ in range(3):
            limiter.is_rate_limited("ip:a", 3)
        assert limiter.is_rate_limited("ip:a", 3)[0] is True
        assert limiter.is_rate_limited("ip:b", 3)[0] is False

    def test_window_slides(self, monkeypatch):
        limiter = _InMemoryRateLimiter()
        now = [1_000_000.0]
        monkeypatch.setattr(rate_limit_module.time, "time", lambda: now[0])
        for _ in range(3):
            limiter.is_rate_limited("ip:a", 3)
        assert limiter.is_rate_limited("ip:a", 3)[0] is True
        now[0] += 61
        assert limiter.is_rate_limited("ip:a", 3)[0] is False

    def test_limited_response_reports_retry_after(self):
        limiter = _InMemoryRateLimiter()
        for _ in range(3):
            limiter.is_rate_limited("ip:a", 3)
        limited, info = limiter.is_rate_limited("ip:a", 3)
        assert limited is True
        assert 1 <= info["retry_after"] <= 60
        assert info["remaining"] == 0

    def test_tracked_identifiers_are_capped(self):
        limiter = _InMemoryRateLimiter()
        limiter.MAX_IDENTIFIERS = 50
        for index in range(500):
            limiter.is_rate_limited(f"ip:{index}", 3)
        assert len(limiter._windows) <= 50


# ---------------------------------------------------------------------------
# 1c. Redis back end (stand-in)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestRedisLimiter:
    async def test_blocks_after_limit(self):
        limiter = RateLimiter(FakeRedis())
        results = [(await limiter.is_rate_limited("ip:a", ANON_LIMITS))[0] for _ in range(5)]
        assert results == [False, False, False, True, True]

    async def test_rejected_requests_are_not_recorded(self):
        redis = FakeRedis()
        limiter = RateLimiter(redis)
        for _ in range(10):
            await limiter.is_rate_limited("ip:a", ANON_LIMITS)
        assert len(redis.store["ratelimit:ip:a:minute"]) == 3
        assert len(redis.store["ratelimit:ip:a:hour"]) == 3
        assert len(redis.store["ratelimit:ip:a:day"]) == 3

    async def test_hour_window_is_enforced(self):
        limiter = RateLimiter(FakeRedis())
        limits = {"per_minute": 100, "per_hour": 2, "per_day": 100}
        results = [await limiter.is_rate_limited("ip:a", limits) for _ in range(3)]
        assert [limited for limited, _ in results] == [False, False, True]
        assert results[2][1]["window"] == "hour"
        assert results[2][1]["retry_after"] > 60

    async def test_burst_is_added_to_the_limit(self):
        limiter = RateLimiter(FakeRedis())
        results = [
            (await limiter.is_rate_limited("ip:a", ANON_LIMITS, burst_allowance=2))[0]
            for _ in range(6)
        ]
        assert results == [False] * 5 + [True]

    async def test_remaining_counts_down(self):
        limiter = RateLimiter(FakeRedis())
        remaining = [
            (await limiter.is_rate_limited("ip:a", ANON_LIMITS))[1]["remaining"] for _ in range(3)
        ]
        assert remaining == [2, 1, 0]

    async def test_concurrent_requests_cannot_exceed_the_limit(self):
        limiter = RateLimiter(FakeRedis())
        limits = {"per_minute": 10, "per_hour": 1000, "per_day": 10000}
        results = await asyncio.gather(
            *[limiter.is_rate_limited("ip:a", limits) for _ in range(50)]
        )
        assert sum(1 for limited, _ in results if not limited) == 10

    async def test_identifiers_are_independent(self):
        limiter = RateLimiter(FakeRedis())
        for _ in range(3):
            await limiter.is_rate_limited("ip:a", ANON_LIMITS)
        assert (await limiter.is_rate_limited("ip:a", ANON_LIMITS))[0] is True
        assert (await limiter.is_rate_limited("ip:b", ANON_LIMITS))[0] is False

    async def test_redis_failure_falls_back_to_memory_and_still_limits(self):
        limiter = RateLimiter(BrokenRedis())
        results = [(await limiter.is_rate_limited("ip:a", ANON_LIMITS))[0] for _ in range(5)]
        assert results == [False, False, False, True, True]

    async def test_reset_clears_the_identifier(self):
        limiter = RateLimiter(FakeRedis())
        for _ in range(4):
            await limiter.is_rate_limited("ip:a", ANON_LIMITS)
        assert await limiter.reset("ip:a") is True
        assert (await limiter.is_rate_limited("ip:a", ANON_LIMITS))[0] is False


@pytest.mark.asyncio
class TestRedisRecovery:
    async def test_unavailable_connection_is_retried_after_the_interval(self, monkeypatch):
        class Pingable:
            def __init__(self):
                self.pings = 0

            async def ping(self):
                self.pings += 1
                return True

        client = Pingable()
        monkeypatch.setattr(redis_manager, "_redis", client)
        redis_manager.mark_unavailable("simulated outage")
        assert redis_manager.is_available is False

        # Inside the interval: no network round trip, still unavailable.
        assert await redis_manager.try_recover() is False
        assert client.pings == 0

        monkeypatch.setattr(
            redis_manager, "_last_check", time.time() - redis_manager.RECOVERY_INTERVAL - 1
        )
        assert await redis_manager.try_recover() is True
        assert client.pings == 1
        assert redis_manager.is_available is True

    async def test_never_connected_manager_does_not_recover(self):
        assert await redis_manager.try_recover() is False


# ---------------------------------------------------------------------------
# 1d. Redis back end (real server)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def real_redis():
    """
    A connection to a real Redis server on the local machine.

    Skipped when no server is reachable.  CI sets REQUIRE_REDIS=1, which
    turns the skip into a failure so the check cannot silently disappear.
    """
    import redis.asyncio as aioredis

    url = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
    client = aioredis.from_url(url, decode_responses=True, socket_connect_timeout=1)
    try:
        await client.ping()
    except Exception as exc:
        await client.close()
        if os.getenv("REQUIRE_REDIS") == "1":
            pytest.fail(f"REQUIRE_REDIS=1 but Redis is not reachable at {url}: {exc}")
        pytest.skip(f"no Redis server reachable at {url}")
    yield client
    await client.close()


@pytest.mark.asyncio
@pytest.mark.integration
class TestRedisLimiterAgainstRealServer:
    async def test_blocks_after_limit(self, real_redis):
        limiter = RateLimiter(real_redis, prefix=f"test:{uuid.uuid4().hex}")
        try:
            results = [
                (await limiter.is_rate_limited("ip:a", ANON_LIMITS))[0] for _ in range(5)
            ]
            assert results == [False, False, False, True, True]
            # The counts live in Redis, so this was not the in-memory fallback.
            assert await real_redis.zcard(limiter._get_key("ip:a", "minute")) == 3
        finally:
            await limiter.reset("ip:a")

    async def test_concurrent_requests_cannot_exceed_the_limit(self, real_redis):
        limiter = RateLimiter(real_redis, prefix=f"test:{uuid.uuid4().hex}")
        limits = {"per_minute": 10, "per_hour": 1000, "per_day": 10000}
        try:
            results = await asyncio.gather(
                *[limiter.is_rate_limited("ip:a", limits) for _ in range(60)]
            )
            assert sum(1 for limited, _ in results if not limited) == 10
            # Rejected requests were taken back out of every window.
            assert await real_redis.zcard(limiter._get_key("ip:a", "minute")) == 10
            assert await real_redis.zcard(limiter._get_key("ip:a", "day")) == 10
        finally:
            await limiter.reset("ip:a")

    async def test_keys_expire(self, real_redis):
        limiter = RateLimiter(real_redis, prefix=f"test:{uuid.uuid4().hex}")
        try:
            await limiter.is_rate_limited("ip:a", ANON_LIMITS)
            ttl = await real_redis.ttl(limiter._get_key("ip:a", "minute"))
            assert 0 < ttl <= 120
        finally:
            await limiter.reset("ip:a")


# ---------------------------------------------------------------------------
# 2. Middleware: which bucket is a request counted in?
# ---------------------------------------------------------------------------


class TestMiddlewareIdentity:
    def test_anonymous_requests_are_limited_by_address(self):
        client = build_app(no_keys)
        assert statuses(client, 5) == [200, 200, 200, 429, 429]

    def test_random_api_key_header_does_not_open_a_new_bucket(self):
        """The original bypass: any X-API-Key value used to get its own bucket."""
        client = build_app(no_keys)
        assert statuses(client, 3) == [200, 200, 200]
        response = client.get("/ping", headers={"X-API-Key": "anything-at-all"})
        assert response.status_code == 429

    def test_rotating_api_key_values_do_not_reset_the_limit(self):
        client = build_app(no_keys)
        codes = [
            client.get("/ping", headers={"X-API-Key": f"bsc_{uuid.uuid4().hex}"}).status_code
            for _ in range(8)
        ]
        assert codes == [200, 200, 200, 429, 429, 429, 429, 429]

    def test_unknown_key_gets_anonymous_limits_not_key_limits(self):
        client = build_app(no_keys)
        response = client.get("/ping", headers={"X-API-Key": "bsc_" + "A" * 43})
        assert response.headers["X-RateLimit-Limit"] == "3"

    def test_valid_key_gets_its_own_bucket_and_tier_limits(self):
        def lookup(raw_key, client_ip):
            return (7, "free") if raw_key == "good-key" else None

        client = build_app(lookup)
        headers = {"X-API-Key": "good-key"}
        first = client.get("/ping", headers=headers)
        assert first.headers["X-RateLimit-Limit"] == "6"
        assert statuses(client, 6, headers=headers) == [200] * 5 + [429]
        # The address bucket was not touched by the keyed requests.
        assert statuses(client, 4) == [200, 200, 200, 429]

    def test_bucket_is_named_after_the_key_id_not_the_header_value(self):
        seen = []

        def lookup(raw_key, client_ip):
            return (7, "free")

        client = build_app(lookup)
        original = rate_limit_module._fallback_limiter.is_rate_limited

        def spy(identifier, per_minute, burst=0):
            seen.append(identifier)
            return original(identifier, per_minute, burst)

        rate_limit_module._fallback_limiter.is_rate_limited = spy
        try:
            client.get("/ping", headers={"X-API-Key": "secret-value-one"})
            client.get("/ping", headers={"X-API-Key": "secret-value-two"})
        finally:
            del rate_limit_module._fallback_limiter.is_rate_limited
        assert seen == ["apikey:7", "apikey:7"]

    def test_one_key_shares_a_bucket_across_addresses(self):
        def lookup(raw_key, client_ip):
            return (7, "free")

        headers = {"X-API-Key": "good-key"}
        first = build_app(lookup, peer="198.51.100.10")
        second = build_app(lookup, peer="198.51.100.20")
        assert statuses(first, 6, headers=headers) == [200] * 6
        assert statuses(second, 1, headers=headers) == [429]

    def test_tier_selects_the_limits(self):
        def lookup(raw_key, client_ip):
            return (9, "pro")

        client = build_app(lookup)
        response = client.get("/ping", headers={"X-API-Key": "pro-key"})
        assert response.headers["X-RateLimit-Limit"] == "100"

    def test_lookup_receives_the_resolved_client_address(self):
        calls = []

        def lookup(raw_key, client_ip):
            calls.append((raw_key, client_ip))
            return None

        client = build_app(lookup, peer="198.51.100.10")
        client.get("/ping", headers={"X-API-Key": "k", "X-Forwarded-For": "203.0.113.5"})
        assert calls == [("k", "198.51.100.10")]

    def test_failing_lookup_limits_by_address(self):
        def lookup(raw_key, client_ip):
            raise RuntimeError("database is down")

        client = build_app(lookup)
        assert statuses(client, 5, headers={"X-API-Key": "k"}) == [200, 200, 200, 429, 429]

    def test_spoofed_forwarded_for_does_not_reset_the_limit(self):
        """No trusted proxy is configured, so the header is ignored."""
        client = build_app(no_keys)
        codes = [
            client.get("/ping", headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code
            for i in range(8)
        ]
        assert codes == [200, 200, 200, 429, 429, 429, 429, 429]

    def test_forwarded_for_from_untrusted_peer_is_ignored(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXIES", ["10.0.0.1"])
        client = build_app(no_keys, peer="198.51.100.10")
        codes = [
            client.get("/ping", headers={"X-Forwarded-For": f"203.0.113.{i}"}).status_code
            for i in range(5)
        ]
        assert codes == [200, 200, 200, 429, 429]

    def test_clients_behind_a_trusted_proxy_are_limited_separately(self, monkeypatch):
        monkeypatch.setattr(settings, "TRUSTED_PROXIES", ["10.0.0.1"])
        client = build_app(no_keys, peer="10.0.0.1")
        alice = {"X-Forwarded-For": "203.0.113.5"}
        bob = {"X-Forwarded-For": "203.0.113.6"}
        assert statuses(client, 4, headers=alice) == [200, 200, 200, 429]
        assert statuses(client, 4, headers=bob) == [200, 200, 200, 429]

    def test_client_cannot_spoof_through_a_trusted_proxy(self, monkeypatch):
        """
        Behind a proxy the client controls everything left of the entry the
        proxy appended.  Changing that part must not change the bucket.
        """
        monkeypatch.setattr(settings, "TRUSTED_PROXIES", ["10.0.0.1"])
        client = build_app(no_keys, peer="10.0.0.1")
        codes = [
            client.get(
                "/ping", headers={"X-Forwarded-For": f"192.0.2.{i}, 203.0.113.5"}
            ).status_code
            for i in range(5)
        ]
        assert codes == [200, 200, 200, 429, 429]

    def test_exempt_paths_are_not_limited(self):
        client = build_app(no_keys)
        assert [client.get("/health").status_code for _ in range(10)] == [200] * 10

    def test_exemption_is_an_exact_match(self):
        client = build_app(no_keys)
        codes = [client.get("/health/../ping").status_code for _ in range(5)]
        assert codes.count(429) == 2

    def test_metrics_is_not_exempt(self):
        """
        /metrics validates an API key.  If it were exempt, it could be used
        to try keys without ever being limited.
        """
        assert "/metrics" not in RateLimitMiddleware.EXEMPT_PATHS

    def test_ipv6_addresses_in_one_64_share_a_bucket(self):
        """A client that owns a /64 cannot get a new allowance per address."""
        codes = [
            build_app(no_keys, peer=f"2001:db8:1:2::{index:x}").get("/ping").status_code
            for index in range(1, 6)
        ]
        assert codes == [200, 200, 200, 429, 429]

    def test_ipv6_addresses_in_different_64s_are_separate(self):
        for index in range(1, 6):
            client = build_app(no_keys, peer=f"2001:db8:1:{index:x}::1")
            assert client.get("/ping").status_code == 200

    @pytest.mark.parametrize(
        "address,bucket",
        [
            ("203.0.113.5", "203.0.113.5"),
            ("2001:db8:1:2:3:4:5:6", "2001:db8:1:2::/64"),
            ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
            ("::ffff:203.0.113.5", "203.0.113.5"),
            ("::1", "::/64"),
            ("unknown", "unknown"),
        ],
    )
    def test_address_bucket(self, address, bucket):
        assert address_bucket(address) == bucket

    @pytest.mark.parametrize("host", ["x/health?", "x/health#", "x/docs?", "x/redoc?"])
    def test_host_header_cannot_make_a_request_look_exempt(self, host):
        """
        ``request.url`` is rebuilt from the Host header.  With
        ``Host: x/health?`` its path reads ``/health`` while the request is
        routed to ``/ping``, so the exemption check must not use it.
        """
        client = build_app(no_keys)
        codes = [client.get("/ping", headers={"Host": host}).status_code for _ in range(5)]
        assert codes.count(200) <= 3
        assert codes[-1] != 200

    def test_limited_response_shape(self):
        client = build_app(no_keys)
        statuses(client, 3)
        response = client.get("/ping")
        assert response.status_code == 429
        body = response.json()
        assert body["error"] == "rate_limit_exceeded"
        assert body["limit"] == 3
        assert body["window"] == "minute"
        assert int(response.headers["Retry-After"]) >= 1
        assert response.headers["X-RateLimit-Remaining"] == "0"

    def test_disabled_middleware_does_not_limit(self, monkeypatch):
        monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", False)
        client = build_app(no_keys)
        assert statuses(client, 10) == [200] * 10


# ---------------------------------------------------------------------------
# 3. The real application
# ---------------------------------------------------------------------------


@pytest.fixture
def real_app_client(db_session, test_engine, monkeypatch):
    """
    The real FastAPI app, seen from a fixed public address, using the test
    database both for the endpoints and for the limiter's key lookup.
    """
    from sqlalchemy.orm import sessionmaker

    import app.core.database as database
    from app.core.database import get_db
    from app.main import app as fastapi_app

    monkeypatch.setattr(
        database, "SessionLocal", sessionmaker(autocommit=False, autoflush=False, bind=test_engine)
    )
    previous = dict(fastapi_app.dependency_overrides)
    fastapi_app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(PeerAddress(fastapi_app, "198.51.100.77"))
    finally:
        fastapi_app.dependency_overrides.clear()
        fastapi_app.dependency_overrides.update(previous)


class TestRealApplication:
    def test_rate_limit_middleware_is_installed(self):
        from app.main import app as fastapi_app

        installed = [middleware.cls for middleware in fastapi_app.user_middleware]
        assert RateLimitMiddleware in installed

    def test_anonymous_requests_hit_the_limit(self, real_app_client):
        codes = [real_app_client.get("/api/v1/scans").status_code for _ in range(5)]
        assert codes == [200, 200, 200, 429, 429]

    def test_random_key_header_cannot_bypass_the_limit(self, real_app_client):
        for _ in range(3):
            assert real_app_client.get("/api/v1/scans").status_code == 200
        response = real_app_client.get("/api/v1/scans", headers={"X-API-Key": "bsc_made_up"})
        assert response.status_code == 429

    def test_rotating_key_values_cannot_bypass_the_limit(self, real_app_client):
        codes = [
            real_app_client.get(
                "/api/v1/scans", headers={"X-API-Key": f"bsc_{uuid.uuid4().hex}"}
            ).status_code
            for _ in range(8)
        ]
        # The first three reach the endpoint, which refuses the unknown key.
        assert codes == [401, 401, 401, 429, 429, 429, 429, 429]

    def test_spoofed_forwarded_for_cannot_bypass_the_limit(self, real_app_client):
        codes = [
            real_app_client.get(
                "/api/v1/scans", headers={"X-Forwarded-For": f"203.0.113.{i}"}
            ).status_code
            for i in range(8)
        ]
        assert codes == [200, 200, 200, 429, 429, 429, 429, 429]

    def test_stored_key_gets_key_limits(self, real_app_client, api_key_headers):
        codes = [
            real_app_client.get("/api/v1/scans", headers=api_key_headers).status_code
            for _ in range(8)
        ]
        assert codes == [200] * 6 + [429, 429]

    def test_revoked_key_falls_back_to_the_address_bucket(
        self, real_app_client, api_key, db_session
    ):
        from app.core.auth import revoke_api_key

        raw_key, model = api_key
        revoke_api_key(db_session, model.id)
        codes = [
            real_app_client.get("/api/v1/scans", headers={"X-API-Key": raw_key}).status_code
            for _ in range(5)
        ]
        assert codes == [401, 401, 401, 429, 429]

    def test_metrics_requests_are_counted(self, real_app_client):
        """Key guesses against /metrics run into the limit like any other request."""
        codes = [
            real_app_client.get(
                "/metrics", headers={"X-API-Key": f"bsc_{uuid.uuid4().hex}"}
            ).status_code
            for _ in range(5)
        ]
        assert codes == [401, 401, 401, 429, 429]

    def test_limited_response_carries_cors_and_security_headers(self, real_app_client):
        """
        The limiter sits inside the CORS and security header middleware.  A
        browser client therefore sees the 429 and not a CORS error.
        """
        origin = settings.CORS_ORIGINS[0]
        for _ in range(3):
            assert real_app_client.get("/api/v1/scans", headers={"Origin": origin}).status_code == 200

        response = real_app_client.get("/api/v1/scans", headers={"Origin": origin})

        assert response.status_code == 429
        assert response.headers["Access-Control-Allow-Origin"] == origin
        assert int(response.headers["Retry-After"]) >= 1
        for header in (
            "X-Frame-Options",
            "X-Content-Type-Options",
            "Referrer-Policy",
            "Content-Security-Policy",
            "Permissions-Policy",
            "X-Request-ID",
        ):
            assert header in response.headers, header

    def test_preflight_requests_are_not_counted(self, real_app_client):
        """The CORS middleware answers a preflight before it reaches the limiter."""
        origin = settings.CORS_ORIGINS[0]
        preflight = {"Origin": origin, "Access-Control-Request-Method": "POST"}
        for _ in range(6):
            assert real_app_client.options("/api/v1/scan", headers=preflight).status_code == 200
        codes = [real_app_client.get("/api/v1/scans").status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]

    def test_host_header_cannot_bypass_the_limit(self, real_app_client):
        codes = [
            real_app_client.get("/api/v1/scans", headers={"Host": "x/health?"}).status_code
            for _ in range(5)
        ]
        assert codes.count(200) <= 3
        assert codes[-1] != 200

    def test_scan_endpoint_is_limited(self, real_app_client):
        payload = {"source_code": VALID_SOL, "contract_name": "Limited"}
        codes = [real_app_client.post("/api/v1/scan", json=payload).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
