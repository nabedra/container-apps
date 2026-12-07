"""HTTP/1.1 + JSON over TLS to the admin API. Plan: Contracts, Decisions ("Admin API").

- Several endpoints with failover: one reachable endpoint is enough. The last endpoint that
  answered is tried first.
- Every write (``PUT``, ``POST``, ``DELETE``) carries an ``Idempotency-Key``, the same on
  every retry of that call, so a retry after a lost answer is applied once (rule
  "Idempotency keys"). ``expected_revision`` travels as ``If-Match``.
- Lists page lazily with ``limit`` and ``page_token``; streams are newline-delimited JSON.
"""

from __future__ import annotations

import http.client
import io
import json
import math
import queue
import select
import socket
import ssl
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from functools import partial
from typing import Any, Callable, Dict, Generic, Iterator, List, Optional, Sequence, Tuple, TypeVar, cast, overload
from urllib.parse import quote, urlencode, urlsplit

from ._version import __version__ as _version
from .credentials import Credentials
from .errors import (
    ContainerAppsError,
    TransportError,
    UnavailableError,
    UnknownOutcomeError,
    ValidationError,
    error_from_response,
)

__all__ = ["Transport", "ListResult", "seg"]

T = TypeVar("T")

DEFAULT_PORT = 7400
DEFAULT_TIMEOUT = 30.0
PAGE_LIMIT = 100
MAX_BODY = 64 * 1024 * 1024
MAX_LINE = 16 * 1024 * 1024
_WRITE = {"PUT", "POST", "DELETE", "PATCH"}
_DNS_SLOTS = threading.BoundedSemaphore(8)


def seg(name: Any) -> str:
    """One URL path segment."""
    return quote(str(name), safe="")


def _parse_endpoint(ep: str) -> Tuple[str, int]:
    s = ep.strip()
    if "://" not in s:
        s = "https://" + s
    try:
        u = urlsplit(s)
        port = u.port or DEFAULT_PORT
    except ValueError:
        raise TransportError("bad HTTPS endpoint") from None
    if u.scheme != "https":
        raise TransportError(f"endpoint {ep!r}: only https is supported")
    if not u.hostname:
        raise TransportError(f"bad endpoint {ep!r}")
    return u.hostname, port


class _Sent(Exception):
    """The request left this process and no answer came back."""


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("endpoint deadline exceeded")
    return remaining


_SocketAddress = tuple[int, int, int, str, Any]


