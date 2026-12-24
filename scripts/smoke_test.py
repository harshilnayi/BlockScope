"""
Smoke test for a running BlockScope backend.

Uses only the standard library, so it runs anywhere Python 3.9+ does:

    python scripts/smoke_test.py                       # http://127.0.0.1:8000
    python scripts/smoke_test.py --base-url http://127.0.0.1:8000 \\
        --api-key bsc_... --expect-slither --check-rate-limit

What it checks:

  1. /health answers and reports the database as reachable (with
     --expect-redis, Redis too).  The response carries the security headers
     and no Server header.
  2. Scanning the vulnerable fixture contract returns the reentrancy finding
     of the source pattern checks.  With --expect-slither it must also
     return Slither's own reentrancy-eth finding (needs solc on the server).
  3. A scan submitted without a key can be read back without one.
  4. /metrics and /api/v1/info refuse a request without a key (skipped if
     the server runs with DEBUG=True, where they are open by design).
  5. With --api-key: the key is accepted, a scan made with it is hidden from
     callers without the key, and only the key can delete it.
  6. With --check-rate-limit: requests beyond the anonymous limit get 429,
     and a made-up X-API-Key header, a spoofed X-Forwarded-For header or a
     Host header that names an exempt path does not lift the limit.  This
     sends many requests; the caller's address stays limited for up to a
     minute afterwards.

Exit status is 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

FIXTURE = (
    Path(__file__).resolve().parent.parent
    / "backend"
    / "tests"
    / "fixtures"
    / "contracts"
    / "ReentrancyVault.sol"
)

failures = 0


def call(
    base_url: str,
    method: str,
    path: str,
    body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 120.0,
) -> Tuple[int, Any, Dict[str, str]]:
    """Send one request.  Returns (status, parsed JSON or text, headers)."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base_url + path, data=data, method=method)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    try:
        # main() only accepts http:// and https:// base URLs.
        with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310
            status, raw, response_headers = response.status, response.read(), response.headers
    except urllib.error.HTTPError as error:
        status, raw, response_headers = error.code, error.read(), error.headers
    text = raw.decode("utf-8", errors="replace")
    try:
        payload: Any = json.loads(text)
    except ValueError:
        payload = text
    return status, payload, {name.lower(): value for name, value in response_headers.items()}


