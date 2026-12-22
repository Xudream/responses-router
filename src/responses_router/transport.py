"""Upstream connections isolated per downstream handler."""

import time
from contextlib import contextmanager

import requests
from requests.adapters import HTTPAdapter


@contextmanager
def upstream(handler, route, prepared):
    data, headers, proxies = prepared
    session = handler.session
    session.trust_env = False
    if (route.proxy or "").strip().lower() in ("env", "system", "default"):
        proxies = requests.utils.get_environ_proxies(route.url)
    for attempt in range(route.attempts):
        session.cookies.clear()
        with session.post(
            route.url,
            data=data,
            headers=headers,
            proxies=proxies,
            stream=True,
            allow_redirects=False,
            timeout=(20, route.read_timeout),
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


def new_session():
    session = requests.Session()
    session.trust_env = False
    for scheme in ("http://", "https://"):
        session.mount(scheme, HTTPAdapter(pool_connections=8, pool_maxsize=1))
    return session
