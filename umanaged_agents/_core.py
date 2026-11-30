# Extracted from MVPD sdk/python/mvpd/_core.py (sha256 07f1054b5fb57927520cffd6ca4ee241f2c9c0af794b97f1f0f1af162a2ab569); renamed to MVPP.
"""Transport, errors and typed objects for the MVPP public protocol (mvpp-public-v1-draft.1)."""
from __future__ import annotations

import http.client
import json
from importlib.metadata import version
import os
import queue
import random
import ssl
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

from urllib3 import Timeout
from urllib3.exceptions import HTTPError

from .api_client import ApiClient
from .configuration import Configuration

PROTOCOL = "mvpp-public-v1-draft.1"
VERSION = version("umanaged-agents-py")
USER_AGENT = "umanaged-agents-py/" + VERSION
# 429/500/503 per protocol 04 §5; 502/504 come from an entry proxy (ALB/Caddy) that got no answer from the API, the
# same as a transport error: the outcome is unknown, so only reads and keyed writes repeat.
_RETRY_STATUSES = {429, 500, 502, 503, 504}


class MVPPError(Exception):
    """Base class of SDK errors."""


class APIStatusError(MVPPError):
    """Non-2xx HTTP answer. `body` is the parsed error envelope."""

    def __init__(self, status_code: int, body: Any, request_id: Optional[str], operation: str):
        self.status_code = status_code
        self.body = body
        self.request_id = request_id
        self.operation = operation
        err = body.get("error", {}) if isinstance(body, dict) else {}
        err = err if isinstance(err, dict) else {}
        self.code = err.get("code")
        self.message = err.get("message") if isinstance(err.get("message"), str) else None
        detail = f" {self.message[:300]}" if self.message else ""
        super().__init__(f"{operation}: HTTP {status_code} {self.code or ''}{detail} (request_id={request_id})")


class BufferOverflow(MVPPError):
    """The SSE buffer filled because the consumer did not read: the stream was closed instead of dropping
    events. Recover from history (GET /events), e.g. with Turn.wait(), which does this automatically."""


class CursorLoop(MVPPError):
    """A list returned a cursor it had already returned: iteration stops instead of looping."""


class TransportError(MVPPError):
    """The request did not produce an HTTP answer (connection/read failure or timeout)."""

    def __init__(self, operation: str, cause: BaseException):
        self.operation = operation
        self.cause = cause
        super().__init__(f"{operation}: {type(cause).__name__}: {cause}")


class Obj:
    """Response object with attribute access; model_dump(mode="json") returns the HTTP fields."""

    def __init__(self, data: Dict[str, Any]):
        object.__setattr__(self, "_data", data)

    def __getattr__(self, name: str) -> Any:
        try:
            value = self._data[name]
        except KeyError:
            raise AttributeError(name) from None
        return _wrap(value)

    def __getitem__(self, key: str) -> Any:
        return _wrap(self._data[key])

    def get(self, key: str, default: Any = None) -> Any:
        return _wrap(self._data.get(key, default))

    def model_dump(self, mode: str = "json") -> Dict[str, Any]:
        return json.loads(json.dumps(self._data))

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._data!r})"

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, Obj) and other._data == self._data


def _wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return Obj(value)
    if isinstance(value, list):
        return [_wrap(v) for v in value]
    return value


class Page:
    """One page (`.data`, `.next_page`, `.total_count` where the list has one); iterating yields every item, fetching later pages."""

    def __init__(self, body: Dict[str, Any], fetch: Callable[[str], "Page"]):
        self._body = body
        self._fetch = fetch
        self.data = [_wrap(x) for x in body["data"]]
        self.next_page: Optional[str] = body.get("next_page")
        # #772: Agents and Sessions lists say how many rows match in all; other lists do not (None).
        self.total_count: Optional[int] = body.get("total_count")

    def __iter__(self) -> Iterator[Any]:
        page: Optional[Page] = self
        seen = set()
        while page is not None:
            yield from page.data
            nxt = page.next_page
            if nxt and nxt in seen:
                raise CursorLoop("next_page repeated")
            if nxt:
                seen.add(nxt)
            page = page._fetch(nxt) if nxt else None

    def model_dump(self, mode: str = "json") -> Dict[str, Any]:
        return json.loads(json.dumps(self._body))


class FilePage:
    """Files page (`.data`, `.has_more`, `.first_id`, `.last_id`); iteration continues with after_id."""

    def __init__(self, body: Dict[str, Any], fetch: Callable[[str], "FilePage"]):
        self._body = body
        self._fetch = fetch
        self.data = [_wrap(x) for x in body["data"]]
        self.has_more: bool = body["has_more"]
        self.first_id: Optional[str] = body.get("first_id")
        self.last_id: Optional[str] = body.get("last_id")

    def __iter__(self) -> Iterator[Any]:
        page: Optional[FilePage] = self
        seen = set()
        while page is not None:
            yield from page.data
            nxt = page.last_id if page.has_more else None
            if page.has_more and not nxt:
                raise CursorLoop("has_more without last_id")
            if nxt and nxt in seen:
                raise CursorLoop("after_id repeated")
            if nxt:
                seen.add(nxt)
            page = page._fetch(nxt) if nxt else None

    def model_dump(self, mode: str = "json") -> Dict[str, Any]:
        return json.loads(json.dumps(self._body))


