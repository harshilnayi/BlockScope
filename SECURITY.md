# Security

## Reporting a vulnerability

Please do not post the details of a security problem in a public issue.

- If the repository's **Security** tab offers **Report a vulnerability**,
  use it. The report is then visible only to the maintainers.
- If it does not, open an issue that says only that you have a security
  report, without details, and a maintainer will arrange a private channel.

A useful report names the affected endpoint or file, the steps to reproduce
and what an attacker gains.

This is a student project maintained in spare time. There is no bounty and
no guaranteed response time.

## Scope

In scope: the code in this repository, in particular the API key handling
(`backend/app/core/auth.py`), the rate limiter
(`backend/app/core/rate_limit.py`, `backend/app/core/network.py`), upload
validation (`backend/app/core/security.py`) and the scan endpoints
(`backend/app/routers/scan.py`).

Not a vulnerability, because it is documented behaviour:

- Scans submitted without an API key can be listed and read by anyone.
- Any valid API key can read `/metrics`, `/api/v1/info` and
  `/api/v1/performance` and can empty the caches.
- The scanner misses vulnerabilities and reports code that is safe.

The README sections "Security design of the API" and "Known limitations"
describe what the service does and does not protect against.

## Testing

Test against an instance you run yourself (see the README quick start).
There is no hosted instance that you are authorised to test.
