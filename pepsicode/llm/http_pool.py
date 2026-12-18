"""Thread-safe HTTP/HTTPS Keep-Alive connection pool for model API requests.

Reuses TLS/TCP connections across sequential steps in a turn when running
against a direct endpoint, while transparently delegating to
``urllib.request.urlopen`` whenever proxies are configured or ``urlopen`` has
been monkeypatched (e.g. in tests).
"""

from __future__ import annotations

import http.client
import io
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit

_ORIG_URLOPEN = urllib.request.urlopen
_IDLE_TTL_SECONDS = 55.0
_MAX_IDLE_PER_HOST = 4
_PROXY_VARS = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_STALE_EXCEPTIONS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.CannotSendRequest,
    BrokenPipeError,
    ConnectionResetError,
)


def _has_proxy_env() -> bool:
    return any(os.environ.get(name) for name in _PROXY_VARS)


class _PooledResponse:
    """File-like wrapper returning a keep-alive HTTPConnection to the pool on close."""

    def __init__(
        self,
        pool: _ConnectionPool,
        key: tuple[str, str, int],
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn: http.client.HTTPConnection | None = conn
        self._resp = resp
        self.status = resp.status
        self.code = resp.status
        self.headers = resp.headers
        self.fp = resp.fp
        self._closed = False
        self._eof = False

    def read(self, amt: int | None = None) -> bytes:
        data = self._resp.read(amt)
        if amt is None or not data:
            self._eof = True
        return data

    def readline(self, limit: int = -1) -> bytes:
        line = self._resp.readline(limit)
        if not line:
            self._eof = True
        return line

    def __iter__(self):
        while True:
            line = self.readline()
            if not line:
                break
            yield line

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        conn, self._conn = self._conn, None
        if conn is None:
            return
        reusable = self._eof and not self._resp.will_close and self._resp.isclosed()
        if not reusable and self._eof and not self._resp.will_close:
            # Ensure chunked/keep-alive response marks itself closed once drained.
            try:
                if not self._resp.read(1):
                    reusable = self._resp.isclosed()
            except Exception:  # noqa: BLE001
                reusable = False
        if reusable:
            self._pool.release(self._key, conn)
        else:
            try:
                self._resp.close()
            finally:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def __enter__(self) -> _PooledResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _ConnectionPool:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, int], list[tuple[float, http.client.HTTPConnection]]] = {}
        self._ssl_context: ssl.SSLContext | None = None

    def _get_ssl_context(self) -> ssl.SSLContext:
        if self._ssl_context is None:
            self._ssl_context = ssl.create_default_context()
        return self._ssl_context

    def acquire(self, key: tuple[str, str, int], timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                last_used, conn = bucket.pop()
                if now - last_used <= _IDLE_TTL_SECONDS and conn.sock is not None:
                    conn.timeout = timeout
                    try:
                        conn.sock.settimeout(timeout)
                    except OSError:
                        try:
                            conn.close()
                        except Exception:  # noqa: BLE001
                            pass
                        continue
                    return conn, True
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        scheme, host, port = key
        if scheme == "https":
            return http.client.HTTPSConnection(host, port, timeout=timeout, context=self._get_ssl_context()), False
        return http.client.HTTPConnection(host, port, timeout=timeout), False

    def release(self, key: tuple[str, str, int], conn: http.client.HTTPConnection) -> None:
        if conn.sock is None:
            return
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= _MAX_IDLE_PER_HOST:
                _, oldest = bucket.pop(0)
                try:
                    oldest.close()
                except Exception:  # noqa: BLE001
                    pass
            bucket.append((time.monotonic(), conn))

    def close_all(self) -> None:
        with self._lock:
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for _, conn in bucket:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass


_POOL = _ConnectionPool()


def pooled_urlopen(request: urllib.request.Request, *, timeout: float) -> Any:
    """Open an HTTP(S) request reusing keep-alive connections when safe."""
    if urllib.request.urlopen is not _ORIG_URLOPEN or _has_proxy_env():
        return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310
    parsed = urlsplit(request.full_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    key = (parsed.scheme, parsed.hostname, port)
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    headers = dict(request.header_items())
    if not any(k.lower() == "connection" for k in headers):
        headers["Connection"] = "keep-alive"
    body = request.data
    method = request.get_method()

    for attempt in range(2):
        conn, reused = _POOL.acquire(key, timeout)
        try:
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            break
        except _STALE_EXCEPTIONS as error:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            if reused and attempt == 0:
                continue
            raise urllib.error.URLError(error) from error
        except OSError as error:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
            if isinstance(error, TimeoutError):
                raise
            raise urllib.error.URLError(error) from error

    if resp.status >= 400:
        try:
            raw = resp.read()
        finally:
            if not resp.will_close and resp.isclosed():
                _POOL.release(key, conn)
            else:
                try:
                    resp.close()
                finally:
                    try:
                        conn.close()
                    except Exception:  # noqa: BLE001
                        pass
        raise urllib.error.HTTPError(
            request.full_url,
            resp.status,
            resp.reason,
            resp.headers,
            io.BytesIO(raw),
        )
    return _PooledResponse(_POOL, key, conn, resp)
