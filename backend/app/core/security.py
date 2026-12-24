"""
BlockScope Security Middleware
Response security headers, upload validation, input normalisation, request
logging and CORS setup.
"""

import re
from pathlib import Path
from typing import Callable, List, Optional

from app.core.config import settings
from app.core.network import get_client_ip
from fastapi import Request, Response, UploadFile
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.types import ASGIApp

# ==================== Security Headers Middleware ====================


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """
    Add security headers to all responses.
    """

    def __init__(self, app: ASGIApp):
        super().__init__(app)

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Add security headers to response"""
        response = await call_next(request)

        # The routed path, not request.url.path: the latter is rebuilt from
        # the Host header, which the client controls.
        path = request.scope["path"]
        docs_request = path.startswith("/docs") or path.startswith("/redoc")

        # Prevent clickjacking attacks
        response.headers["X-Frame-Options"] = "DENY"

        # Prevent MIME type sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"

        # Switch off the legacy browser XSS filter.  Current browsers have
        # removed it, and its blocking mode could be turned against a page in
        # the ones that still have it, so the OWASP Secure Headers Project
        # recommends "0" over "1; mode=block".
        response.headers["X-XSS-Protection"] = "0"

        # Referrer policy
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"

        # Content Security Policy
        csp_directives = ["default-src 'self'"]
        if docs_request:
            csp_directives.extend(
                [
                    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net",
                    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net",
                    "img-src 'self' data: https://fastapi.tiangolo.com https:",
                    "font-src 'self' data: https://cdn.jsdelivr.net",
                    "connect-src 'self' https://cdn.jsdelivr.net",
                ]
            )
        else:
            csp_directives.extend(
                [
                    "script-src 'self' 'unsafe-inline' 'unsafe-eval'",
                    "style-src 'self' 'unsafe-inline'",
                    "img-src 'self' data: https:",
                    "font-src 'self' data:",
                    "connect-src 'self'",
                ]
            )
        csp_directives.extend(
            [
                "frame-ancestors 'none'",
                "base-uri 'self'",
                "form-action 'self'",
            ]
        )
        response.headers["Content-Security-Policy"] = "; ".join(csp_directives)

        # Strict Transport Security (HTTPS only)
        if request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = (
                "max-age=31536000; includeSubDomains; preload"
            )

        # Permissions Policy (formerly Feature Policy)
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"

        # The "Server" header cannot be removed here: uvicorn adds it after
        # the application has sent its response.  uvicorn is started with
        # --no-server-header instead.

        return response


# ==================== File Validation ====================


class FileValidator:
    """
    Validate uploaded files for security.
    Checks file size, extension, MIME type, and content.
    """

    def __init__(
        self, max_size: int = settings.MAX_UPLOAD_SIZE, allowed_extensions: List[str] = None
    ):
        self.max_size = max_size
        self.allowed_extensions = allowed_extensions or settings.ALLOWED_EXTENSIONS

    def validate_filename(self, filename: str) -> tuple[bool, Optional[str]]:
        """
        Validate filename for security issues.

        Args:
            filename: Filename to validate

        Returns:
            tuple: (is_valid, error_message)
        """
        # Check length
        if len(filename) > settings.MAX_FILENAME_LENGTH:
            return False, f"Filename too long (max {settings.MAX_FILENAME_LENGTH} chars)"

        # Check for path traversal attempts
        if ".." in filename or "/" in filename or "\\" in filename:
            return False, "Invalid filename: path traversal detected"

        # Check for null bytes
        if "\x00" in filename:
            return False, "Invalid filename: null byte detected"

        # Check for suspicious characters
        if re.search(r'[<>:"|?*]', filename):
            return False, "Invalid filename: contains illegal characters"

        # Check extension
        ext = Path(filename).suffix.lower()
        if ext not in self.allowed_extensions:
            return False, f"Invalid file type. Allowed: {', '.join(self.allowed_extensions)}"

        return True, None

    def validate_size(self, file: UploadFile) -> tuple[bool, Optional[str]]:
        """
        Validate file size.

        Args:
            file: Uploaded file

        Returns:
            tuple: (is_valid, error_message)
        """
        # Check size if available.
        # BUG-002 fix: use `file.size is not None` instead of `file.size` so that
        # an empty file (size == 0, which is falsy) is not silently skipped.
        if hasattr(file, "size") and file.size is not None:
            if file.size == 0:
                return False, "File is empty. Please upload a valid Solidity contract."
            if file.size > self.max_size:
                max_mb = self.max_size / (1024 * 1024)
                return False, f"File too large (max {max_mb:.1f}MB)"

        return True, None

    def validate_mime_type(self, file: UploadFile) -> tuple[bool, Optional[str]]:
        """
        Validate MIME type.

        Args:
            file: Uploaded file

        Returns:
            tuple: (is_valid, error_message)
        """
        # Check MIME type if available
        if file.content_type:
            # Solidity files should be text/plain or application/octet-stream
            allowed_mimes = ["text/plain", "application/octet-stream"]
            if file.content_type not in allowed_mimes:
                return False, f"Invalid MIME type: {file.content_type}"

        return True, None

    async def validate_content(self, file: UploadFile) -> tuple[bool, Optional[str]]:
        """
        Validate file content for malicious code.

        Args:
            file: Uploaded file

        Returns:
            tuple: (is_valid, error_message)
        """
        try:
            # Read first chunk to check content
            content = await file.read(8192)  # Read first 8KB
            await file.seek(0)  # Reset file pointer

            # Check for null bytes (binary file)
            if b"\x00" in content:
                return False, "Invalid file: appears to be binary"

            # Try to decode as text
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                return False, "Invalid file encoding: not valid UTF-8 text"

            # Check for suspicious patterns (basic check)
            suspicious_patterns = [
                r"<script[^>]*>",  # JavaScript
                r"eval\s*\(",  # Eval calls
                r"exec\s*\(",  # Exec calls
                r"\$\(.*\)",  # jQuery
            ]

            for pattern in suspicious_patterns:
                if re.search(pattern, text, re.IGNORECASE):
                    return False, f"Suspicious content detected: {pattern}"

            return True, None

        except Exception as e:
            return False, f"Error validating content: {str(e)}"

    async def validate_file(self, file: UploadFile) -> tuple[bool, Optional[str]]:
        """
        Perform all validations on uploaded file.

        Args:
            file: Uploaded file

        Returns:
            tuple: (is_valid, error_message)
        """
        # Validate filename
        is_valid, error = self.validate_filename(file.filename)
        if not is_valid:
            return False, error

        # Validate size
        is_valid, error = self.validate_size(file)
        if not is_valid:
            return False, error

        # Validate MIME type
        is_valid, error = self.validate_mime_type(file)
        if not is_valid:
            return False, error

        # Validate content
        is_valid, error = await self.validate_content(file)
        if not is_valid:
            return False, error

        return True, None


# ==================== Input Sanitization ====================


class InputSanitizer:
    """
    Normalise user-supplied strings before they are stored.

    This strips control characters and reduces file names to a safe base
    name.  It does not escape HTML: responses are JSON, and escaping for
    display is the job of whatever renders them.
    """

    @staticmethod
    def sanitize_string(text: str, max_length: Optional[int] = None) -> str:
        """
        Sanitize string input.

        Args:
            text: Input text
            max_length: Maximum allowed length

        Returns:
            str: Sanitized text
        """
        if not text:
            return ""

        # Trim whitespace
        text = text.strip()

        # Enforce max length
        if max_length and len(text) > max_length:
            text = text[:max_length]

        # Remove null bytes
        text = text.replace("\x00", "")

        # Remove control characters except newline and tab
        text = "".join(char for char in text if ord(char) >= 32 or char in "\n\t")

        return text

    @staticmethod
    def sanitize_filename(filename: str) -> str:
        """
        Sanitize filename to prevent path traversal.

        Args:
            filename: Input filename

        Returns:
            str: Safe filename
        """
        # Get basename only (no path)
        filename = Path(filename).name

        # Remove dangerous characters
        filename = re.sub(r"[^\w\s.-]", "", filename)

        # Remove multiple dots
        filename = re.sub(r"\.+", ".", filename)

        # Limit length
        if len(filename) > 255:
            name, ext = Path(filename).stem, Path(filename).suffix
            filename = name[: 255 - len(ext)] + ext

        return filename


# ==================== Request Logging Middleware ====================


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    """
    Log all requests for security auditing.
    """

    def __init__(self, app: ASGIApp):
        super().__init__(app)

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Log request details"""
        import logging
        import time

        logger = logging.getLogger("blockscope.requests")

        # Record start time
        start_time = time.time()

        # Client address: X-Forwarded-For is only read from trusted proxies,
        # so a caller cannot write an arbitrary address into the log.
        client_ip = get_client_ip(request)

        # Process request
        try:
            response = await call_next(request)

            # Calculate duration
            duration = time.time() - start_time

            # Log successful request
            if settings.LOG_REQUESTS:
                logger.info(
                    f"{request.method} {request.url.path} - "
                    f"Status: {response.status_code} - "
                    f"IP: {client_ip} - "
                    f"Duration: {duration:.3f}s"
                )

            return response

        except Exception as e:
            # Calculate duration
            duration = time.time() - start_time

            # Log error
            logger.error(
                f"{request.method} {request.url.path} - "
                f"Error: {str(e)} - "
                f"IP: {client_ip} - "
                f"Duration: {duration:.3f}s"
            )
            raise


# ==================== Helper Functions ====================


def setup_cors(app) -> None:
    """
    Configure CORS middleware.

    Args:
        app: FastAPI application
    """
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=settings.CORS_ALLOW_CREDENTIALS,
        allow_methods=settings.CORS_ALLOW_METHODS,
        allow_headers=settings.CORS_ALLOW_HEADERS,
        max_age=settings.CORS_MAX_AGE,
    )


def setup_security_middleware(app) -> None:
    """
    Setup all security middleware.

    Each ``add_middleware`` call wraps the middleware added before it, so
    the security headers end up outermost.  They are therefore also set on
    responses that an inner layer produces itself: CORS preflight answers
    and, with the limiter added before this function is called, 429s.

    Args:
        app: FastAPI application
    """
    # CORS
    setup_cors(app)

    # Request logging
    if settings.LOG_REQUESTS:
        app.add_middleware(RequestLoggingMiddleware)

    # Security headers, outermost
    app.add_middleware(SecurityHeadersMiddleware)
