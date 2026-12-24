"""Exercise the actual deployed API and Nginx proxy, leaving one resolved test record."""

from __future__ import annotations

import argparse
import http.client
import json
import uuid
from typing import Any
from urllib.parse import urlsplit


class SmokeTestError(RuntimeError):
    """Raised when an end-to-end smoke verification check fails."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeTestError(message)


def _request(
    base: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlsplit(base)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        raise SmokeTestError(f'Unsupported base URL: {base}')
    conn_cls = (
        http.client.HTTPSConnection if parsed.scheme == 'https' else http.client.HTTPConnection
    )
    conn = conn_cls(parsed.netloc, timeout=15)
    body = json.dumps(payload).encode('utf-8') if payload is not None else None
    headers = {'Content-Type': 'application/json'} if payload is not None else {}
    full_path = parsed.path.rstrip('/') + path
    try:
        conn.request(method, full_path, body=body, headers=headers)
        response = conn.getresponse()
        raw = response.read()
        resp_headers = {k.lower(): v for k, v in response.getheaders()}
        return response.status, resp_headers, raw
    finally:
        conn.close()


def _json_request(
    base: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    status, headers, raw = _request(base, method, path, payload)
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise SmokeTestError(f'{method} {path} returned invalid JSON (status {status})') from exc
    return status, headers, data


def run(base: str) -> None:
    """Run full HTTP smoke checks against Nginx, API, and PostgreSQL."""
    status, headers, html = _request(base, 'GET', '/')
    _require(status == 200, f'GET / expected 200, got {status}')
    _require(b'Operations Board' in html, 'GET / missing expected Operations Board markup')
    csp = headers.get('content-security-policy', '')
    _require('unsafe-inline' not in csp, f'Unexpected unsafe-inline in CSP: {csp}')
    _require(headers.get('x-content-type-options') == 'nosniff', 'Missing nosniff header')
    _require(headers.get('x-frame-options') == 'DENY', 'Missing X-Frame-Options header')

    for asset in ('/styles.css', '/app.js', '/favicon.svg'):
        asset_status, _, _ = _request(base, 'GET', asset)
        _require(asset_status == 200, f'GET {asset} expected 200, got {asset_status}')

    status, _, _ = _json_request(base, 'GET', '/health/live')
    _require(status == 200, f'GET /health/live expected 200, got {status}')

    status, _, _ = _json_request(base, 'GET', '/health/ready')
    _require(status == 200, f'GET /health/ready expected 200, got {status}')

    title = 'Smoke test ' + uuid.uuid4().hex[:8]
    status, _, item = _json_request(base, 'POST', '/api/checks', {'title': title})
    _require(status == 201 and item.get('title') == title, 'POST /api/checks create failed')

    status, _, listing = _json_request(base, 'GET', '/api/checks')
    records = listing.get('items', [])
    _require(
        status == 200 and any(x.get('id') == item['id'] for x in records),
        'Created check not found in GET /api/checks',
    )

    status, _, resolved = _json_request(
        base, 'POST', f"/api/checks/{item['id']}/resolve", {}
    )
    _require(
        status == 200 and resolved.get('status') == 'resolved',
        'POST /api/checks/<id>/resolve failed',
    )

    bad_status, _, _ = _json_request(base, 'POST', '/api/checks', {'title': '   '})
    _require(bad_status == 400, f'Empty title expected 400, got {bad_status}')

    print('PASS: static UI, security headers, liveness, readiness, create, read, and resolve')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', default='http://127.0.0.1:8088')
    run(parser.parse_args().base_url)
