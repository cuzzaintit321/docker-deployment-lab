# Changelog

All notable changes to Docker Deployment Lab are documented in this file.

## [Unreleased]

### Security
- Hardened Nginx (`nginxinc/nginx-unprivileged:1.27-alpine`) with strict `Content-Security-Policy` (no `unsafe-inline`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`, `Cross-Origin-Opener-Policy`, `Cross-Origin-Resource-Policy`, request rate limiting (`10r/s`), and connection limits.
- Extracted inline CSS and JS from `app/index.html` into external `app/styles.css` and `app/app.js` using pure DOM APIs.
- Added Origin / `Sec-Fetch-Site` cross-origin protection, sliding-window per-IP rate limiting (`API_RATE_LIMIT_PER_MIN`), bounded server concurrency (`API_MAX_CONCURRENT`), strict JSON framing and NaN/Infinity rejection, and control-character/surrogate text validation in `app/server.py`.
- Hardened `compose.yaml` (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `tmpfs`, resource/PID limits, internal `database` network, `scram-sha-256` Postgres auth) and `app/Dockerfile` (`appuser` UID 10001, `HEALTHCHECK`).

### Reliability & Quality
- Upgraded `app/requirements.txt` (`psycopg[binary]==3.3.11`, `psycopg-pool==3.3.4`) with bounded connection pooling, statement timeout (`3000ms`), and `SIGTERM`/`SIGINT` graceful shutdown.
- Added composite database index (`idx_checks_status_id`) in `init.sql` and explicit `HEAD` / `405 Method Not Allowed` handling.
- Expanded `tests/test_api.py` and `smoke_test.py` to 19 unit, security, pool, and invariant checks; added `ruff`, `bandit`, `pip-audit`, and `node --check` to CI.
- Added `docs/ARCHITECTURE.md`, `CHANGELOG.md`, `pyproject.toml`, and updated `.env.example` and `README.md`.

## [Initial Release]
- Initial launch of the three-service Docker Deployment Lab (Nginx, Python HTTP API, PostgreSQL) with liveness/readiness checks and backup/restore exercises.