class BinaryResponse:
    def __init__(self, content: bytes, headers: Dict[str, str]):
        self.content = content
        self.headers = headers

    def read(self) -> bytes:
        return self.content

    def write_to_file(self, path: Any) -> None:
        Path(path).write_bytes(self.content)


class Transport:
    def __init__(self, api_key: str, base_url: str, timeout: float, max_retries: int, ssl_context: Optional[ssl.SSLContext] = None):
        if not api_key:
            raise ValueError("api_key is required")
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError("base_url must be an http(s) URL")
        self.api_key = api_key
        self.origin = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        self.scheme = parsed.scheme
        self.host = parsed.hostname
        self.port = parsed.port
        self.prefix = parsed.path.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        # Certificate and host name are always verified; ssl_context only changes which CAs are trusted.
        if self.scheme == "https" and ssl_context is None:
            if os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
                ssl_context = ssl.create_default_context()
            else:
                import certifi

                ssl_context = ssl.create_default_context(cafile=certifi.where())
        self.ssl_context = ssl_context
        config = Configuration(host=base_url, retries=False)
        config.api_key["ApiKey"] = api_key
        self.openapi = ApiClient(config)
        self.openapi.user_agent = USER_AGENT
        self.pool = self.openapi.rest_client.pool_manager
        if ssl_context is not None:
            self.pool.connection_pool_kw["ssl_context"] = ssl_context

    def connection(self, timeout: Optional[float] = None) -> http.client.HTTPConnection:
        t = timeout if timeout is not None else self.timeout
        if self.scheme == "https":
            return http.client.HTTPSConnection(self.host, self.port, timeout=t, context=self.ssl_context)
        return http.client.HTTPConnection(self.host, self.port, timeout=t)

    def url(self, path: str, query: Optional[Dict[str, Any]] = None) -> str:
        q = []
        for k, v in (query or {}).items():
            if v is None:
                continue
            if isinstance(v, (list, tuple)):
                q.extend((k, str(x)) for x in v)
            else:
                q.append((k, str(v).lower() if isinstance(v, bool) else str(v)))
        return self.prefix + "/v1" + path + ("?" + urllib.parse.urlencode(q) if q else "")

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Dict[str, Any]] = None,
        json_body: Any = None,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        extra_headers: Optional[Dict[str, str]] = None,
        raw: bool = False,
        deadline: Optional[float] = None,
    ) -> Any:
        headers = {"x-api-key": self.api_key, "accept": "application/json", "user-agent": USER_AGENT}
        if json_body is not None:
            body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        if content_type:
            headers["content-type"] = content_type
        headers.update(extra_headers or {})
        keyed = any(k.lower() == "idempotency-key" for k in headers)
        # Reads may retry; writes only with their original key and body (04 §5).
        # #518: a chunked-upload part (PUT) replaces itself when sent again, so it retries like a read.
        retryable = method in ("GET", "PUT") or keyed
        operation = f"{method} {path}"
        attempt = 0
        while True:
            try:
                timeout = self.timeout
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError()
                    timeout = min(timeout, remaining)
                resp = self.pool.request(
                    method, self.origin + self.url(path, query),
                    body=body, headers=headers, timeout=Timeout(total=timeout),
                    retries=False, redirect=False,
                )
                data = resp.data
                status = resp.status
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            except (OSError, HTTPError) as exc:
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError() from exc
                if retryable and attempt < self.max_retries:
                    attempt += 1
                    _sleep(attempt, None, deadline)
                    continue
                raise TransportError(operation, exc) from exc
            if 200 <= status < 300:
                if raw:
                    return BinaryResponse(data, resp_headers)
                return json.loads(data.decode("utf-8")) if data else None
            try:
                parsed = json.loads(data.decode("utf-8"))
            except ValueError:
                parsed = {"raw": data.decode("utf-8", "replace")}
            if retryable and status in _RETRY_STATUSES and attempt < self.max_retries:
                attempt += 1
                _sleep(attempt, resp_headers.get("retry-after"), deadline)
                continue
            raise APIStatusError(status, parsed, resp_headers.get("request-id") or parsed.get("request_id"), operation)