def _resolve(address: Tuple[str, int], deadline: float) -> Sequence[_SocketAddress]:
    try:
        return socket.getaddrinfo(*address, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except socket.gaierror:
        pass

    replies: queue.Queue[Sequence[_SocketAddress] | OSError] = queue.Queue(1)
    if not _DNS_SLOTS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError("endpoint resolution deadline exceeded")

    def resolve_in_background() -> None:
        try:
            replies.put(socket.getaddrinfo(*address, type=socket.SOCK_STREAM))
        except OSError as error:
            replies.put(error)
        finally:
            _DNS_SLOTS.release()

    try:
        threading.Thread(target=resolve_in_background, daemon=True).start()
    except RuntimeError as error:
        _DNS_SLOTS.release()
        raise OSError("could not start endpoint resolver") from error
    try:
        result = replies.get(timeout=_remaining(deadline))
    except queue.Empty:
        raise TimeoutError("endpoint resolution deadline exceeded") from None
    if isinstance(result, OSError):
        raise result
    return result


def _dial_until(address: Tuple[str, int], source: Optional[Tuple[str, int]], deadline: float) -> socket.socket:
    last_error: Optional[OSError] = None
    for family, kind, protocol, _, target in _resolve(address, deadline):
        sock = None
        try:
            remaining = _remaining(deadline)
            sock = socket.socket(family, kind, protocol)
            sock.settimeout(remaining)
            if source is not None:
                sock.bind(source)
            sock.connect(target)
            sock.settimeout(_remaining(deadline))
            return sock
        except OSError as error:
            if sock is not None:
                sock.close()
            last_error = error
    if last_error is not None:
        raise last_error
    raise OSError("endpoint has no resolved addresses")


class _DeadlineReader(io.RawIOBase):
    """Rebudget before every socket read beneath HTTPResponse's buffered parser."""

    def __init__(self, sock: socket.socket, deadline: float) -> None:
        self._sock = sock
        self._deadline = deadline
        self._source = cast(io.RawIOBase, sock.makefile("rb", buffering=0))

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> Optional[int]:
        self._sock.settimeout(_remaining(self._deadline))
        return self._source.readinto(buffer)

    def close(self) -> None:
        self._source.close()
        super().close()


class _ResponseSocket:
    """The socket interface HTTPResponse uses to open its response file."""

    def __init__(self, source: io.RawIOBase) -> None:
        self._source = source

    def makefile(self, mode: str) -> io.BufferedReader:
        return io.BufferedReader(self._source)


class _StreamReader(io.RawIOBase):
    """Wait for TLS input in short intervals so disconnect can wake a blocked stream."""

    def __init__(self, sock: socket.socket, idle_timeout: float) -> None:
        self.sock = sock
        self.idle_timeout: Optional[float] = idle_timeout
        self._cancelled = threading.Event()
        # Keep the socket descriptor referenced if HTTPConnection releases its socket
        # when reading headers that advertise Connection: close.
        self._source = sock.makefile("rb", buffering=0)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        deadline = None if self.idle_timeout is None else time.monotonic() + self.idle_timeout
        while not self._cancelled.is_set():
            try:
                size = self.sock.recv_into(buffer)
                if self._cancelled.is_set():
                    break
                return size
            except ssl.SSLWantWriteError:
                readers, writers = [], [self.sock]
            except (BlockingIOError, ssl.SSLWantReadError):
                readers, writers = [self.sock], []
            delay = 0.1 if deadline is None else min(0.1, _remaining(deadline))
            select.select(readers, writers, [], delay)
        raise OSError("the cluster connection is closed")

    def cancel(self) -> None:
        self._cancelled.set()
        with suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)

    def close(self) -> None:
        self._source.close()
        super().close()


class _DeadlineConnection(http.client.HTTPSConnection):
    deadline: Optional[float] = None

    def send(self, data: Any) -> None:
        if self.sock is not None and self.deadline is not None:
            self.sock.settimeout(_remaining(self.deadline))
        super().send(data)


