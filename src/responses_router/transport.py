"""Upstream connections isolated per downstream handler."""

import queue
import select
import socket
import threading
import time
from contextlib import contextmanager
from functools import lru_cache

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import ChunkedEncodingError, RequestException


class ClientGone(Exception):
    """The downstream connection closed before the request finished."""


class StreamTimeout(Exception):
    """The request exceeded its total time budget."""


# Only the producer thread touches requests.Session. Register the socket before
# getresponse() so a disconnect can also interrupt a wait for response headers.
_active = threading.local()


class _ConnectionMixin:
    def connect(self):
        super().connect()
        # A DNS or TLS handshake can finish after the caller has already left.
        exchange = getattr(_active, "exchange", None)
        if exchange is not None:
            exchange.check()

    def getresponse(self, *args, **kwargs):
        exchange = getattr(_active, "exchange", None)
        if exchange is not None:
            exchange.sock = self.sock
            exchange.check()
        return super().getresponse(*args, **kwargs)

    def send(self, data):
        exchange = getattr(_active, "exchange", None)
        if exchange is not None:
            exchange.check()
        return super().send(data)


@lru_cache(maxsize=16)
def _tracked_pool(pool):
    class TrackedConnection(_ConnectionMixin, pool.ConnectionCls):
        pass

    class TrackedPool(pool):
        ConnectionCls = TrackedConnection

    return TrackedPool


class InterruptibleAdapter(HTTPAdapter):
    @staticmethod
    def _track(manager):
        # Copy the registry. urllib3 shares its default mapping across managers.
        pools = manager.pool_classes_by_scheme
        if issubclass(pools["http"].ConnectionCls, _ConnectionMixin):
            return
        manager.pool_classes_by_scheme = {
            scheme: _tracked_pool(pool) for scheme, pool in pools.items()
        }

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self._track(self.poolmanager)

    def proxy_manager_for(self, *args, **kwargs):
        manager = super().proxy_manager_for(*args, **kwargs)
        self._track(manager)
        return manager


class Exchange:
    """One bounded producer/consumer stream, including connection and retry time."""

    def __init__(self, handler):
        self.deadline = handler.deadline
        self.client = handler.connection
        self.session = handler.session
        self.sock = None
        self.stop = threading.Event()
        self.queue = queue.Queue(maxsize=8)
        self.next_poll = 0
        self.finished = threading.Event()
        self.ok = False
        self._closed = False
        self._close_lock = threading.Lock()

    def check(self):
        if self.stop.is_set():
            raise ClientGone()
        if self.deadline is not None:
            left = self.deadline - time.monotonic()
            if left <= 0:
                raise StreamTimeout()
            return left
        return float("inf")

    def _put(self, value):
        while True:
            try:
                self.queue.put(value, timeout=min(0.05, self.check()))
                return
            except queue.Full:
                continue

    def _get(self):
        while True:
            left = self.check()
            now = time.monotonic()
            if now >= self.next_poll:
                self.next_poll = now + 0.05
                try:
                    ready, _, _ = select.select([self.client], [], [], 0)
                    if ready and not self.client.recv(1, socket.MSG_PEEK):
                        raise ClientGone()
                except (OSError, ValueError) as exc:
                    raise ClientGone() from exc
            try:
                value = self.queue.get(timeout=min(0.05, left))
            except queue.Empty:
                continue
            self.check()
            if isinstance(value, Exception):
                raise value
            return value

    def _produce(self, route, prepared):
        data, headers, proxies = prepared
        if (route.proxy or "").strip().lower() in ("env", "system", "default"):
            proxies = requests.utils.get_environ_proxies(route.url)
        for attempt in range(route.attempts):
            left = self.check()
            self.session.cookies.clear()
            with self.session.post(
                route.url,
                data=data,
                headers=headers,
                proxies=proxies,
                stream=True,
                allow_redirects=False,
                timeout=(min(20, left), min(route.read_timeout, left)),
            ) as response:
                delay = response.headers.get("Retry-After", str(2**attempt))
                if (
                    attempt + 1 == route.attempts
                    or response.status_code not in (429, 503)
                    or not delay.isdigit()
                    or len(delay) > 2
                    or int(delay) > 10
                ):
                    self._put((response.status_code, response.headers))
                    for chunk in iter_chunks(response):
                        self._put(chunk)
                    return
            if self.wait_retry(int(delay)):
                return

    def wait_retry(self, delay):
        return self.stop.wait(min(delay, self.check()))

    def close_session(self):
        """Close the request's session at most once, from either thread."""
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        self.session.close()

    def run(self, route, prepared):
        _active.exchange = self
        try:
            try:
                self._produce(route, prepared)
            except Exception as exc:
                self._put(exc)
            else:
                self._put(None)
                self.ok = True
        except (ClientGone, StreamTimeout):
            # The consumer enforces the same absolute deadline independently.
            pass
        finally:
            del _active.exchange
            self.finished.set()
            if not self.ok or self.stop.is_set():
                self.close_session()

    def chunks(self):
        while True:
            chunk = self._get()
            if chunk is None:
                return
            yield chunk

    @property
    def content(self):
        return b"".join(self.chunks())


