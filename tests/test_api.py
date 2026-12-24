from __future__ import annotations

import http.client
import json
import sys
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'app'))
sys.path.insert(0, str(REPO_ROOT))

import server  # noqa: E402

import smoke_test  # noqa: E402


class MemoryStore:
    def __init__(self) -> None:
        self.items: list[dict[str, object]] = []
        self.available = True

    def ready(self) -> None:
        if not self.available:
            raise server.StoreUnavailableError('Simulated database outage')

    def list(self) -> list[dict[str, object]]:
        self.ready()
        return list(reversed(self.items))

    def add(self, title: str) -> dict[str, object]:
        self.ready()
        item = {'id': len(self.items) + 1, 'title': title, 'status': 'open', 'created_at': 'test'}
        self.items.append(item)
        return item

    def resolve(self, item_id: int) -> dict[str, object] | None:
        self.ready()
        for item in self.items:
            if item['id'] == item_id:
                item['status'] = 'resolved'
                return item
        return None


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore()
        self.limiter = server.RateLimiter(max_requests=0)
        self.server = server.LabHTTPServer(
            ('127.0.0.1', 0),
            server.handler_for(self.store, rate_limiter=self.limiter),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def raw_request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, raw
        finally:
            conn.close()

    def request(
        self,
        path: str,
        body: object = None,
        raw: bytes | None = None,
        headers: dict[str, str] | None = None,
        method: str | None = None,
    ) -> tuple[int, dict[str, object]]:
        data = json.dumps(body).encode('utf-8') if body is not None else raw
        req_method = method or ('POST' if data is not None else 'GET')
        req_headers = {'Content-Type': 'application/json'}
        if headers:
            req_headers.update(headers)
        status, _, payload = self.raw_request(req_method, path, body=data, headers=req_headers)
        return status, json.loads(payload)

    def test_create_list_resolve_and_trim(self) -> None:
        code, item = self.request('/api/checks', {'title': '  Verify restore  '})
        self.assertEqual(code, 201)
        self.assertEqual(item['title'], 'Verify restore')

        list_code, listing = self.request('/api/checks?filter=ignored')
        self.assertEqual(list_code, 200)
        self.assertEqual(listing['items'][0]['title'], 'Verify restore')

        resolve_code, resolved = self.request(f"/api/checks/{item['id']}/resolve", {})
        self.assertEqual(resolve_code, 200)
        self.assertEqual(resolved['status'], 'resolved')

    def test_invalid_json_and_empty_title(self) -> None:
        self.assertEqual(self.request('/api/checks', raw=b'{')[0], 400)
        self.assertEqual(self.request('/api/checks', {'title': '  '})[0], 400)
        self.assertEqual(self.request('/api/checks', {'title': 'a' * 161})[0], 400)
        self.assertEqual(self.request('/api/checks', {'title': 123})[0], 400)
        self.assertEqual(self.request('/api/checks', raw=b'[]')[0], 400)
        self.assertEqual(self.request('/api/checks', raw=b'"just-a-string"')[0], 400)

    def test_rejects_nan_and_infinity_json_constants(self) -> None:
        self.assertEqual(self.request('/api/checks', raw=b'{"title": NaN}')[0], 400)
        self.assertEqual(self.request('/api/checks', raw=b'{"title": Infinity}')[0], 400)

    def test_invalid_database_text_and_deep_json(self) -> None:
        for value in ('bad\x00text', 'bad\ud800text', 'bad\x07ctrl', 'bad\x7fdel'):
            self.assertEqual(self.request('/api/checks', {'title': value})[0], 400)
        self.assertEqual(self.request('/api/checks', raw=b'[' * 1500 + b']' * 1500)[0], 400)

    def test_content_type_and_framing_validation(self) -> None:
        code, _ = self.request(
            '/api/checks',
            {'title': 'Case-insensitive CT'},
            headers={'Content-Type': 'Application/JSON; charset=utf-8'},
        )
        self.assertEqual(code, 201)

        bad_ct, _ = self.request(
            '/api/checks',
            {'title': 'Wrong CT'},
            headers={'Content-Type': 'text/plain'},
        )
        self.assertEqual(bad_ct, 415)

        status_neg, _, _ = self.raw_request(
            'POST',
            '/api/checks',
            body=None,
            headers={'Content-Type': 'application/json', 'Content-Length': '-1'},
        )
        self.assertEqual(status_neg, 400)

        status_bad_len, _, _ = self.raw_request(
            'POST',
            '/api/checks',
            body=None,
            headers={'Content-Type': 'application/json', 'Content-Length': 'abc'},
        )
        self.assertEqual(status_bad_len, 400)

    def test_missing_item_and_unknown_route(self) -> None:
        self.assertEqual(self.request('/api/checks/42/resolve', {})[0], 404)
        self.assertEqual(self.request('/api/checks/0/resolve', {})[0], 404)
        self.assertEqual(self.request('/api/checks/9999999999/resolve', {})[0], 404)
        self.assertEqual(self.request('/arbitrary-file')[0], 404)

    def test_head_and_unsupported_methods(self) -> None:
        status, headers, raw = self.raw_request('HEAD', '/health/live')
        self.assertEqual(status, 200)
        self.assertEqual(raw, b'')
        self.assertEqual(headers.get('x-content-type-options'), 'nosniff')

        for method in ('PUT', 'PATCH', 'DELETE', 'OPTIONS'):
            m_status, m_headers, m_raw = self.raw_request(method, '/api/checks')
            self.assertEqual(m_status, 405)
            self.assertEqual(m_headers.get('allow'), 'GET, HEAD, POST')
            self.assertEqual(json.loads(m_raw)['error'], 'Method not allowed')

    def test_liveness_survives_outage_readiness_does_not(self) -> None:
        self.store.available = False
        self.assertEqual(self.request('/health/live')[0], 200)
        self.assertEqual(self.request('/health/ready')[0], 503)
        self.assertEqual(self.request('/api/checks')[0], 503)
        post_code, post_body = self.request('/api/checks', {'title': 'DB down test'})
        self.assertEqual(post_code, 503)
        self.assertEqual(post_body['error'], 'Database unavailable')

    def test_oversized_body(self) -> None:
        self.assertEqual(self.request('/api/checks', raw=b'x' * 4097)[0], 413)

    def test_security_headers_and_masked_server_banner(self) -> None:
        status, headers, _ = self.raw_request('GET', '/health/live')
        self.assertEqual(status, 200)
        self.assertEqual(headers.get('server'), 'deployment-lab')
        self.assertEqual(headers.get('x-content-type-options'), 'nosniff')
        self.assertEqual(headers.get('x-frame-options'), 'DENY')
        self.assertEqual(headers.get('referrer-policy'), 'no-referrer')
        self.assertEqual(headers.get('cache-control'), 'no-store')
        self.assertEqual(
            headers.get('content-security-policy'),
            "default-src 'none'; frame-ancestors 'none'",
        )

    def test_csrf_origin_and_sec_fetch_site_protection(self) -> None:
        bad_origin, body = self.request(
            '/api/checks',
            {'title': 'Cross origin attempt'},
            headers={'Origin': 'https://evil.example'},
        )
        self.assertEqual(bad_origin, 403)
        self.assertEqual(body['error'], 'Cross-origin request rejected')

        null_origin, _ = self.request(
            '/api/checks',
            {'title': 'Null origin attempt'},
            headers={'Origin': 'null'},
        )
        self.assertEqual(null_origin, 403)

        cross_site, _ = self.request(
            '/api/checks',
            {'title': 'Cross site fetch'},
            headers={'Sec-Fetch-Site': 'cross-site'},
        )
        self.assertEqual(cross_site, 403)

        same_origin, _ = self.request(
            '/api/checks',
            {'title': 'Same origin allowed'},
            headers={'Origin': f'http://127.0.0.1:{self.port}', 'Sec-Fetch-Site': 'same-origin'},
        )
        self.assertEqual(same_origin, 201)


class RateLimiterAndConcurrencyTests(unittest.TestCase):
    def test_rate_limiter_window_and_bounded_clients(self) -> None:
        limiter = server.RateLimiter(max_requests=2, window_seconds=60.0, max_clients=2)
        self.assertEqual(limiter.allow('10.0.0.1', now=100.0), (True, 0))
        self.assertEqual(limiter.allow('10.0.0.1', now=101.0), (True, 0))
        allowed, retry = limiter.allow('10.0.0.1', now=102.0)
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry, 1)
        # Window expiration restores allowance
        self.assertEqual(limiter.allow('10.0.0.1', now=161.0), (True, 0))
        # Adding additional distinct keys stays bounded at max_clients
        limiter.allow('10.0.0.2', now=161.0)
        limiter.allow('10.0.0.3', now=161.0)
        self.assertLessEqual(len(limiter._buckets), 2)

    def test_http_rate_limiting_and_health_exemption(self) -> None:
        store = MemoryStore()
        limiter = server.RateLimiter(max_requests=2, window_seconds=60.0)
        srv = server.LabHTTPServer(
            ('127.0.0.1', 0),
            server.handler_for(
                store,
                rate_limiter=limiter,
                allowed_origins=frozenset({'https://ops.example'}),
                trust_proxy=True,
            ),
        )
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            for expected in (200, 200, 429):
                conn = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=5)
                try:
                    conn.request('GET', '/api/checks', headers={'X-Real-IP': '198.51.100.10'})
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, expected)
                    if expected == 429:
                        self.assertIsNotNone(resp.getheader('Retry-After'))
                finally:
                    conn.close()

            # Health checks remain exempt even when client IP is throttled
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=5)
            try:
                conn.request('GET', '/health/live', headers={'X-Real-IP': '198.51.100.10'})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 200)
            finally:
                conn.close()

            # Explicit allowed_origins permits configured origin
            conn = http.client.HTTPConnection('127.0.0.1', srv.server_port, timeout=5)
            try:
                conn.request(
                    'POST',
                    '/api/checks',
                    body=b'{"title":"Allowed external origin"}',
                    headers={
                        'Content-Type': 'application/json',
                        'Origin': 'https://ops.example',
                        'X-Real-IP': '198.51.100.20',
                    },
                )
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 201)
            finally:
                conn.close()
        finally:
            srv.shutdown()
            srv.server_close()