class Transport:
    def __init__(self, endpoints: List[str], credentials: Credentials, timeout: float = DEFAULT_TIMEOUT) -> None:
        if isinstance(endpoints, str):
            endpoints = [endpoints]
        if not endpoints:
            raise TransportError("at least one endpoint is needed")
        self.endpoints = [str(e) for e in endpoints]
        self._addrs = [_parse_endpoint(e) for e in self.endpoints]
        self.credentials = credentials
        token = credentials.token
        if token is not None and (not isinstance(token, str) or not token.isascii()
                                  or any(ord(char) <= 32 or ord(char) == 127 for char in token)):
            raise ValidationError("bearer token must be an ASCII string without spaces or control characters")
        try:
            self.timeout = float(timeout)
        except (TypeError, ValueError, OverflowError):
            raise ValidationError("timeout must be a positive number of seconds") from None
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValidationError("timeout must be a positive number of seconds")
        pem = credentials.ca_pem()
        try:
            self._ctx = ssl.create_default_context(cadata=pem or None)
        except (ValueError, ssl.SSLError):
            raise TransportError("invalid cluster CA") from None
        self._preferred = 0
        self._lock = threading.Lock()
        self._call_budget = threading.local()
        self._conn: Optional[_DeadlineConnection] = None
        self._conn_index = -1
        self._streams: dict[http.client.HTTPSConnection, _StreamReader] = {}
        self._closed = False

    # ── connections ──────────────────────────────────────────────────────────────────
    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._drop()
            for reader in self._streams.values():
                reader.cancel()
            self._streams.clear()

    def _close_stream(self, conn: http.client.HTTPSConnection) -> None:
        with self._lock:
            reader = self._streams.pop(conn, None)
            if reader is not None:
                reader.close()
            conn.close()

    def _drop(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
        self._conn = None
        self._conn_index = -1

    @contextmanager
    def _before(self, deadline: Optional[float]) -> Iterator[None]:
        previous = getattr(self._call_budget, "deadline", None)
        if deadline is not None:
            self._call_budget.deadline = deadline if previous is None else min(deadline, previous)
        try:
            yield
        finally:
            self._call_budget.deadline = previous

    @contextmanager
    def _request_lock(self) -> Iterator[None]:
        deadline = getattr(self._call_budget, "deadline", None)
        locked = (self._lock.acquire() if deadline is None
                  else self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())))
        if not locked:
            raise TransportError("request deadline exceeded while waiting for the connection")
        try:
            yield
        finally:
            self._lock.release()

    def _new_conn(self, i: int, timeout: Optional[float], deadline: Optional[float] = None) -> _DeadlineConnection:
        host, port = self._addrs[i]
        conn = _DeadlineConnection(host, port, context=self._ctx, timeout=timeout)
        if deadline is not None:
            budget = deadline

            def dial(address: Tuple[str, int], timeout: Any, source_address: Optional[Tuple[str, int]]) -> socket.socket:
                return _dial_until(address, source_address, budget)

            setattr(conn, "_create_connection", dial)  # HTTPConnection's dial hook, before TLS.
        conn.connect()  # raises OSError / ssl.SSLError
        return conn

    def _order(self) -> List[int]:
        n = len(self._addrs)
        return [(self._preferred + k) % n for k in range(n)]

    def _headers(self, body: Optional[bytes], extra: Dict[str, str]) -> Dict[str, str]:
        h = {
            "Accept": "application/json",
            "User-Agent": f"nabedra-container-apps-python/{_version}",
        }
        if self.credentials.token:
            h["Authorization"] = f"Bearer {self.credentials.token}"
        if body is not None:
            h["Content-Type"] = "application/json"
        h.update(extra)
        return h

    # ── one exchange ─────────────────────────────────────────────────────────────────
    def _exchange(self, i: int, method: str, path: str, body: Optional[bytes],
                  headers: Dict[str, str]) -> Tuple[int, bytes, Optional[str]]:
        """Sends on endpoint ``i`` reusing the kept-alive connection. Raises ``OSError`` if
        nothing was sent, ``_Sent`` if the request went out and the answer was lost."""
        deadline = time.monotonic() + self.timeout
        call_deadline = getattr(self._call_budget, "deadline", None)
        if call_deadline is not None:
            deadline = min(deadline, call_deadline)
        _remaining(deadline)
        if self._conn is not None and self._conn.sock is not None:
            # There is no outstanding request. Readability means the peer closed,
            # reset or sent unsolicited data on the idle connection.
            if select.select([self._conn.sock], [], [], 0)[0]:
                self._drop()
        if self._conn is None or self._conn_index != i:
            self._drop()
            self._conn = self._new_conn(i, self.timeout, deadline)
            self._conn_index = i
        conn = self._conn
        conn.deadline = deadline

        def response(sock: socket.socket, debuglevel: int = 0, method: Optional[str] = None) -> http.client.HTTPResponse:
            peer = cast(socket.socket, _ResponseSocket(_DeadlineReader(sock, deadline)))
            return http.client.HTTPResponse(peer, debuglevel=debuglevel, method=method)

        # getresponse calls this factory synchronously; the reader retains its deadline.
        conn.response_class = cast(type[http.client.HTTPResponse], response)
        try:
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(MAX_BODY + 1)
            if len(data) > MAX_BODY:
                self._drop()
                raise TransportError("answer too large")
            # Passing a size to HTTPResponse.read disables its short-read check.
            if resp.length:
                raise http.client.IncompleteRead(data, resp.length)
        except (OSError, http.client.HTTPException) as e:
            self._drop()
            raise _Sent(str(e)) from None
        if resp.will_close:
            self._drop()
        return resp.status, data, resp.getheader("ETag")

    def _response_error(self, status: int, decoded: Any, secret_value: Any = None) -> ContainerAppsError:
        # 3xx bodies convey no terminal API error or success.
        err = error_from_response(status, decoded if status >= 400 else None)
        for secret in (self.credentials.token, secret_value):
            if secret and isinstance(secret, str):
                err.message = err.message.replace(secret, "[redacted]")
                err.code = err.code.replace(secret, "[redacted]")
                if err.request_id:
                    err.request_id = err.request_id.replace(secret, "[redacted]")
        err.args = (err.message,)
        return err

    @staticmethod
    def _decode(status: int, data: bytes) -> Any:
        if not data:
            return None
        try:
            return json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            if not 200 <= status < 300:
                return None
            raise TransportError(f"answer is not JSON (HTTP {status})") from None

    # ── requests ─────────────────────────────────────────────────────────────────────
    def request(self, method: str, path: str, body: Any = None, *, params: Optional[Dict[str, Any]] = None,
                if_match: Optional[int] = None, idempotency_key: Optional[str] = None) -> Any:
        """One API call with failover. Returns the decoded JSON (``None`` for an empty answer)."""
        value, _ = self._request(method, path, body, params=params, if_match=if_match,
                                 idempotency_key=idempotency_key)
        return value

    def request_with_etag(self, method: str, path: str, body: Any,
                          if_match: Optional[int] = None) -> Tuple[Any, Optional[int]]:
        value, etag = self._request(method, path, body, if_match=if_match)
        if etag and len(etag) > 2 and etag[0] == '"' and etag[-1] == '"':
            version = etag[1:-1]
            if len(version) <= 20 and version.isascii() and version.isdecimal():
                return value, int(version)
        return value, None

    def _request(self, method: str, path: str, body: Any, *, params: Optional[Dict[str, Any]] = None,
                 if_match: Optional[int] = None, idempotency_key: Optional[str] = None
                 ) -> Tuple[Any, Optional[str]]:
        method = method.upper()
        url = path + _query(params)
        try:
            payload = None if body is None else json.dumps(
                body, separators=(",", ":"), allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise ValidationError("request body is not valid JSON") from None
        extra: Dict[str, str] = {}
        if if_match is not None:
            try:
                extra["If-Match"] = str(int(if_match))
            except (TypeError, ValueError, OverflowError):
                raise ValidationError("expected revision must be an integer") from None
        key: Optional[str] = None
        if method in _WRITE:
            key = idempotency_key or str(uuid.uuid4())
            extra["Idempotency-Key"] = key
        headers = self._headers(payload, extra)

        sent = False
        last: Optional[BaseException] = None
        unavailable: Optional[UnavailableError] = None
        unknown: Optional[UnknownOutcomeError] = None
        unknown_retried = False
        with self._request_lock():
            if self._closed:
                raise TransportError("the cluster connection is closed")
            order = self._order()
            k = 0
            while k < len(order):
                i = order[k]
                try:
                    status, data, etag = self._exchange(i, method, url, payload, headers)
                except _Sent as e:
                    sent, last = True, e
                    k += 1
                    continue
                except (OSError, ssl.SSLError, http.client.HTTPException) as e:
                    last = e
                    k += 1
                    continue
                decoded = self._decode(status, data)
                if 200 <= status < 300:
                    self._preferred = i
                    return decoded, etag
                if payload is not None:
                    # The server may reject a body before consuming it. In that case
                    # HTTP/1.1 cannot safely use this connection for another request.
                    self._drop()
                secret_value = body.get("value") if path.startswith("/v1/secrets/") and isinstance(body, dict) else None
                err = self._response_error(status, decoded, secret_value)
                if isinstance(err, UnavailableError):
                    unavailable = err
                    k += 1
                    continue
                if isinstance(err, UnknownOutcomeError) and key is not None:
                    err.idempotency_key = key
                    unknown = err
                    if not unknown_retried:
                        unknown_retried = True  # same key: applied once, or the stored answer
                        time.sleep(0.2)
                    else:
                        k += 1
                    continue
                self._preferred = i
                raise err
        if unknown is not None:
            raise unknown
        if sent and key is not None:
            raise UnknownOutcomeError(
                f"{method} {path}: the request was sent and no answer came back ({last}); "
                "retrying is safe", idempotency_key=key)
        if unavailable is not None:
            raise unavailable
        raise TransportError(f"no endpoint reachable ({', '.join(self.endpoints)}): {last}")

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params)

    def paginate(self, path: str, factory: Callable[[Any], T], params: Optional[Dict[str, Any]] = None,
                 limit: int = PAGE_LIMIT) -> "ListResult[T]":
        return ListResult(self, path, factory, dict(params or {}), limit)

    # ── streams ──────────────────────────────────────────────────────────────────────
    def stream(self, path: str, params: Optional[Dict[str, Any]] = None,
               read_timeout: Optional[float] = None) -> Iterator[bytes]:
        """Newline-delimited lines of a streaming ``GET``, on a dedicated connection.

        The first endpoint that answers serves the stream. ``read_timeout`` bounds the wait
        for each line (``None`` waits as long as the server keeps the stream open)."""
        url = path + _query(params)
        headers = self._headers(None, {"Accept": "application/x-ndjson"})
        last: Optional[BaseException] = None
        with self._lock:
            if self._closed:
                raise TransportError("the cluster connection is closed")
        for i in self._order():
            conn: Optional[http.client.HTTPSConnection] = None
            try:
                with self._lock:
                    if self._closed:
                        raise TransportError("the cluster connection is closed")
                    conn = self._new_conn(i, self.timeout)
                    sock = conn.sock
                    if sock is None:
                        conn.close()
                        raise OSError("no TLS socket")
                    reader = _StreamReader(sock, self.timeout)
                    self._streams[conn] = reader
                conn.request("GET", url, headers=headers)
                sock.setblocking(False)

                def response(sock: socket.socket, debuglevel: int = 0,
                             method: Optional[str] = None) -> http.client.HTTPResponse:
                    return http.client.HTTPResponse(cast(socket.socket, _ResponseSocket(reader)),
                                                    debuglevel=debuglevel, method=method)

                conn.response_class = cast(type[http.client.HTTPResponse], response)
                resp = conn.getresponse()
                if 200 <= resp.status < 300:
                    self._preferred = i
                    reader.idle_timeout = read_timeout
                    return _lines(resp, partial(self._close_stream, conn))
                data = resp.read(MAX_BODY)
                resp.close()
            except (OSError, ssl.SSLError, http.client.HTTPException) as e:
                if conn is not None:
                    self._close_stream(conn)
                last = e
                continue
            self._close_stream(conn)
            err = self._response_error(resp.status, self._decode(resp.status, data))
            if isinstance(err, UnavailableError):
                last = err
                continue
            raise err
        if isinstance(last, ContainerAppsError):
            raise last
        raise TransportError(f"no endpoint reachable ({', '.join(self.endpoints)}): {last}")