@contextmanager
def upstream(handler, route, prepared):
    exchange = Exchange(handler)
    thread = threading.Thread(target=exchange.run, args=(route, prepared), daemon=True)
    thread.start()
    try:
        exchange.status_code, exchange.headers = exchange._get()
        yield exchange
    finally:
        if exchange.finished.is_set():
            if not exchange.ok:
                # The producer ended abnormally; never reuse its session.
                handler.session = new_session()
                exchange.close_session()
        else:
            # shutdown wakes blocking reads even if the reader owns a file lock.
            # Retire this session so a late worker cannot affect a later request.
            exchange.stop.set()
            sock = exchange.sock
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except (OSError, ValueError):
                    pass
            handler.session = new_session()
            if exchange.finished.is_set():
                exchange.close_session()


def _translate_stream_error(exc):
    """read1() bypasses requests' exception translation; normalize to requests types."""
    if isinstance(exc, RequestException):
        return exc
    return ChunkedEncodingError(str(exc) or type(exc).__name__)


def iter_chunks(response, size=65536):
    """Yield response bytes as they arrive.

    ``requests.iter_content(chunk_size=None)`` and ``iter_lines()`` buffer until
    a full block (or EOF) for Content-Length responses; ``read1`` returns what
    is available immediately for both chunked and Content-Length bodies, and
    still decodes Content-Encoding.
    """
    raw = response.raw
    read1 = getattr(raw, "read1", None)
    if read1 is not None:
        while True:
            try:
                chunk = read1(size, decode_content=True)
            except Exception as exc:  # urllib3 ProtocolError/ReadTimeoutError/...
                raise _translate_stream_error(exc) from exc
            if not chunk:
                break
            yield chunk
    else:  # pragma: no cover - urllib3 < 2 fallback
        try:
            for chunk in response.iter_content(chunk_size=1):
                if chunk:
                    yield chunk
        except Exception as exc:
            raise _translate_stream_error(exc) from exc


def iter_lines(chunks):
    """Yield decoded SSE lines from byte chunks without request-layer buffering."""
    buf = bytearray()
    for chunk in chunks:
        buf.extend(chunk)
        start = 0
        while True:
            idx = buf.find(b"\n", start)
            if idx < 0:
                break
            yield bytes(buf[start:idx]).decode("utf-8", "replace").rstrip("\r")
            start = idx + 1
        if start:
            del buf[:start]
    if buf:
        yield bytes(buf).decode("utf-8", "replace").rstrip("\r")


def new_session():
    session = requests.Session()
    session.trust_env = False
    for scheme in ("http://", "https://"):
        session.mount(scheme, InterruptibleAdapter(pool_connections=8, pool_maxsize=1))
    return session
