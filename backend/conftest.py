"""
Root conftest.py — sets test environment variables BEFORE any app module is imported.

This MUST run before anything triggers `from app.core.config import settings`,
because settings = get_settings() executes at module-import time.
"""

import os

# Set test environment variables before any imports
os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ.setdefault("SECRET_KEY", "test-secret-key-for-testing-1234567890")
os.environ.setdefault("JWT_SECRET_KEY", "test-jwt-secret-key-testing-1234567890")
os.environ.setdefault("ENVIRONMENT", "testing")
os.environ.setdefault("TESTING", "True")
os.environ.setdefault("DEBUG", "false")
# The rate limiter stays switched on for the whole suite so every request in
# every test passes through it.  The default limits are raised so unrelated
# tests are not throttled; tests of the limiter itself lower them again.
os.environ.setdefault("RATE_LIMIT_ENABLED", "true")
os.environ.setdefault("RATE_LIMIT_PER_MINUTE", "100000")
os.environ.setdefault("RATE_LIMIT_PER_HOUR", "1000000")
os.environ.setdefault("RATE_LIMIT_PER_DAY", "10000000")
os.environ.setdefault("API_KEY_RATE_LIMIT_PER_MINUTE", "100000")
os.environ.setdefault("API_KEY_RATE_LIMIT_PER_HOUR", "1000000")
os.environ.setdefault("API_KEY_RATE_LIMIT_PER_DAY", "10000000")
os.environ.setdefault("LOG_FILE_ENABLED", "false")

# Clear the lru_cache on get_settings in case it was already called
try:
    from app.core.config import get_settings
    get_settings.cache_clear()
except Exception:
    pass