class _ChunkedResponseReader(io.RawIOBase):
    """Keep the chunk decoder's premature-EOF errors visible to the line reader."""

    def __init__(self, response: http.client.HTTPResponse) -> None:
        self._response = response

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        # HTTPResponse.readline() uses peek() for chunked bodies. peek() can
        # turn a missing terminating chunk into EOF. read1() preserves that
        # error and returns available bytes without filling the whole buffer.
        data = self._response.read1(len(buffer))
        buffer[:len(data)] = data
        return len(data)


def _lines(resp: http.client.HTTPResponse, close: Callable[[], None]) -> Iterator[bytes]:
    reader = io.BufferedReader(_ChunkedResponseReader(resp)) if resp.chunked else resp
    try:
        while True:
            try:
                line = reader.readline(MAX_LINE + 1)
            except socket.timeout:
                raise TransportError("stream idle past its timeout") from None
            except (OSError, http.client.HTTPException) as e:
                raise TransportError(f"stream broken: {e}") from None
            if not line:
                if resp.length:
                    raise TransportError("stream ended before its declared length")
                return
            if len(line) > MAX_LINE:
                raise TransportError("stream line too long")
            if not line.endswith(b"\n"):
                raise TransportError("stream ended inside a line")
            yield line.removesuffix(b"\n").removesuffix(b"\r")
    finally:
        try:
            if reader is not resp:
                reader.close()
        finally:
            try:
                resp.close()
            finally:
                close()


