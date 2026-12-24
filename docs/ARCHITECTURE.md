# Docker Deployment Lab Architecture

Docker Deployment Lab is a three-container operations checklist application demonstrating service isolation, health checks, database persistence, and failure recovery.

## Topology

```mermaid
flowchart LR
    Browser["Local Browser / SSH Tunnel"] -->|"HTTP (127.0.0.1:8088)"| Nginx["Unprivileged Nginx Proxy (:8080)"]
    Nginx -->|"Static Assets (/, /styles.css, /app.js)"| Static["Mounted Web Assets (ro)"]
    Nginx -->|"/api/* & /health/* (web network)"| API["Python LabHTTPServer (:8000, UID 10001)"]
    API -->|"psycopg_pool (internal database network)"| Postgres[("PostgreSQL 16 (postgres_data volume)")]
```

## Components

1. **Reverse Proxy (`nginx/default.conf`, `nginx/security-headers.conf`)**
   - Runs `nginxinc/nginx-unprivileged:1.27-alpine` with a read-only root filesystem, dropped capabilities, and `tmpfs` scratch mounts.
   - Serves static HTML/CSS/JS/SVG assets directly and enforces strict security headers (`Content-Security-Policy` without `unsafe-inline`, `X-Frame-Options: DENY`, `nosniff`, `COOP`, `CORP`, `Permissions-Policy`).
   - Applies per-IP rate limiting (`10r/s`, burst 30) and connection caps on `/api/`.

2. **API Service (`app/server.py`, `app/Dockerfile`)**
   - Standard-library `ThreadingHTTPServer` wrapped in `LabHTTPServer` with a `BoundedSemaphore` concurrency gate and daemon threads.
   - Validates JSON framing (`Content-Length`, `application/json`, no `Transfer-Encoding`, no `NaN`/`Infinity`), title length/control characters, `Origin`/`Sec-Fetch-Site` headers, and per-IP sliding-window rate limits.
   - Uses `psycopg_pool.ConnectionPool` with `statement_timeout=3000`, parameterized `%s` queries, generic `503` error replies, and `SIGTERM`/`SIGINT` graceful shutdown.

3. **Database (`init.sql`, `compose.yaml`)**
   - PostgreSQL 16 Alpine on an internal-only Docker network (`internal: true`) with `scram-sha-256` authentication and persistent named volume `postgres_data`.
   - Table `checks` enforces non-empty trimmed titles (`<= 160` chars) and allowed statuses (`open`, `resolved`), indexed by `(status, id DESC)`.
