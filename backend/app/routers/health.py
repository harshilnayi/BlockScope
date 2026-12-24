import logging
import shutil
import time
from pathlib import Path

try:
    import psutil as _psutil
    _PSUTIL_AVAILABLE = True
except ImportError:  # pragma: no cover
    _psutil = None  # type: ignore[assignment]
    _PSUTIL_AVAILABLE = False

try:
    import redis as _redis_module
    _REDIS_AVAILABLE = True
except ImportError:  # pragma: no cover
    _redis_module = None  # type: ignore[assignment]
    _REDIS_AVAILABLE = False

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy import text
from app.core.database import engine

from app.core.config import settings  # type: ignore[no-redef]

router = APIRouter(prefix="/health", tags=["health"])

logger = logging.getLogger("blockscope.health")

startup_complete = False


# ── CHECKS ────────────────────────────────────────────────────────────────────

def check_database():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


def check_redis():
    if not _REDIS_AVAILABLE:
        return {"status": "unavailable", "detail": "redis package not installed"}

    # Prefer the centralized RedisManager (non-blocking, already connected)
    try:
        from app.core.redis import redis_manager

        if redis_manager.is_available:
            return {
                "status": "ok",
                **{k: v for k, v in redis_manager.stats.items() if k != "connected"},
            }
        else:
            conn_status = redis_manager.connection_status
            if conn_status["initialized"]:
                # Manager exists but not available — last error is informative
                return {
                    "status": "error",
                    "detail": conn_status["last_error"] or "Redis unreachable",
                }
    except Exception:
        pass  # Fall through to legacy sync check

    # Fallback: sync check (used when RedisManager hasn't been initialized yet)
    rate_limit_enabled = getattr(settings, "RATE_LIMIT_ENABLED", False)
    testing = getattr(settings, "TESTING", False)
    if not rate_limit_enabled and not testing:
        return {"status": "disabled"}

    try:
        redis_url = getattr(settings, "REDIS_URL", None) or getattr(
            settings, "redis_url_str", "redis://localhost:6379"
        )
        redis_password = getattr(settings, "REDIS_PASSWORD", None) or None
        connect_timeout = getattr(settings, "REDIS_SOCKET_CONNECT_TIMEOUT", 2)

        r = _redis_module.from_url(
            redis_url,
            password=redis_password,
            socket_connect_timeout=connect_timeout,
        )
        r.ping()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detail": str(e)}


def check_disk():
    # Use Path(__file__).anchor so the check targets the correct drive root
    # on Windows (e.g. "C:\\") and non-root Linux deployments, rather than
    # hard-coding "/" which can give misleading results on multi-drive setups.
    disk_root = Path(__file__).anchor
    usage = shutil.disk_usage(disk_root)
    percent_used = round((usage.used / usage.total) * 100, 1)
    free_gb = round(usage.free / (1024 ** 3), 2)
    status = "ok" if percent_used < 85 else "warning" if percent_used < 95 else "critical"
    return {"status": status, "percent_used": percent_used, "free_gb": free_gb, "path": disk_root}


def check_memory():
    if not _PSUTIL_AVAILABLE:
        return {"status": "unavailable", "detail": "psutil package not installed"}
    mem = _psutil.virtual_memory()
    percent_used = mem.percent
    available_mb = round(mem.available / (1024 ** 2), 1)
    status = "ok" if percent_used < 80 else "warning" if percent_used < 95 else "critical"
    return {"status": status, "percent_used": percent_used, "available_mb": available_mb}


def check_response_time():
    """Measure interpreter responsiveness with a lightweight in-process operation.

    Note: this intentionally benchmarks Python interpreter speed (sum of a
    small range) rather than making an outbound HTTP call, to avoid circular
    dependencies and network noise in the health check.  It is a proxy for
    "is the process severely CPU-starved" rather than end-to-end API latency.
    For true latency measurement use the /api/v1/performance endpoint.
    """
    start = time.time()

    # Lightweight CPU-bound work (no external calls, no I/O).
    _ = sum(range(1000))

    elapsed_ms = round((time.time() - start) * 1000, 2)

    if elapsed_ms < 500:
        status = "healthy"
    elif elapsed_ms <= 1000:
        status = "warning"
    else:
        status = "critical"

    return {"response_time_ms": elapsed_ms, "status": status}


# ── ENDPOINTS ─────────────────────────────────────────────────────────────────

@router.get("/live")
def liveness():
    return {"status": "alive"}


@router.get("")
def health():
    db = check_database()
    redis_status = check_redis()

    overall_status = "healthy"
    rate_limit_enabled = getattr(settings, "RATE_LIMIT_ENABLED", False)
    testing = getattr(settings, "TESTING", False)
    redis_required = rate_limit_enabled and not testing
    if db["status"] == "error" or (redis_required and redis_status["status"] != "ok"):
        overall_status = "degraded"

    return {
        "status": overall_status,
        "version": settings.APP_VERSION,
        "database": db["status"],
        "redis": redis_status["status"],
    }


def _statuses_only(checks: dict) -> dict:
    """
    Reduce each check result to its status.

    The health endpoints need no key.  Exception text from the database or
    Redis driver (host names, ports) and disk and memory figures are written
    to the log and left out of the response.
    """
    return {name: {"status": result["status"]} for name, result in checks.items()}


@router.get("/ready")
def readiness():
    db = check_database()
    r = check_redis()
    disk = check_disk()
    memory = check_memory()
    response_time = check_response_time()

    checks = {
        "database": db,
        "redis": r,
        "disk": disk,
        "memory": memory,
        "response_time": response_time,
    }

    rate_limit_enabled = getattr(settings, "RATE_LIMIT_ENABLED", False)
    testing = getattr(settings, "TESTING", False)
    critical = (
        db["status"] == "error"
        or (rate_limit_enabled and not testing and r["status"] != "ok")
        or disk["status"] == "critical"
        or memory["status"] == "critical"
        or response_time["status"] == "critical"
    )

    for name, result in checks.items():
        if result["status"] not in ("ok", "healthy", "disabled"):
            logger.warning("Readiness check %s: %s", name, result)

    if critical:
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready", "checks": _statuses_only(checks)},
        )

    return {"status": "ready", "checks": _statuses_only(checks)}


@router.get("/startup")
def startup():
    if startup_complete:
        return {"status": "started"}
    return JSONResponse(status_code=503, content={"status": "starting"})