def _query(params: Optional[Dict[str, Any]]) -> str:
    if not params:
        return ""
    items: List[Tuple[str, str]] = []
    for k, v in params.items():
        if v is None:
            continue
        if isinstance(v, bool):
            v = "1" if v else "0"
        elif isinstance(v, (list, tuple, set)):
            v = ",".join(str(x) for x in v)
        elif isinstance(v, dict):
            v = ",".join(f"{a}={b}" for a, b in v.items())
        items.append((k, str(v)))
    return ("?" + urlencode(items)) if items else ""


class ListResult(Generic[T]):
    """A lazily paged list: iterate it, index it, ``len()`` it. Pages are fetched on demand
    with ``limit`` and ``page_token`` and kept, so iterating twice does not refetch."""

    def __init__(self, transport: Optional[Transport], path: str, factory: Callable[[Any], T],
                 params: Dict[str, Any], limit: int, keep: Optional[Callable[[T], bool]] = None) -> None:
        self._t = transport
        self._path = path
        self._factory = factory
        self._params = params
        self._limit = limit
        self._keep = keep
        self._items: List[T] = []
        self._token: Optional[str] = None
        self._seen_tokens: set[str] = set()
        self._done = transport is None
        self._lock = threading.Lock()

    @classmethod
    def of(cls, items: List[T]) -> "ListResult[T]":
        r: ListResult[T] = cls(None, "", lambda x: x, {}, 0)
        r._items = list(items)
        return r

    def _fetch(self) -> None:
        assert self._t is not None
        params = dict(self._params)
        params["limit"] = self._limit
        if self._token:
            params["page_token"] = self._token
        data = self._t.request("GET", self._path, params=params)
        if isinstance(data, list):
            raw, token = data, None
        elif isinstance(data, dict):
            items = data.get("items")
            if items is None:
                items = next((v for v in data.values() if isinstance(v, list)), [])
            if not isinstance(items, list):
                raise TransportError("invalid page items in the server answer")
            raw = items
            token = data.get("next_page_token")
        else:
            raw, token = [], None
        if token and (not isinstance(token, str) or token in self._seen_tokens):
            raise TransportError("invalid or repeated page token")
        page = (self._factory(x) for x in raw)
        self._items.extend([item for item in page if self._keep is None or self._keep(item)])
        if token:
            self._seen_tokens.add(token)
        self._done = not token
        self._token = token

    def __iter__(self) -> Iterator[T]:
        i = 0
        while True:
            with self._lock:
                while i >= len(self._items) and not self._done:
                    self._fetch()
                if i == len(self._items):
                    return
                item = self._items[i]
            yield item
            i += 1

    def all(self) -> List[T]:
        with self._lock:
            while not self._done:
                self._fetch()
            return list(self._items)

    def __len__(self) -> int:
        return len(self.all())

    @overload
    def __getitem__(self, i: int) -> T: ...

    @overload
    def __getitem__(self, i: slice) -> List[T]: ...

    def __getitem__(self, i: int | slice) -> T | List[T]:
        if isinstance(i, slice) or i < 0:
            return self.all()[i]
        with self._lock:
            while i >= len(self._items) and not self._done:
                self._fetch()
            return self._items[i]

    def __bool__(self) -> bool:
        with self._lock:
            while not self._items and not self._done:
                self._fetch()
            return bool(self._items)

    def first(self) -> Optional[T]:
        return self[0] if self else None

    def __repr__(self) -> str:
        more = "" if self._done else ", ..."
        return f"ListResult({self._items!r}{more})"


def filtered(source: Iterator[T], keep: Callable[[T], bool]) -> "ListResult[T]":
    """A lazy list over another iterator (client-side filtering across collections)."""
    it = iter(source)

    class _Gen(ListResult[T]):
        def _fetch(self) -> None:
            for x in it:
                if keep(x):
                    self._items.append(x)
                    return
            self._done = True

    r: ListResult[T] = _Gen(None, "", lambda x: x, {}, 0)
    r._done = False
    return r
