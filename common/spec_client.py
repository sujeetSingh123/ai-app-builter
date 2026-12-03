"""HTTP client for the replicated spec store.

The spec store runs as a main and a backup (services/spec_store/main.py).
Only the main answers requests; the backup answers 503 with the header
`X-Spec-Store-Role: backup`. Clients are given every spec-store address in
SPEC_STORE_URLS and this transport finds the main:

  * it sends the request to the address that worked last time;
  * if that address cannot be reached, or answers "I am the backup", it
    tries the next one, and keeps going round for up to FAILOVER_WAIT_S
    seconds, which covers the time the backup needs to take over
    (lease expiry plus one check);
  * any other answer, including errors, is returned to the caller as is.

Callers keep writing URLs as SPEC_STORE_URL + path; the transport only
swaps the scheme/host/port.

Retries are limited to cases where repeating the request is harmless:
  * the request never reached a main (connection refused, or an explicit
    "not the main" answer);
  * a main that dies mid-request (dropped connection, or no answer within
    the read timeout) for GET/PATCH, and for version saves, which carry a
    task id: the spec store turns a repeated save into a "duplicate" answer
    instead of a second version. Creating an app (POST /apps) is not
    retried in that case, so a lost answer cannot create the app twice.

Timeouts are short (2 s to connect, 10 s to answer): spec-store calls take
milliseconds, and a killed node's address can swallow packets instead of
refusing them, which would otherwise stall a caller for its full timeout.
"""

import logging
import os
import threading
import time
from typing import List, Optional

import httpx

log = logging.getLogger("spec_client")

ROLE_HEADER = "X-Spec-Store-Role"
FAILOVER_WAIT_S = float(os.environ.get("SPEC_STORE_FAILOVER_WAIT", "20"))
NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
MAYBE_SENT = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError, httpx.ReadTimeout)
TIMEOUT = httpx.Timeout(10.0, connect=2.0)


def safe_to_repeat(request: httpx.Request) -> bool:
    return request.method in ("GET", "PATCH") or request.url.path.endswith("/versions")


def spec_store_urls() -> List[str]:
    urls = os.environ.get("SPEC_STORE_URLS") or os.environ.get("SPEC_STORE_URL", "http://spec-store:8000")
    return [u.strip().rstrip("/") for u in urls.split(",") if u.strip()]


# What callers put in front of their paths. The transport replaces the host.
SPEC_STORE_URL = spec_store_urls()[0]


class FailoverTransport(httpx.BaseTransport):
    def __init__(self, urls: Optional[List[str]] = None, wait_s: float = FAILOVER_WAIT_S) -> None:
        self.urls = [httpx.URL(u) for u in (urls or spec_store_urls())]
        self.wait_s = wait_s
        self.inner = httpx.HTTPTransport()
        self.current = 0
        self.lock = threading.Lock()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        deadline = time.monotonic() + self.wait_s
        with self.lock:
            start = self.current
        tried = 0
        last_error: Optional[Exception] = None
        while True:
            idx = (start + tried) % len(self.urls)
            base = self.urls[idx]
            request.url = request.url.copy_with(scheme=base.scheme, host=base.host, port=base.port)
            request.headers["Host"] = base.netloc.decode("ascii")
            try:
                resp = self.inner.handle_request(request)
            except NEVER_SENT as exc:
                last_error = exc
            except MAYBE_SENT as exc:
                if not safe_to_repeat(request):
                    raise
                last_error = exc
            else:
                if resp.status_code == 503 and resp.headers.get(ROLE_HEADER, "") != "primary":
                    resp.read()
                    resp.close()
                    last_error = httpx.HTTPStatusError("spec store at %s is not the main" % base,
                                                       request=request, response=resp)
                else:
                    with self.lock:
                        if self.current != idx:
                            log.info("spec store main is now %s", base)
                        self.current = idx
                    return resp
            tried += 1
            if tried % len(self.urls) == 0:
                if time.monotonic() >= deadline:
                    raise httpx.ConnectError("no spec store main found: %s" % last_error, request=request)
                time.sleep(0.5)

    def close(self) -> None:
        self.inner.close()


def client(**kwargs) -> httpx.Client:
    """An httpx.Client that always talks to the current spec-store main.
    Uses this module's short timeouts; a `timeout` argument is ignored."""
    kwargs.pop("timeout", None)
    return httpx.Client(transport=FailoverTransport(), timeout=TIMEOUT, **kwargs)