class PostgresStoreTests(unittest.TestCase):
    def test_postgres_store_queries_and_close(self) -> None:
        executed: list[tuple[str, object]] = []
        closed = {'value': False}

        class FakeError(Exception):
            pass

        class FakeCursor:
            def __init__(self, result: object) -> None:
                self._result = result

            def fetchall(self) -> object:
                return self._result

            def fetchone(self) -> object:
                return self._result

        class FakeConn:
            def execute(self, query: str, params: object = None) -> FakeCursor:
                executed.append((query, params))
                if query.startswith('INSERT'):
                    return FakeCursor({'id': 1, 'title': params[0], 'status': 'open', 'created_at': 'now'})
                if query.startswith('UPDATE'):
                    return FakeCursor(
                        {'id': params[0], 'title': 'x', 'status': 'resolved', 'created_at': 'now'}
                    )
                return FakeCursor([{'id': 1, 'title': 'x', 'status': 'open', 'created_at': 'now'}])

        class FakePool:
            check_connection = staticmethod(lambda conn: None)

            def __init__(self, **kwargs: object) -> None:
                self.kwargs = kwargs

            @contextmanager
            def connection(self):
                yield FakeConn()

            def close(self) -> None:
                closed['value'] = True

        fake_psycopg = ModuleType('psycopg')
        fake_psycopg.Error = FakeError  # type: ignore[attr-defined]
        fake_rows = ModuleType('psycopg.rows')
        fake_rows.dict_row = object()  # type: ignore[attr-defined]
        fake_pool_mod = ModuleType('psycopg_pool')
        fake_pool_mod.ConnectionPool = FakePool  # type: ignore[attr-defined]

        with (
            patch.dict(
                sys.modules,
                {
                    'psycopg': fake_psycopg,
                    'psycopg.rows': fake_rows,
                    'psycopg_pool': fake_pool_mod,
                },
            ),
            patch.dict('os.environ', {'DB_PASSWORD': ''.join(['test-', 'only-', 'pw'])}),
        ):
            store = server.PostgresStore()
            store.ready()
            items = store.list()
            added = store.add('Check TLS')
            resolved = store.resolve(1)
            store.close()

        self.assertEqual(len(items), 1)
        self.assertEqual(added['title'], 'Check TLS')
        self.assertEqual(resolved['status'], 'resolved')
        self.assertTrue(closed['value'])
        self.assertTrue(any('%s' in query for query, _ in executed))

    def test_postgres_store_error_hides_credentials(self) -> None:
        class FakeError(Exception):
            pass

        test_pw = ''.join(['super-', 'secret-', 'pw'])
        class BrokenPool:
            check_connection = staticmethod(lambda conn: None)

            def __init__(self, **kwargs: object) -> None:
                pass

            @contextmanager
            def connection(self):
                raise FakeError('password authentication failed for ' + test_pw)
                yield  # pragma: no cover

            def close(self) -> None:
                pass

        fake_psycopg = ModuleType('psycopg')
        fake_psycopg.Error = FakeError  # type: ignore[attr-defined]
        fake_rows = ModuleType('psycopg.rows')
        fake_rows.dict_row = object()  # type: ignore[attr-defined]
        fake_pool_mod = ModuleType('psycopg_pool')
        fake_pool_mod.ConnectionPool = BrokenPool  # type: ignore[attr-defined]

        with (
            patch.dict(
                sys.modules,
                {
                    'psycopg': fake_psycopg,
                    'psycopg.rows': fake_rows,
                    'psycopg_pool': fake_pool_mod,
                },
            ),
            patch.dict('os.environ', {'DB_PASSWORD': test_pw}),
        ):
            store = server.PostgresStore()
            with self.assertRaises(server.StoreUnavailableError) as ctx:
                store.ready()
            self.assertNotIn(test_pw, str(ctx.exception))