def _sleep(attempt: int, retry_after: Optional[str], deadline: Optional[float] = None) -> None:
    delay = min(8.0, 0.5 * 2 ** (attempt - 1))
    if retry_after:
        try:
            delay = max(delay, float(retry_after))
        except ValueError:
            pass
    delay += random.uniform(0, delay / 4)
    if deadline is not None and time.monotonic() + delay >= deadline:
        raise TimeoutError()
    time.sleep(delay)


def multipart(fields: Dict[str, str], filename: str, content: bytes, mime: str) -> tuple:
    boundary = "mvpp-" + uuid.uuid4().hex
    out = bytearray()
    for name, value in fields.items():
        out += f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode()
    safe = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
    out += (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{safe}\"\r\n"
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    out += content + f"\r\n--{boundary}--\r\n".encode()
    return bytes(out), "multipart/form-data; boundary=" + boundary


class EventStream:
    """SSE subscription. Entering connects (HTTP 200 checked) and starts a bounded background
    buffer before the caller sends anything; iterating yields Event objects; close() only ends
    the subscription and never cancels server-side execution. EOF ends iteration: it is not a
    completion signal. Heartbeat comments are not events. A full buffer is never resolved by
    dropping events: the stream closes and iteration raises BufferOverflow (recover from history).
    `get(timeout)` returns None on timeout, so a caller can enforce its own overall deadline."""

    _END = object()

    def __init__(self, transport: Transport, session_id: str, read_timeout: float = 60.0, buffer: int = 10000):
        self._t = transport
        self._path = "/sessions/" + urllib.parse.quote(session_id, safe="") + "/events/stream"
        self._read_timeout = read_timeout
        self._queue: "queue.Queue[Any]" = queue.Queue(maxsize=buffer + 1)  # +1: room for the end marker
        self._buffer = buffer
        self._conn: Optional[http.client.HTTPConnection] = None
        self._resp: Any = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._ended = False
        self.error: Optional[BaseException] = None

    def __enter__(self) -> "EventStream":
        operation = "GET " + self._path
        try:
            self._conn = self._t.connection(timeout=self._read_timeout)
            self._conn.request(
                "GET",
                self._t.url(self._path),
                headers={"x-api-key": self._t.api_key, "accept": "text/event-stream", "user-agent": USER_AGENT},
            )
            self._resp = self._conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            raise TransportError(operation, exc) from exc
        if self._resp.status != 200:
            data = self._resp.read()
            try:
                body = json.loads(data.decode("utf-8"))
            except ValueError:
                body = {}
            self._conn.close()
            raise APIStatusError(self._resp.status, body, self._resp.getheader("request-id"), operation)
        self._thread = threading.Thread(target=self._pump, name="mvpp-sse", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _put(self, item: Any) -> bool:
        # Never block forever on a slow consumer: wait briefly, then fail loudly (no silent drop).
        while not self._closed:
            if self._queue.qsize() >= self._buffer:
                self.error = BufferOverflow(f"SSE buffer of {self._buffer} events is full; stream closed, recover from history")
                return False
            try:
                self._queue.put(item, timeout=0.5)
                return True
            except queue.Full:
                continue
        return False

    def _pump(self) -> None:
        data: List[str] = []
        try:
            while not self._closed:
                line = self._resp.readline()
                if not line:
                    break
                text = line.decode("utf-8").rstrip("\r\n")
                if text == "":
                    if data:
                        if not self._put(Obj(json.loads("\n".join(data)))):
                            break
                    data = []
                elif text.startswith(":"):
                    continue  # heartbeat / comment
                elif text.startswith("data:"):
                    data.append(text[5:].lstrip(" "))
        except BaseException as exc:  # noqa: BLE001 - reported to the consumer
            if not self._closed:
                self.error = TransportError("GET " + self._path, exc)
        finally:
            self._shutdown()
            try:
                self._queue.put_nowait(self._END)
            except queue.Full:
                pass

    def get(self, timeout: Optional[float] = None) -> Optional[Obj]:
        """Next event, or None when nothing arrived within `timeout`. Raises StopIteration at the end
        (EOF/close) and the stream error (TransportError, BufferOverflow) if one occurred."""
        if self._ended or self._closed:
            raise StopIteration  # a closed stream is ended for its reader too
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is self._END:
            self._ended = True
            if self.error and not self._closed:
                raise self.error
            raise StopIteration
        return item

    def __iter__(self) -> Iterator[Obj]:
        while True:
            try:
                item = self.get()
            except StopIteration:
                return
            if item is not None:
                yield item

    def _shutdown(self) -> None:
        try:
            if self._conn is not None and self._conn.sock is not None:
                self._conn.sock.shutdown(2)
        except OSError:
            pass
        try:
            if self._conn is not None:
                self._conn.close()
        except OSError:
            pass

    def close(self) -> None:
        """End the subscription: closes the connection, stops the reader thread, drops the buffer."""
        if self._closed:
            return
        self._closed = True
        self._shutdown()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
