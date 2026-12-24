"""
BlockScope Configuration Module
Handles all environment variables with validation using Pydantic Settings
"""

import ipaddress
import os
from functools import lru_cache
from typing import List, Optional

from pydantic import Field, RedisDsn, conint, validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """
    Application settings with environment variable validation.

    Values come from environment variables, then from ``.env.development``
    and ``.env`` in the working directory.  Only ``DATABASE_URL`` is
    required.  Every field here is read somewhere in the application;
    unknown variables are ignored.
    """

    # ==================== Application Settings ====================
    APP_NAME: str = Field(default="BlockScope", description="Application name")
    APP_VERSION: str = Field(default="1.0.0", description="Application version")
    ENVIRONMENT: str = Field(
        default="development", description="Environment: development, staging, production"
    )
    DEBUG: bool = Field(default=False, description="Debug mode")
    LOG_LEVEL: str = Field(
        default="INFO", description="Logging level: DEBUG, INFO, WARNING, ERROR, CRITICAL"
    )

    @validator("ENVIRONMENT")
    def validate_environment(cls, v):
        """Ensure environment is one of allowed values"""
        allowed = ["development", "testing", "staging", "production"]
        if v not in allowed:
            raise ValueError(f"ENVIRONMENT must be one of {allowed}")
        return v

    @validator("LOG_LEVEL")
    def validate_log_level(cls, v):
        """Ensure log level is valid"""
        allowed = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
        if v.upper() not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {allowed}")
        return v.upper()

    # ==================== Server Configuration ====================
    # Loopback by default.  The Docker images pass --host 0.0.0.0 to uvicorn.
    HOST: str = Field(default="127.0.0.1", description="Server host")
    PORT: conint(gt=0, lt=65536) = Field(default=8000, description="Server port")

    # ==================== Database Configuration ====================
    DATABASE_URL: str = Field(..., description="Database connection string")  # Required field
    DB_POOL_SIZE: conint(gt=0) = Field(default=20, description="Database pool size")
    DB_MAX_OVERFLOW: conint(ge=0) = Field(default=10, description="Max overflow connections")
    DB_POOL_TIMEOUT: conint(gt=0) = Field(default=30, description="Pool timeout in seconds")
    DB_POOL_RECYCLE: conint(gt=0) = Field(
        default=3600, description="Recycle connections after seconds"
    )
    DB_ECHO: bool = Field(default=False, description="Log SQL statements")

    @validator("DATABASE_URL", pre=True)
    def validate_database_url(cls, v):
        """Ensure database URL is properly formatted"""
        if not v:
            raise ValueError("DATABASE_URL is required")
        if not v.startswith(("postgresql://", "sqlite:///")):
            raise ValueError("DATABASE_URL must be a PostgreSQL or SQLite connection string")
        return v

    # ==================== Redis Configuration ====================
    REDIS_URL: RedisDsn = Field(
        default="redis://localhost:6379/0", description="Redis connection string"
    )
    REDIS_PASSWORD: Optional[str] = Field(default=None, description="Redis password")
    REDIS_MAX_CONNECTIONS: conint(gt=0) = Field(default=50, description="Max Redis connections")
    REDIS_SOCKET_TIMEOUT: conint(gt=0) = Field(default=5, description="Socket timeout")
    REDIS_SOCKET_CONNECT_TIMEOUT: conint(gt=0) = Field(default=5, description="Connection timeout")

    # ==================== API Key Configuration ====================
    API_KEY_HEADER_NAME: str = Field(default="X-API-Key", description="API key header name")
    API_KEY_LENGTH: conint(ge=16, le=64) = Field(default=32, description="API key length")
    API_KEY_PREFIX: str = Field(default="bsc_", description="API key prefix")

    # ==================== CORS Configuration ====================
    CORS_ORIGINS: List[str] = Field(
        default=["http://localhost:5173"], description="Allowed CORS origins"
    )
    CORS_ALLOW_CREDENTIALS: bool = Field(default=True, description="Allow credentials")
    CORS_ALLOW_METHODS: List[str] = Field(
        default=["GET", "POST", "PUT", "DELETE", "OPTIONS"], description="Allowed HTTP methods"
    )
    CORS_ALLOW_HEADERS: List[str] = Field(default=["*"], description="Allowed headers")
    CORS_MAX_AGE: conint(gt=0) = Field(default=3600, description="Preflight cache time")

    @validator("CORS_ORIGINS", pre=True)
    def parse_cors_origins(cls, v):
        """Parse CORS origins from comma-separated string or list"""
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",")]
        return v

    @validator("CORS_ALLOW_METHODS", "CORS_ALLOW_HEADERS", pre=True)
    def parse_cors_lists(cls, v):
        """Parse comma-separated CORS method/header strings into lists."""
        if isinstance(v, str):
            return [item.strip() for item in v.split(",")]
        return v

    @validator("CORS_ORIGINS")
    def validate_cors_origins(cls, v, values):
        """Warn if CORS is too permissive in production"""
        if values.get("ENVIRONMENT") == "production" and "*" in v:
            raise ValueError("CORS_ORIGINS should not contain '*' in production")
        return v

    # ==================== Rate Limiting Configuration ====================
    RATE_LIMIT_ENABLED: bool = Field(default=True, description="Enable rate limiting")
    RATE_LIMIT_PER_MINUTE: conint(gt=0) = Field(
        default=20, description="Rate limit per minute per IP"
    )
    RATE_LIMIT_PER_HOUR: conint(gt=0) = Field(default=100, description="Rate limit per hour per IP")
    RATE_LIMIT_PER_DAY: conint(gt=0) = Field(default=1000, description="Rate limit per day per IP")

    # API Key tier limits
    API_KEY_RATE_LIMIT_PER_MINUTE: conint(gt=0) = Field(
        default=60, description="API key rate limit per minute"
    )
    API_KEY_RATE_LIMIT_PER_HOUR: conint(gt=0) = Field(
        default=500, description="API key rate limit per hour"
    )
    API_KEY_RATE_LIMIT_PER_DAY: conint(gt=0) = Field(
        default=5000, description="API key rate limit per day"
    )
    RATE_LIMIT_BURST: conint(ge=0) = Field(default=10, description="Burst allowance")

    # Reverse proxies whose X-Forwarded-For header is honoured when resolving
    # the client address.  Empty (the default) means the header is ignored
    # and the TCP peer address is used.
    TRUSTED_PROXIES: List[str] = Field(
        default=[],
        description="IP addresses or CIDR ranges of trusted reverse proxies (JSON array)",
    )

    @validator("TRUSTED_PROXIES", pre=True)
    def parse_trusted_proxies(cls, v):
        """Accept a comma-separated string as well as a list."""
        if isinstance(v, str):
            return [item.strip() for item in v.split(",") if item.strip()]
        return v

    @validator("TRUSTED_PROXIES")
    def validate_trusted_proxies(cls, v):
        """Reject entries that are not an IP address or CIDR range."""
        for entry in v:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as exc:
                raise ValueError(
                    f"TRUSTED_PROXIES entry {entry!r} is not an IP address or CIDR range"
                ) from exc
        return v

    # ==================== File Upload Configuration ====================
    MAX_UPLOAD_SIZE: conint(gt=0) = Field(
        default=5242880, description="Maximum file upload size in bytes"  # 5MB
    )
    # Upper bound for any request body, multipart overhead included.  It is
    # enforced while the body is received, before anything is parsed.
    MAX_REQUEST_BODY_SIZE: conint(gt=0) = Field(
        default=6291456, description="Maximum request body size in bytes"  # 6MB
    )
    ALLOWED_EXTENSIONS: List[str] = Field(default=[".sol"], description="Allowed file extensions")
    MAX_FILENAME_LENGTH: conint(gt=0, le=255) = Field(
        default=255, description="Maximum filename length"
    )

    @validator("ALLOWED_EXTENSIONS", pre=True)
    def parse_allowed_extensions(cls, v):
        """Parse allowed extensions from comma-separated string or list"""
        if isinstance(v, str):
            return [ext.strip() for ext in v.split(",")]
        return v

    @validator("ALLOWED_EXTENSIONS")
    def validate_allowed_extensions(cls, v):
        """Ensure extensions start with dot"""
        validated = []
        for ext in v:
            if not ext.startswith("."):
                ext = f".{ext}"
            validated.append(ext.lower())
        return validated

    # ==================== Analysis ====================
    # The Slither wrapper reads SLITHER_TIMEOUT, SLITHER_MAX_CONCURRENT and
    # SLITHER_PARSE_CACHE_SIZE directly from the process environment (see
    # analysis/slither_wrapper.py); they are not settings of this class.
    CACHE_SCAN_RESULTS: bool = Field(default=True, description="Enable result caching")

    # ==================== Logging ====================
    LOG_FILE_ENABLED: bool = Field(default=True, description="Enable log file")
    LOG_FILE_MAX_BYTES: conint(gt=0) = Field(default=10485760, description="Max log file size")
    LOG_FILE_BACKUP_COUNT: conint(ge=0) = Field(default=5, description="Number of backup logs")
    LOG_JSON_FORMAT: bool = Field(default=True, description="Use JSON log format")
    LOG_REQUESTS: bool = Field(default=True, description="Log HTTP requests")

    # ==================== Performance Configuration ====================
    GZIP_MINIMUM_SIZE: conint(ge=0) = Field(
        default=1000, description="Minimum response size to compress"
    )
    DB_STATEMENT_TIMEOUT: conint(gt=0) = Field(
        default=30000, description="Database statement timeout in milliseconds"
    )

    # ==================== Feature Flags ====================
    ENABLE_API_DOCS: bool = Field(default=True, description="Enable API documentation")

    # ==================== Testing ====================
    TESTING: bool = Field(default=False, description="Testing mode")

    # ==================== Settings Config ====================
    model_config = SettingsConfigDict(
        env_file=(".env.development", ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore",
        enable_decoding=False,
    )

    # ==================== Computed Properties ====================
    @property
    def is_development(self) -> bool:
        """Check if running in development"""
        return self.ENVIRONMENT == "development"

    @property
    def is_production(self) -> bool:
        """Check if running in production"""
        return self.ENVIRONMENT == "production"

    @property
    def database_url_sync(self) -> str:
        """Get sync database URL"""
        return str(self.DATABASE_URL)

    @property
    def redis_url_str(self) -> str:
        """Get Redis URL as string"""
        return str(self.REDIS_URL)

    def validate_all(self) -> None:
        """Perform additional validation checks"""
        # Check production-specific requirements
        if self.is_production:
            if self.DEBUG:
                raise ValueError("DEBUG must be False in production")
            if self.ENABLE_API_DOCS:
                print("WARNING: API docs are enabled in production")
            if "*" in self.CORS_ORIGINS:
                raise ValueError("CORS_ORIGINS should not contain '*' in production")


@lru_cache()
def get_settings() -> Settings:
    """
    Get cached settings instance.
    This function uses lru_cache to ensure settings are loaded only once.

    Returns:
        Settings: Validated settings object

    Raises:
        ValueError: If required environment variables are missing or invalid
    """
    try:
        settings = Settings()
        settings.validate_all()
        return settings
    except Exception as e:
        print(f"Configuration Error: {str(e)}")
        print("\nPlease check your environment variables.")
        print("Required variable: DATABASE_URL")
        print(f"\nCurrent ENVIRONMENT: {os.getenv('ENVIRONMENT', 'unknown')}")
        raise


# Export settings instance
settings = get_settings()


# ==================== Helper Functions ====================


def print_config_summary():
    """Print configuration summary (for debugging)"""
    s = settings
    print("\n" + "=" * 60)
    print("BLOCKSCOPE CONFIGURATION SUMMARY")
    print("=" * 60)
    print(f"Environment:      {s.ENVIRONMENT}")
    print(f"Debug Mode:       {s.DEBUG}")
    print(f"API Docs:         {s.ENABLE_API_DOCS}")
    print(
        f"Database:         {s.DATABASE_URL.split('@')[1] if '@' in str(s.DATABASE_URL) else 'configured'}"
    )
    print(
        f"Redis:            {s.REDIS_URL.split('@')[1] if '@' in str(s.REDIS_URL) else 'configured'}"
    )
    print(
        f"CORS Origins:     {', '.join(s.CORS_ORIGINS[:3])}{'...' if len(s.CORS_ORIGINS) > 3 else ''}"
    )
    print(f"Rate Limiting:    {'Enabled' if s.RATE_LIMIT_ENABLED else 'Disabled'}")
    print(f"Log Level:        {s.LOG_LEVEL}")
    print("=" * 60 + "\n")


if __name__ == "__main__":  # pragma: no cover
    # Test configuration loading
    try:
        settings = get_settings()
        print("Configuration loaded successfully.")
        print_config_summary()
    except Exception as e:
        print(f"Configuration failed: {e}")
