"""Upstream connections isolated per downstream handler."""

import time
from contextlib import contextmanager

import requests
from requests.adapters import HTTPAdapter
from requests.exceptions import ChunkedEncodingError, RequestException


@contextmanager
def upstream(handler, route, prepared):
    data, headers, proxies = prepared
    session = handler.session
    session.trust_env = False
    if (route.proxy or "").strip().lower() in ("env", "system", "default"):
        proxies = requests.utils.get_environ_proxies(route.url)
    read_timeout = route.read_timeout
    if getattr(route, "total_timeout", 0):
        read_timeout = min(read_timeout, max(1, route.total_timeout))
    for attempt in range(route.attempts):
        session.cookies.clear()
        with session.post(
            route.url,
            data=data,
            headers=headers,
            proxies=proxies,
            stream=True,
            allow_redirects=False,
            timeout=(20, read_timeout),
        ) as response:
            delay = response.headers.get("Retry-After", str(2**attempt))
            if (
                attempt + 1 == route.attempts
                or response.status_code not in (429, 503)
                or not delay.isdigit()
                or len(delay) > 2
                or int(delay) > 10
            ):
                yield response
                return
        time.sleep(int(delay))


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


def iter_lines(response):
    """Yield decoded SSE lines from *response* without request-layer buffering."""
    buf = bytearray()
    for chunk in iter_chunks(response):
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
        session.mount(scheme, HTTPAdapter(pool_connections=8, pool_maxsize=1))
    return session
