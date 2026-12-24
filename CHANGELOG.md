# Changelog

## Unreleased

Security

- Rate limiter: a request is counted per API key only if the key validates;
  every other request is counted per client address. Before, any value in
  the `X-API-Key` header opened a new bucket with raised limits.
- `X-Forwarded-For` is read only from proxies listed in `TRUSTED_PROXIES`.
  uvicorn is started with `--no-proxy-headers`.
- The Redis limiter records and counts a request in one transaction.
- A scan created with an API key is visible only to that key and can be
  deleted only by it. Scans created without a key remain public.
- `/metrics`, `/api/v1/info`, `/api/v1/performance` and
  `/api/v1/cache/invalidate` require a valid key unless `DEBUG=True`.
- An invalid API key is answered with 401 on the scan and operator
  endpoints instead of being ignored.
- Per-key IP allow-lists are enforced.
- Request metrics are labelled by route template instead of raw path.
- Rate limiter: the exemption for `/health` and the docs pages was decided
  on `request.url.path`, which Starlette builds from the Host header.
  `Host: x/health?` exempted any request. The routed path is used now.
- Rate limiter: `/metrics` is no longer exempt, and IPv6 clients are counted
  per /64 network instead of per address.
- FastAPI 0.109.0 to 0.168.4, Starlette to 1.11.2, python-multipart 0.0.6 to
  0.0.37, pydantic to 2.14.4, python-dotenv to 1.2.4, requests to 2.34.2.
  This closes CVE-2024-24762 (a crafted Content-Type header blocked the
  event loop) and later advisories for the same packages.
- Request bodies over `MAX_REQUEST_BODY_SIZE` (default 6 MB) are refused
  with 413 while they are received.
- 429 responses and CORS preflight answers carry the security headers, and
  429 responses carry the CORS headers.
- `/health/ready` and `/api/v1/cache/invalidate` no longer return exception
  text; `/health/ready` no longer returns disk and memory figures.
- `/openapi.json` is not served when `ENABLE_API_DOCS=False`.
- uvicorn is started with `--no-server-header`.
- The application no longer starts if its settings, key checks, rate limiter
  or security middleware cannot be imported.

Fixed

- API keys could not be used with a database built from the migrations: no
  migration created `api_keys`, and keys with an expiry date caused a 500.
  Migration `0003` adds the table and `scans.api_key_id`.
- Slither's detectors were never run, so Slither produced no findings.
- A Slither result larger than about 64 KB (roughly 55 findings) was
  reported as a timeout after `SLITHER_TIMEOUT` seconds and dropped.
- A scan ID above the 32-bit range caused a 500; it is refused with 422.
- The application could not be started twice in one process.
- `docker compose up` works from a fresh clone and applies migrations.

Changed

- The summary of a scan without findings is `No findings` instead of
  `No vulnerabilities found - SAFE [OK]`, and ends with
  `(Slither did not run; pattern checks only)` when Slither gave no result.
- `X-XSS-Protection` is sent as `0`.
- The gauge `blockscope_active_authenticated_requests` is renamed to
  `blockscope_active_requests_with_api_key_header`; it counts requests that
  carry the header, whether or not the key is valid.

Added

- `python -m app.manage` to create, list and revoke API keys.
- `scripts/smoke_test.py`.

Removed

- Settings and pinned packages for features that were never implemented
  (JWT, password hashing, e-mail, Celery, Sentry, admin account and others).
  `SECRET_KEY` and `JWT_SECRET_KEY` are no longer required.
- Unused helpers (`sanitize_html`, `SQLValidator`, the `@rate_limit`
  decorator, `app/core/settings.py`) and the empty `ml` package.
- Documents that described features the code does not have.
- `backend/analysis/tests` and `backend/cli/tests`, which were excluded from
  the test run and did not pass.

## 1.0.0 - 2026-05-20

The state of `main` before the changes above: FastAPI backend with scan
endpoints, SQLAlchemy models and Alembic migrations for scans and findings,
five source pattern checks, a Slither wrapper that compiled contracts
without running detectors, Redis-backed caching and rate limiting, a React
frontend, Docker images and Compose files.
