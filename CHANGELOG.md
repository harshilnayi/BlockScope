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
- An invalid API key is answered with 401 instead of being ignored.
- Per-key IP allow-lists are enforced.
- Request metrics are labelled by route template instead of raw path.

Fixed

- API keys could not be used with a database built from the migrations: no
  migration created `api_keys`, and keys with an expiry date caused a 500.
  Migration `0003` adds the table and `scans.api_key_id`.
- Slither's detectors were never run, so Slither produced no findings.
- The application could not be started twice in one process.
- `docker compose up` works from a fresh clone and applies migrations.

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

## 1.0.0 - 2026-05-20

The state of `main` before the changes above: FastAPI backend with scan
endpoints, SQLAlchemy models and Alembic migrations for scans and findings,
five source pattern checks, a Slither wrapper that compiled contracts
without running detectors, Redis-backed caching and rate limiting, a React
frontend, Docker images and Compose files.