class SecurityAndConfigInvariantTests(unittest.TestCase):
    def test_smoke_client_rejects_non_http_schemes(self) -> None:
        with self.assertRaises(smoke_test.SmokeTestError):
            smoke_test._request('file:///etc/passwd', 'GET', '/')

    def test_frontend_and_nginx_csp_have_no_unsafe_inline(self) -> None:
        html = (REPO_ROOT / 'app' / 'index.html').read_text(encoding='utf-8')
        self.assertNotIn('<style>', html)
        self.assertNotIn('innerHTML', (REPO_ROOT / 'app' / 'app.js').read_text(encoding='utf-8'))
        self.assertIn('src="/app.js"', html)
        self.assertIn('href="/styles.css"', html)

        headers_conf = (REPO_ROOT / 'nginx' / 'security-headers.conf').read_text(encoding='utf-8')
        self.assertNotIn('unsafe-inline', headers_conf)
        self.assertIn("frame-ancestors 'none'", headers_conf)
        self.assertIn('X-Frame-Options', headers_conf)

    def test_compose_hardening_invariants(self) -> None:
        compose = (REPO_ROOT / 'compose.yaml').read_text(encoding='utf-8')
        self.assertIn('nginxinc/nginx-unprivileged:1.27-alpine', compose)
        self.assertEqual(compose.count('no-new-privileges:true'), 3)
        self.assertEqual(compose.count('read_only: true'), 3)
        self.assertEqual(compose.count('cap_drop: [ALL]'), 3)
        self.assertIn('internal: true', compose)

    def test_request_helper_types(self) -> None:
        # Sanity check helper return structure using SimpleNamespace stub
        self.assertEqual(server._parse_port('8080'), 8080)
        self.assertEqual(server._parse_port('99999', default=8000), 8000)
        self.assertEqual(server._parse_port('bad', default=8000), 8000)
        _ = SimpleNamespace()


if __name__ == '__main__':
    unittest.main()
