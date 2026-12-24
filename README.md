# BlockScope

[![CI](https://github.com/harshilnayi/BlockScope/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/harshilnayi/BlockScope/actions/workflows/ci.yml)
[![Docker Build](https://github.com/harshilnayi/BlockScope/actions/workflows/docker-build.yml/badge.svg?branch=main)](https://github.com/harshilnayi/BlockScope/actions/workflows/docker-build.yml)

BlockScope is a web service that scans Solidity source code and reports
likely vulnerabilities with a severity, a line number and a score. It is a
student project by four people: a FastAPI backend with PostgreSQL and Redis,
and a React frontend.

## What it detects

Findings come from two sources. Both are static: the contract is never
deployed or executed.

### 1. Source pattern checks (always run)

Five regular-expression checks in
[`backend/analysis/source_rules.py`](backend/analysis/source_rules.py). They
need no compiler and work on source that does not compile.

| Title | Severity | What the pattern matches |
|---|---|---|
| Potential Reentrancy | critical | A line with a low-level `.call(` followed, within the next 8 lines, by an assignment to a name such as `balances`, `owner`, `allowance`, `locked` or `status` |
| tx.origin Authentication | high | Any use of `tx.origin` |
| Dangerous Self-Destruct | high | A call to `selfdestruct(` or `suicide(` |
| Delegatecall Usage | high | A `.delegatecall(` member call |
| Unchecked Low-Level Call | medium | A line containing `.call` with no `=`, `require(` or `if (` on the same line |

These are line patterns, not program analysis. They report code that is
safe (any `tx.origin`, any `selfdestruct`) and miss code that is not: of the
ten vulnerable fixture contracts in
[`backend/tests/fixtures/contracts`](backend/tests/fixtures/contracts) they
flag three (`ReentrancyVault.sol`, `TxOriginAuth.sol`, `UnsafeProxy.sol`).
The exact result for every fixture is asserted in
[`backend/tests/test_source_rules.py`](backend/tests/test_source_rules.py).

### 2. Slither detectors (when a compiler is available)

If `solc` is installed and the contract compiles, the backend runs
[Slither](https://github.com/crytic/slither) 0.10.1 in a subprocess and
reports the results of its built-in detectors with High, Medium or Low
impact (68 detectors in that version; for example `reentrancy-eth`,
`tx-origin`, `suicidal`, `unchecked-lowlevel`). Informational and
optimization detectors are not run.

Slither's impact is mapped to BlockScope's severity one level up: High
becomes critical, Medium becomes high, Low becomes medium. The finding title
is Slither's detector name.

If `solc` is missing, the pragma does not match the installed compiler, or
the contract does not compile, the Slither step is skipped, a warning is
logged, and the response contains only the pattern-check findings. The
response does not say which of the two happened.

### Score

`score = max(0, 100 - 10*critical - 5*high - 2*medium - 1*low)`

The same issue can be reported by both sources under different titles (for
example `reentrancy-eth` and `Potential Reentrancy`) and is then counted
twice. A score of 100 means that neither source matched anything. It does
not mean the contract is safe.

## Architecture

The frontend (React, Vite, in `frontend/`) posts source code to the backend
(FastAPI, in `backend/app/`). The scan router validates the input and hands
it to the orchestrator in `backend/analysis/`, which writes the source to a
temp file, runs Slither on it in a child process that is killed on timeout,
runs the pattern checks on the source text, merges both result lists and
computes the score. The router stores the scan in the database through
SQLAlchemy (PostgreSQL in Docker, SQLite for local runs and tests; schema
managed by Alembic) and returns it. Results are cached by source hash in
process memory and, when Redis is reachable, in Redis. Redis also holds the
rate limit counters. Request metrics are exposed in Prometheus format.

## Quick start

### Local, without Docker

Needs Python 3.11, the version CI and the Docker images use. Uses SQLite, so
no database server is required. Redis is
optional: without it the rate limiter falls back to in-process counters and
`/health` reports `"redis": "error"` and `"status": "degraded"`.

```bash
git clone https://github.com/harshilnayi/BlockScope.git
cd BlockScope/backend
python3.11 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env.development   # SQLite database in ./blockscope.db
alembic upgrade head               # create the tables
uvicorn app.main:app --port 8000 --no-proxy-headers --no-server-header
```

To get Slither findings as well, install a compiler once (this downloads
`solc` 0.8.20 from binaries.soliditylang.org into `~/.solc-select`):

```bash
python ../scripts/setup_solc.py 0.8.20
```

Scan a contract:

```bash
curl -s -X POST http://127.0.0.1:8000/api/v1/scan \
  -H "Content-Type: application/json" \
  -d '{"contract_name":"Wallet","source_code":"pragma solidity ^0.8.0; contract Wallet { address owner; function pay(address payable to) public { require(tx.origin == owner); to.transfer(1); } }"}'
```

The response lists a `tx.origin Authentication` finding (and Slither's
`tx-origin` if a compiler is installed). Interactive API documentation is at
`http://127.0.0.1:8000/docs`.

The frontend runs separately and expects the backend on port 8000:

```bash
cd frontend
npm ci --legacy-peer-deps
npm run dev                        # http://localhost:5173
```

### Docker Compose

Needs Docker with the Compose plugin. Starts PostgreSQL, Redis, the backend
(with `solc` 0.8.20, so Slither findings are included) and the frontend. The
backend container applies the database migrations before it starts.

```bash
git clone https://github.com/harshilnayi/BlockScope.git
cd BlockScope
docker compose up -d --build
curl http://127.0.0.1:8000/health
# {"status":"healthy","version":"1.0.0","database":"ok","redis":"ok"}
```

Frontend: `http://localhost:5173`. API documentation:
`http://localhost:8000/docs`.

### Check a running instance

`scripts/smoke_test.py` uses only the standard library. It scans the
vulnerable fixture contract and checks key handling, scan ownership and the
rate limit. The Docker Build workflow runs it against the Compose stack on
every pull request.

```bash
python scripts/smoke_test.py --base-url http://127.0.0.1:8000
```

### Command line

Scans one file without starting the server (run from the repository root,
with the backend requirements installed):

```bash
python -m backend.cli.main scan backend/tests/fixtures/contracts/TxOriginAuth.sol
python -m backend.cli.main scan MyContract.sol -o json
```

## Tests

```bash
pip install -r backend/requirements-dev.txt
python -m pytest backend/tests/        # from the repository root
```

The suite runs on SQLite and needs no services. Coverage of `backend/app`
and `backend/analysis` is measured on every run and the run fails below 80%.

Some tests need something that may not be on your machine and are skipped
with a stated reason when it is missing:

- three rate limiter tests need a Redis server on `localhost:6379`;
- four Slither tests need a working `solc`;
- seven tests in `test_performance.py` need a backend already listening on
  `localhost:8000`;
- one test in `test_scan_helpers.py` covers a fallback that is only active
  when the security modules cannot be imported, and is always skipped.

CI provides Redis and `solc` and sets `REQUIRE_REDIS=1` and
`REQUIRE_SOLC=1`, which turn those skips into failures. The live-server
tests and the fallback test are skipped in CI too.

Linters, as run by CI:

```bash
flake8 backend/app backend/analysis backend/cli backend/alembic scripts \
  --max-line-length=120 \
  --extend-ignore=E203,W503,E402,E722,E501,F541,E731,F401,F841,F811
bandit -r backend/app backend/analysis backend/cli scripts -ll --skip B101
```

The frontend has its own tests: `cd frontend && npx vitest run`.

## API

Base path `/api/v1`. Request and response schemas are in `/docs`.

| Method | Path | Key | Purpose |
|---|---|---|---|
| POST | `/api/v1/scan` | optional | Scan source sent as JSON: `source_code` (10 to 500,000 characters), optional `contract_name` |
| POST | `/api/v1/scan/file` | optional | Scan an uploaded `.sol` file (multipart field `file`, UTF-8, at most 500,000 characters) |
| GET | `/api/v1/scans` | optional | List the caller's scans, newest first (`skip`, `limit` up to 100) |
| GET | `/api/v1/scans/{id}` | optional | One scan with its findings |
| DELETE | `/api/v1/scans/{id}` | required | Delete a scan created with the same key |
| GET | `/health`, `/health/live`, `/health/ready`, `/health/startup` | none | Status of the service, database and Redis |
| GET | `/` | none | Name, version and links |
| GET | `/metrics` | operator | Prometheus metrics |
| GET | `/api/v1/info` | operator | Version, environment and upload limits |
| GET | `/api/v1/performance` | operator | Cache, connection pool and Redis statistics |
| POST | `/api/v1/cache/invalidate` | operator | Empty the analysis caches |

"operator" means a valid API key is required unless the server runs with
`DEBUG=True`. With `DEBUG=True` the server also exposes `/debug/routes` and
`/debug/config`.

A scan response contains `scan_id`, `contract_name`, `vulnerabilities_count`,
`severity_breakdown`, `overall_score`, `summary`, `timestamp` and `findings`;
each finding has `title`, `severity`, `description`, `line_number` and
`recommendation`. The submitted source code is stored but never returned.

## Security design of the API

### API keys

- Keys are sent in the `X-API-Key` header. There are no user accounts,
  passwords, sessions or tokens.
- No HTTP endpoint issues keys. An operator with access to the server
  creates them:

  ```bash
  cd backend
  python -m app.manage create-key --name "ci" [--tier free|pro|enterprise] \
      [--expires-in-days 30] [--allowed-ip 203.0.113.5]
  python -m app.manage list-keys
  python -m app.manage revoke-key 3
  ```

  In Docker: `docker compose exec backend python -m app.manage create-key --name ci`.
- A key is the prefix `bsc_` plus 32 random bytes from `secrets`, URL-safe
  encoded. It is printed once. The database stores its SHA-256 hash, so a
  copy of the `api_keys` table does not contain usable keys. The hash is
  unsalted, which is acceptable only because the keys are random and long.
- A key is valid if its hash is stored, it is active, not revoked, not
  expired and, if it has an IP allow-list, the client address is on it.
- A key that is sent but not valid is answered with 401 on every endpoint.
  It is never treated as "no key".
- All keys are equal apart from their rate limit tier. There are no roles:
  any valid key can read the operator endpoints and empty the caches.

### Who can see a scan

- A scan submitted with a valid key belongs to that key. Only requests with
  the same key can list, read or delete it. Other callers get the same 404
  as for an ID that does not exist.
- A scan submitted without a key has no owner. Anyone can list and read it,
  and scan IDs are sequential, so such scans are effectively public. Nobody
  can delete them through the API. The frontend sends no key, so every scan
  made in the browser is of this kind.

### Rate limiting

Implemented in
[`backend/app/core/rate_limit.py`](backend/app/core/rate_limit.py) as a
middleware in front of every route except `/health`, `/metrics`, `/docs`,
`/redoc` and `/openapi.json`.

- **Who is counted.** A request with a valid key is counted per key (bucket
  named after the key's database ID). Every other request, including one
  with an unknown, revoked or expired key, is counted per client address.
  The header value never becomes part of a bucket name, so sending random
  keys does not create new buckets.
- **Client address.** The TCP peer address. `X-Forwarded-For` is read only
  when the peer is listed in `TRUSTED_PROXIES` (addresses or CIDR ranges,
  empty by default). The header is then read from the right, skipping
  trusted proxies; entries further left were written by the client and are
  ignored. uvicorn must be started with `--no-proxy-headers` as shown above
  and in the Dockerfiles. Without that flag uvicorn itself applies
  `X-Forwarded-For` for every connection from 127.0.0.1 before the
  application sees the request.
- **Limits.** Sliding windows of one minute, one hour and one day. Defaults:
  20 / 100 / 1000 requests per address; 60 / 500 / 5000 per `free` key;
  100 / 1000 / 10000 per `pro` key; 500 / 5000 / 50000 per `enterprise`
  key. `RATE_LIMIT_BURST` (default 10) is added to each of them. A rejected
  request gets 429 with `Retry-After`.
- **Storage.** One Redis sorted set per bucket and window. Adding the
  request and counting the window are one MULTI/EXEC transaction, so
  concurrent requests cannot all pass a check made before any was recorded.
- **Without Redis.** The limiter falls back to a counter in process memory
  that enforces only the per-minute limit and is not shared between worker
  processes: with four workers a client can get up to four times the limit.
  After a Redis error the limiter retries Redis at most every 10 seconds.
- **If the key lookup fails** (database unreachable), the request is counted
  per address.

There are no per-route limits. A scan costs the same as any other request.

### Input handling

- Uploads must have a `.sol` extension, a `text/plain` or
  `application/octet-stream` content type, valid UTF-8 content without null
  bytes, and a filename without path separators, `..` or null bytes.
- An upload is rejected if its first 8 KB match `<script`, `eval(`, `exec(`
  or `$(...)`. This is a coarse filter that also rejects valid Solidity
  containing, for example, a function named `exec`.
- Source text and contract names have control characters removed. Contract
  names are reduced to word characters, spaces, dots and dashes.
- Database access goes through the SQLAlchemy ORM with bound parameters.
- Unexpected errors are returned as a JSON 500 without exception text or
  tracebacks.

### Response headers

Every response carries `X-Frame-Options: DENY`,
`X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`
and a `Content-Security-Policy`. The policy allows `'unsafe-inline'` and
`'unsafe-eval'` for scripts, so it does little against script injection; the
API itself returns JSON only. `Strict-Transport-Security` is sent only when
the application sees the request as HTTPS, which behind a TLS-terminating
proxy it does not, so the proxy has to add it. CORS allows the origins in
`CORS_ORIGINS` (default `http://localhost:5173`).

## Known limitations

- The pattern checks are heuristics with false positives and false
  negatives (see above). Slither only contributes when `solc` is installed
  and its version satisfies the contract's pragma; only one compiler version
  is installed.
- The response does not tell the caller whether Slither ran.
- Scans submitted without a key are public and cannot be deleted through the
  API. There is no retention limit: scans, including the submitted source,
  stay in the database until removed by hand.
- No roles and no key self-service: keys are created on the server, and any
  valid key has operator access.
- Without Redis, and with more than one worker process, the rate limit is
  per process.
- Analysis runs inside the request. A slow contract occupies a worker thread
  for up to `SLITHER_TIMEOUT` seconds (default 60); there is no job queue.
- `/docs`, `/redoc` and `/openapi.json` are public unless
  `ENABLE_API_DOCS=False`.
- `docker-compose.yml` is a development setup: default database password,
  ports published on all interfaces, source mounted into the container, hot
  reload.
- `docker-compose.prod.yml`, `docker/docker-compose.prod.yml`,
  `docker/nginx/` and the shell scripts in `scripts/` are not exercised by
  CI and were not verified for this README. `docker-compose.monitoring.yml`
  mounts a `monitoring/` directory that is not in the repository.
- The production backend image does not run migrations; run
  `alembic upgrade head` against the database before starting it.
- The load tests in `backend/tests/load` need Locust, which is not in the
  requirements files.

## Contributors

| Contributor | Main areas (from the commit history) |
|---|---|
| [harshilnayi](https://github.com/harshilnayi) (Harshil Nayi) | API security layer (API keys, rate limiting, headers, input validation), source pattern checks, CI workflows, Docker Compose, project setup |
| [shanaysoni](https://github.com/shanaysoni) (Shanay Soni) | Slither wrapper, orchestrator and scan router work, database helpers, most of the backend test suite, load tests |
| [bagman00](https://github.com/bagman00) | React frontend, Docker images and nginx configuration, Prometheus metrics, deployment scripts, documentation |
| [ManasviJ15](https://github.com/ManasviJ15) | Frontend (`App.jsx`), quality assurance, proofreading and bug fixes, a recorded [walkthrough](https://drive.google.com/file/d/14nlZZgs0lqmPzqBZ3F2Vnh7kh3JhO127/view?usp=sharing) of an earlier version |

See [CONTRIBUTING.md](CONTRIBUTING.md) for the branch and review workflow and
[SECURITY.md](SECURITY.md) for reporting a vulnerability.

## Licence

MIT. See [LICENSE](LICENSE).
