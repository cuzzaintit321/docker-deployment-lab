"""Small HTTP API for a Docker/PostgreSQL deployment lab."""

from __future__ import annotations

import json
import logging
import os
import re
import signal
import threading
import time
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

LOG = logging.getLogger('deployment-lab')

MAX_BODY_BYTES = 4096
MAX_TITLE_LENGTH = 160
MAX_LIST_LIMIT = 100
DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8000
DEFAULT_RATE_LIMIT_PER_MIN = 120
DEFAULT_MAX_CONCURRENT = 64
RESOLVE_PATH_RE = re.compile(r'/api/checks/([1-9][0-9]{0,8})/resolve')


class StoreUnavailableError(Exception):
    """Raised when the backing database cannot complete an operation."""


class RequestError(Exception):
    """Raised when an HTTP request fails validation or framing checks."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class RateLimiter:
    """Thread-safe sliding-window rate limiter bounded by client key count."""

    def __init__(
        self,
        max_requests: int = DEFAULT_RATE_LIMIT_PER_MIN,
        window_seconds: float = 60.0,
        max_clients: int = 4096,
    ) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, key: str, now: float | None = None) -> tuple[bool, int]:
        if self.max_requests <= 0:
            return True, 0
        ts = time.monotonic() if now is None else now
        cutoff = ts - self.window_seconds
        with self._lock:
            if key not in self._buckets and len(self._buckets) >= self.max_clients:
                self._evict_stale(cutoff)
                if len(self._buckets) >= self.max_clients:
                    oldest_key = next(iter(self._buckets))
                    del self._buckets[oldest_key]
            bucket = self._buckets.setdefault(key, deque())
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(1, int(bucket[0] + self.window_seconds - ts) + 1)
                return False, retry_after
            bucket.append(ts)
            return True, 0

    def _evict_stale(self, cutoff: float) -> None:
        stale = [k for k, timestamps in self._buckets.items() if not timestamps or timestamps[-1] <= cutoff]
        for k in stale:
            del self._buckets[k]


class PostgresStore:
    """PostgreSQL persistence store backed by a bounded connection pool."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pool: Any = None
        self._psycopg_error_cls: type[Exception] | None = None

    def _ensure_pool(self) -> tuple[Any, type[Exception]]:
        if self._pool is not None and self._psycopg_error_cls is not None:
            return self._pool, self._psycopg_error_cls
        with self._lock:
            if self._pool is None or self._psycopg_error_cls is None:
                import psycopg
                from psycopg.rows import dict_row
                from psycopg_pool import ConnectionPool

                password = os.environ.get('DB_PASSWORD')
                if not password:
                    raise StoreUnavailableError('Database password is not configured')
                pool_max = _parse_positive_int('DB_POOL_MAX_SIZE', 10, maximum=100)
                pool_timeout = _parse_positive_float('DB_POOL_TIMEOUT', 3.0, maximum=30.0)
                conn_kwargs = {
                    'host': os.getenv('DB_HOST', 'db'),
                    'port': _parse_port(os.getenv('DB_PORT', '5432'), default=5432),
                    'dbname': os.getenv('DB_NAME', 'operations'),
                    'user': os.getenv('DB_USER', 'operations'),
                    'password': password,
                    'connect_timeout': 3,
                    'options': '-c statement_timeout=3000',
                    'row_factory': dict_row,
                }
                self._pool = ConnectionPool(
                    kwargs=conn_kwargs,
                    min_size=0,
                    max_size=pool_max,
                    timeout=pool_timeout,
                    max_lifetime=300.0,
                    check=ConnectionPool.check_connection,
                    open=True,
                )
                self._psycopg_error_cls = psycopg.Error
            return self._pool, self._psycopg_error_cls

    @contextmanager
    def connection(self):
        pool, pg_error = self._ensure_pool()
        try:
            with pool.connection() as conn:
                yield conn
        except pg_error as exc:
            raise StoreUnavailableError('Database operation failed') from exc
        except (OSError, TimeoutError) as exc:
            raise StoreUnavailableError('Database connection failed') from exc

    def ready(self) -> None:
        with self.connection() as conn:
            conn.execute('SELECT id FROM checks LIMIT 1').fetchall()

    def list(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            return conn.execute(
                'SELECT id, title, status, created_at FROM checks ORDER BY id DESC LIMIT %s',
                (MAX_LIST_LIMIT,),
            ).fetchall()

    def add(self, title: str) -> dict[str, Any]:
        with self.connection() as conn:
            row = conn.execute(
                'INSERT INTO checks(title) VALUES (%s) RETURNING id, title, status, created_at',
                (title,),
            ).fetchone()
            if row is None:
                raise StoreUnavailableError('Insert did not return a row')
            return row

    def resolve(self, item_id: int) -> dict[str, Any] | None:
        with self.connection() as conn:
            return conn.execute(
                "UPDATE checks SET status = 'resolved' WHERE id = %s "
                'RETURNING id, title, status, created_at',
                (item_id,),
            ).fetchone()

    def close(self) -> None:
        with self._lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None


def _parse_positive_int(name: str, default: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        LOG.warning('Invalid integer for %s; using default %d', name, default)
        return default
    if value < 1 or value > maximum:
        LOG.warning('Out-of-range value for %s; using default %d', name, default)
        return default
    return value


def _parse_positive_float(name: str, default: float, maximum: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        LOG.warning('Invalid float for %s; using default %.1f', name, default)
        return default
    if value <= 0 or value > maximum:
        LOG.warning('Out-of-range value for %s; using default %.1f', name, default)
        return default
    return value


def _parse_port(raw: str, default: int = DEFAULT_PORT) -> int:
    try:
        port = int(raw)
    except ValueError:
        return default
    return port if 1 <= port <= 65535 else default


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f'Unsupported JSON constant: {value}')


def _validate_title(value: Any) -> str:
    if not isinstance(value, str):
        raise RequestError(400, f'Title must contain 1–{MAX_TITLE_LENGTH} characters')
    if '\x00' in value:
        raise RequestError(400, f'Title must contain 1–{MAX_TITLE_LENGTH} characters')
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF or (code < 32 and ch not in ('\t', '\n', '\r')) or code == 0x7F:
            raise RequestError(400, f'Title must contain 1–{MAX_TITLE_LENGTH} characters')
    trimmed = value.strip()
    if not 1 <= len(trimmed) <= MAX_TITLE_LENGTH:
        raise RequestError(400, f'Title must contain 1–{MAX_TITLE_LENGTH} characters')
    return trimmed


def _is_origin_allowed(
    origin: str | None,
    host: str | None,
    sec_fetch_site: str | None,
    allowed_origins: frozenset[str],
) -> bool:
    if origin:
        normalized_origin = origin.strip()
        if normalized_origin in allowed_origins:
            return True
        parsed = urlsplit(normalized_origin)
        if parsed.scheme not in ('http', 'https') or not parsed.netloc:
            return False
        normalized_host = (host or '').strip().lower()
        if not normalized_host or parsed.netloc.lower() != normalized_host:
            return False
    if sec_fetch_site and sec_fetch_site.strip().lower() == 'cross-site':
        return bool(origin and origin.strip() in allowed_origins)
    return True


def _load_allowed_origins() -> frozenset[str]:
    raw = os.getenv('ALLOWED_ORIGINS', '')
    return frozenset(item.strip() for item in raw.split(',') if item.strip())


def handler_for(
    store: Any,
    rate_limiter: RateLimiter | None = None,
    allowed_origins: frozenset[str] | None = None,
    trust_proxy: bool | None = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to a persistence store and security controls."""
    limiter = rate_limiter if rate_limiter is not None else RateLimiter(
        max_requests=_parse_rate_limit(),
    )
    origins = allowed_origins if allowed_origins is not None else _load_allowed_origins()
    use_proxy_ip = (
        trust_proxy if trust_proxy is not None else os.getenv('TRUST_PROXY_HEADERS', '0') == '1'
    )

    class Handler(BaseHTTPRequestHandler):
        timeout = 5
        protocol_version = 'HTTP/1.1'

        def version_string(self) -> str:
            return 'deployment-lab'

        def _client_ip(self) -> str:
            if use_proxy_ip:
                real_ip = self.headers.get('X-Real-IP', '').strip()
                if real_ip:
                    return real_ip
            return self.client_address[0] if self.client_address else 'unknown'

        def reply(
            self,
            status: int,
            payload: dict[str, Any],
            extra_headers: dict[str, str] | None = None,
            send_body: bool = True,
        ) -> None:
            body = json.dumps(payload, default=str).encode('utf-8')
            self.send_response(status)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('Content-Security-Policy', "default-src 'none'; frame-ancestors 'none'")
            self.send_header('Permissions-Policy', 'geolocation=(), microphone=(), camera=()')
            self.send_header('Connection', 'close')
            if extra_headers:
                for header_name, header_val in extra_headers.items():
                    self.send_header(header_name, header_val)
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
            self.reply(code, {'error': message or 'Request error'})

        def _check_rate_limit(self, path: str) -> bool:
            if path.startswith('/health/'):
                return True
            allowed, retry_after = limiter.allow(self._client_ip())
            if not allowed:
                self.reply(
                    429,
                    {'error': 'Too many requests'},
                    extra_headers={'Retry-After': str(retry_after)},
                )
                return False
            return True

        def _read_json_object(self) -> dict[str, Any]:
            if 'Transfer-Encoding' in self.headers:
                raise RequestError(400, 'Transfer-Encoding is not supported')
            raw_length = self.headers.get('Content-Length')
            if raw_length is None:
                raise RequestError(400, 'Invalid Content-Length')
            try:
                length = int(raw_length)
            except ValueError as exc:
                raise RequestError(400, 'Invalid Content-Length') from exc
            if length < 0:
                raise RequestError(400, 'Invalid Content-Length')
            if length > MAX_BODY_BYTES:
                raise RequestError(413, 'Request too large')
            content_type = self.headers.get('Content-Type', '').split(';')[0].strip().lower()
            if content_type != 'application/json':
                raise RequestError(415, 'Use application/json')
            try:
                raw = self.rfile.read(length)
            except (TimeoutError, OSError) as exc:
                raise RequestError(400, 'Invalid JSON request') from exc
            if len(raw) != length:
                raise RequestError(400, 'Incomplete request')
            try:
                body = json.loads(raw, parse_constant=_reject_json_constant)
            except (ValueError, RecursionError) as exc:
                raise RequestError(400, 'Invalid JSON request') from exc
            if not isinstance(body, dict):
                raise RequestError(400, 'Invalid JSON request')
            return body

        def _handle_get(self, send_body: bool) -> None:
            path = urlsplit(self.path).path
            if not self._check_rate_limit(path):
                return
            try:
                if path == '/health/live':
                    self.reply(200, {'status': 'alive'}, send_body=send_body)
                elif path == '/health/ready':
                    store.ready()
                    self.reply(200, {'status': 'ready'}, send_body=send_body)
                elif path == '/api/checks':
                    self.reply(200, {'items': store.list()}, send_body=send_body)
                else:
                    self.reply(404, {'error': 'Not found'}, send_body=send_body)
            except (StoreUnavailableError, RuntimeError, OSError, TimeoutError):
                LOG.warning('Database operation failed on GET %s', path)
                self.reply(503, {'error': 'Database unavailable'}, send_body=send_body)

        def do_GET(self) -> None:
            self._handle_get(send_body=True)

        def do_HEAD(self) -> None:
            self._handle_get(send_body=False)

        def do_POST(self) -> None:
            self.connection.settimeout(5)
            path = urlsplit(self.path).path
            if not self._check_rate_limit(path):
                return
            if not _is_origin_allowed(
                self.headers.get('Origin'),
                self.headers.get('Host'),
                self.headers.get('Sec-Fetch-Site'),
                origins,
            ):
                self.reply(403, {'error': 'Cross-origin request rejected'})
                return
            try:
                body = self._read_json_object()
                if path == '/api/checks':
                    title = _validate_title(body.get('title'))
                    self.reply(201, store.add(title))
                elif match := RESOLVE_PATH_RE.fullmatch(path):
                    item = store.resolve(int(match.group(1)))
                    self.reply(200 if item else 404, item or {'error': 'Check not found'})
                else:
                    self.reply(404, {'error': 'Not found'})
            except RequestError as exc:
                self.reply(exc.status, {'error': exc.message})
            except (StoreUnavailableError, RuntimeError, OSError, TimeoutError):
                LOG.warning('Database operation failed on POST %s', path)
                self.reply(503, {'error': 'Database unavailable'})

        def _method_not_allowed(self) -> None:
            path = urlsplit(self.path).path
            if path in ('/health/live', '/health/ready'):
                allow = 'GET, HEAD'
            elif path == '/api/checks' or RESOLVE_PATH_RE.fullmatch(path):
                allow = 'GET, HEAD, POST' if path == '/api/checks' else 'POST'
            else:
                self.reply(404, {'error': 'Not found'})
                return
            self.reply(405, {'error': 'Method not allowed'}, extra_headers={'Allow': allow})

        def do_PUT(self) -> None:
            self._method_not_allowed()

        def do_PATCH(self) -> None:
            self._method_not_allowed()

        def do_DELETE(self) -> None:
            self._method_not_allowed()

        def do_OPTIONS(self) -> None:
            self._method_not_allowed()

        def log_message(self, fmt: str, *args: Any) -> None:
            LOG.info(fmt, *args)

    return Handler


def _parse_rate_limit() -> int:
    raw = os.getenv('API_RATE_LIMIT_PER_MIN')
    if raw is None or not raw.strip():
        return DEFAULT_RATE_LIMIT_PER_MIN
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_RATE_LIMIT_PER_MIN
    return max(0, min(value, 10000))


class LabHTTPServer(ThreadingHTTPServer):
    """Threaded HTTP server with bounded concurrency and daemon worker threads."""

    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_class: type[BaseHTTPRequestHandler],
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
    ) -> None:
        self._concurrency_gate = threading.BoundedSemaphore(max_concurrent)
        super().__init__(server_address, handler_class)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._concurrency_gate.acquire(blocking=False):
            try:
                request.sendall(
                    b'HTTP/1.1 503 Service Unavailable\r\n'
                    b'Content-Type: application/json\r\n'
                    b'Connection: close\r\n\r\n'
                    b'{"error":"Server busy"}'
                )
            except OSError as exc:
                LOG.debug('Failed sending busy response: %s', exc)
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._concurrency_gate.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._concurrency_gate.release()


def configure_logging() -> None:
    """Configure application logging level and format."""
    level_name = os.getenv('LOG_LEVEL', 'INFO').upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(level=level, format='%(asctime)s %(levelname)s %(message)s')


def run_server() -> None:
    """Start the API HTTP server and handle SIGTERM/SIGINT cleanly."""
    configure_logging()
    host = os.getenv('API_HOST', DEFAULT_HOST)
    port = _parse_port(os.getenv('API_PORT', str(DEFAULT_PORT)), default=DEFAULT_PORT)
    max_concurrent = _parse_positive_int('API_MAX_CONCURRENT', DEFAULT_MAX_CONCURRENT, maximum=512)
    store = PostgresStore()
    server = LabHTTPServer((host, port), handler_for(store), max_concurrent=max_concurrent)

    stop_event = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        LOG.info('Received signal %s; initiating graceful shutdown', signum)
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    previous_sigint = signal.signal(signal.SIGINT, handle_signal)
    previous_sigterm = signal.signal(signal.SIGTERM, handle_signal)

    LOG.info('API listening on %s:%d', host, port)
    try:
        server.serve_forever()
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)
        server.server_close()
        store.close()
        LOG.info('API shutdown complete')


if __name__ == '__main__':
    run_server()