def check(condition: bool, description: str, detail: Any = "") -> bool:
    """Record and print one check."""
    global failures
    if condition:
        print(f"ok    {description}")
    else:
        failures += 1
        print(f"FAIL  {description}  {detail}")
    return condition


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test a running BlockScope backend.")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--api-key", default=None, help="A valid API key (app.manage create-key).")
    parser.add_argument(
        "--expect-redis",
        action="store_true",
        help="Fail unless /health reports Redis as ok and the service as healthy.",
    )
    parser.add_argument(
        "--expect-slither",
        action="store_true",
        help="Fail unless Slither's reentrancy-eth finding is returned.",
    )
    parser.add_argument(
        "--check-rate-limit",
        action="store_true",
        help="Send requests until the anonymous limit answers 429.",
    )
    parser.add_argument(
        "--max-requests",
        type=int,
        default=200,
        help="Upper bound on requests sent by --check-rate-limit.",
    )
    args = parser.parse_args()
    base = args.base_url.rstrip("/")
    if not base.startswith(("http://", "https://")):
        parser.error("--base-url must start with http:// or https://")
    source = FIXTURE.read_text(encoding="utf-8")

    # 1. Health
    status, health, health_headers = call(base, "GET", "/health")
    check(status == 200, "GET /health returns 200", (status, health))
    check(
        "server" not in health_headers,
        "the response has no Server header",
        f"{health_headers.get('server')!r} (was uvicorn started with --no-server-header?)",
    )
    missing = [
        name
        for name in ("x-frame-options", "x-content-type-options", "content-security-policy")
        if name not in health_headers
    ]
    check(not missing, "the response carries the security headers", missing)
    check(
        isinstance(health, dict) and health.get("database") == "ok",
        "health reports the database as ok",
        health,
    )
    print(f"      health: {health}")
    if args.expect_redis:
        check(
            isinstance(health, dict)
            and health.get("redis") == "ok"
            and health.get("status") == "healthy",
            "health reports Redis as ok and the service as healthy",
            health,
        )

    # 2. Scan the vulnerable fixture
    name = f"Smoke{uuid.uuid4().hex[:10]}"
    status, scan, _ = call(
        base, "POST", "/api/v1/scan", {"source_code": source, "contract_name": name}
    )
    check(status == 200, "POST /api/v1/scan returns 200", (status, scan))
    findings = scan.get("findings", []) if isinstance(scan, dict) else []
    titles = [finding.get("title") for finding in findings]
    print(f"      findings: {titles}  score: {scan.get('overall_score') if isinstance(scan, dict) else None}")
    check("Potential Reentrancy" in titles, "source pattern check reports the reentrancy", titles)
    if args.expect_slither:
        check("reentrancy-eth" in titles, "Slither reports reentrancy-eth", titles)
        slither_text = " ".join(
            finding.get("description") or ""
            for finding in findings
            if finding.get("title") == "reentrancy-eth"
        )
        check(
            "contract.sol" in slither_text and ".sol#" in slither_text,
            "Slither text names the file as contract.sol, not the server's temp file",
            slither_text[:200],
        )
        check(
            slither_text.count(".sol") == slither_text.count("contract.sol"),
            "no other .sol path appears in the Slither text",
            slither_text[:200],
        )
    elif "reentrancy-eth" not in titles:
        print("      note: no Slither finding (the server has no working solc)")

    # 3. Anonymous scans are readable without a key
    scan_id = scan.get("scan_id") if isinstance(scan, dict) else None
    status, fetched, _ = call(base, "GET", f"/api/v1/scans/{scan_id}")
    check(status == 200 and fetched.get("contract_name") == name, "anonymous scan can be read back")
    status, _missing, _ = call(base, "GET", "/api/v1/scans/999999999")
    check(status == 404, "unknown scan ID returns 404", status)

    # 4. Operational endpoints
    status, _root, _ = call(base, "GET", "/")
    check(status == 200, "GET / returns 200", status)
    debug_open = False
    status, _payload, _ = call(base, "GET", "/api/v1/info")
    if status == 200:
        debug_open = True
        print("      note: /api/v1/info is open, so the server runs with DEBUG=True")
    else:
        check(status == 401, "GET /api/v1/info without a key returns 401", status)
        status, _payload, _ = call(base, "GET", "/metrics")
        check(status == 401, "GET /metrics without a key returns 401", status)
    status, _payload, _ = call(base, "GET", "/api/v1/info", headers={"X-API-Key": "bsc_not_a_key"})
    check(status == 401, "an unknown API key is refused with 401", status)

    # 5. API key behaviour
    if args.api_key:
        key = {"X-API-Key": args.api_key}
        status, _payload, _ = call(base, "GET", "/metrics", headers=key)
        check(status == 200, "GET /metrics with the key returns 200", status)

        owned_name = f"Owned{uuid.uuid4().hex[:10]}"
        status, owned, _ = call(
            base,
            "POST",
            "/api/v1/scan",
            {"source_code": source, "contract_name": owned_name},
            headers=key,
        )
        check(status == 200, "scan with the key returns 200", (status, owned))
        owned_id = owned.get("scan_id") if isinstance(owned, dict) else None

        status, _payload, _ = call(base, "GET", f"/api/v1/scans/{owned_id}", headers=key)
        check(status == 200, "the key can read its own scan", status)
        status, _payload, _ = call(base, "GET", f"/api/v1/scans/{owned_id}")
        check(status == 404, "a caller without the key gets 404 for that scan", status)

        status, listing, _ = call(base, "GET", "/api/v1/scans?limit=100")
        anonymous_ids = [item["scan_id"] for item in listing.get("items", [])]
        check(owned_id not in anonymous_ids, "the owned scan is not in the anonymous list")

        status, _payload, _ = call(base, "DELETE", f"/api/v1/scans/{owned_id}")
        check(status == 401, "DELETE without a key returns 401", status)
        status, _payload, _ = call(base, "DELETE", f"/api/v1/scans/{scan_id}", headers=key)
        check(status == 404, "the key cannot delete a scan it does not own", status)
        status, _payload, _ = call(base, "DELETE", f"/api/v1/scans/{owned_id}", headers=key)
        check(status == 200, "the key can delete its own scan", status)
    elif debug_open:
        print("      note: no --api-key given; key checks skipped")

    # 6. Rate limiting (last: it leaves this address limited for a while)
    if args.check_rate_limit:
        limited_after = None
        for count in range(1, args.max_requests + 1):
            status, payload, headers = call(base, "GET", "/api/v1/scans?limit=1")
            if status == 429:
                limited_after = count
                print(f"      429 after {count - 1} accepted requests: {payload}")
                check("retry-after" in headers, "429 response carries Retry-After")
                check(
                    "x-frame-options" in headers,
                    "429 response carries the security headers",
                    sorted(headers),
                )
                break
        check(limited_after is not None, f"anonymous requests are limited within {args.max_requests}")

        status, _payload, _ = call(
            base, "GET", "/api/v1/scans?limit=1", headers={"X-API-Key": f"bsc_{uuid.uuid4().hex}"}
        )
        check(status == 429, "a made-up X-API-Key header does not lift the limit", status)
        status, _payload, _ = call(
            base, "GET", "/api/v1/scans?limit=1", headers={"X-Forwarded-For": "203.0.113.99"}
        )
        check(
            status == 429,
            "a spoofed X-Forwarded-For header does not lift the limit",
            f"{status} (was uvicorn started with --no-proxy-headers?)",
        )
        # request.url is rebuilt from the Host header; "/health" is exempt.
        status, _payload, _ = call(
            base, "GET", "/api/v1/scans?limit=1", headers={"Host": "x/health?"}
        )
        check(
            status != 200,
            "a Host header that names an exempt path does not lift the limit",
            status,
        )

    print()
    print("PASSED" if failures == 0 else f"FAILED: {failures} check(s)")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
