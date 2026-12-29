"""HTTPS transport to one admin API endpoint (wire: ``docs/api/v3.md``).

Interface for the other SDK modules (everything else here is private):

- ``parse_endpoint(value) -> Endpoint``: endpoint normalization; ``Endpoint.origin`` is
  ``https://host:port``.
- ``Transport(endpoint, key, timeout)``: ``endpoint`` a string, ``key`` an ``ApiKey``, ``timeout``
  seconds per attempt. Opens nothing until the first call.
- ``transport.request(method, path, body=None, *, query=None, write=None, if_match=None,
  redact=(), budget=None) -> Any``: one API call; returns the decoded JSON (``None`` for an
  empty answer). ``budget``: at most that many seconds for the call's retry budget.
- ``transport.exchange(...)``: the same, returning a :class:`Response` (status, headers,
  request ID, data).
- ``transport.paginate(path, *, query=None, limit=None) -> list[Any]`` and
  ``transport.iter_pages(...)``: follow ``next_page_token``.
- ``transport.stream(path, *, query=None, idle_timeout=45.0, retry=True, budget=None,
  replace_invalid=False) -> Stream``: an NDJSON stream on its own connection.
- ``transport.close()``, ``transport.closed``, ``transport.endpoint``, ``transport.cluster_id``,
  ``transport.server_info``.
- ``transport.mask(text, redact=())`` and ``transport.mask_error(error, redact=())``: the one
  masking of wire values in errors (the key, caller-named secrets and their parts become ``***``).
  Every error built here passes through it; collection code that quotes a wire field in an
  error of its own does the same (``_common.wait_until`` does it for every wait).
- ``seg(value) -> str``: one percent-encoded path segment.
- ``retries_exhausted(error) -> bool``: the error was raised because the retry budget ran out on
  failures that may clear by themselves (no complete answer, ``503``, ``504``), not for an answer.
  The waits (``_common.wait_until``) absorb these between polls.

``write`` is the request's write class: ``"repeatable"`` or
``"non_repeatable"``. ``None`` is a read, whatever its method: a ``POST`` with ``write=None``
(``images:resolve``, ``usage-webhook:test``, ``webhooks/{name}:test``) is
sent and retried exactly like a ``GET``. A write carries one ``Idempotency-Key`` generated per
call and reused on every internal retry; a read carries none.

Retries, the same for every kind: a connection refused or reset, a TLS handshake that
fails before verification, a timeout or an EOF before a complete answer, ``503`` and ``504``
are retried within the budget (5 attempts, 5 minutes); a kept-alive connection that turns out
dead before any answer byte is resent once at no cost. Nothing else is retried (other statuses,
redirects, a failed certificate verification, a closed client). Only the error raised when the
budget runs out depends on the write class (below).

Errors: answers map to the classes (``errors.error_from_wire``); when the retry budget runs
out the final class depends on the attempts (``UnavailableError`` if every attempt was ``unavailable``;
``UnknownOutcomeError`` for a non-repeatable write any attempt of which may have reached the
daemon, carrying the code, message, request ID and status of the daemon's last ``504`` answer
when one arrived; ``TransportError`` otherwise). Redirects, TLS verification failures and a
closed client raise ``TransportError``. An ``incompatible_api`` answer or handshake raises ``UnavailableError``
(code ``incompatible_api``) and a cluster-ID mismatch ``AuthenticationError``; after either the
transport refuses every later call with the same error and sends nothing.

The key, caller-named secret values and their parts never appear in an exception; low-level
exceptions are never chained into public ones. The SDK logs nothing.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import queue
import random
import re
import select
import socket
import ssl
import threading
import time
import uuid
import weakref
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Literal, Mapping, Sequence, Union
from urllib.parse import quote

from ._json import NotJSON, decode, decode_at
from ._key import ApiKey
from ._version import __version__
from .errors import (
    AuthenticationError,
    ContainerAppsError,
    NotFoundError,
    TransportError,
    UnavailableError,
    UnknownOutcomeError,
    ValidationError,
    _WIRE_CODES,
    _malformed_answer,
    error_from_wire,
)

__all__ = [
    "API_VERSION",
    "DEFAULT_PORT",
    "Endpoint",
    "Query",
    "Response",
    "Stream",
    "Transport",
    "WriteKind",
    "parse_endpoint",
    "retries_exhausted",
    "seg",
]

API_VERSION = 3
DEFAULT_PORT = 7400
MAX_ATTEMPTS = 5
BUDGET_SECONDS = 300.0
BACKOFF_SECONDS = (0.5, 1.0, 2.0, 4.0)
JITTER = 0.2
STREAM_IDLE_SECONDS = 45.0
PAGE_MAX = 1000
MAX_BODY = 64 * 1024 * 1024
MAX_LINE = 16 * 1024 * 1024
MAX_HEAD = 64 * 1024
MAX_IDLE_CONNECTIONS = 8
_POLL = 0.1
_READ = 65536
_BLANK = " \t\n\r\x0b\x0c"  # what ``bytes.strip()`` strips: a stream line of only these is a keepalive
_SDK_MAJOR = int(__version__.split(".", 1)[0])
_SDK_LINE = ".".join(__version__.split(".")[:2])

WriteKind = Literal["repeatable", "non_repeatable"]
QueryValue = Union[str, int, float, bool, None, Sequence[Union[str, int, float, bool]]]
Query = Union[Mapping[str, QueryValue], Sequence[tuple[str, QueryValue]]]

_METHODS = frozenset({"GET", "POST", "PUT", "DELETE", "PATCH"})
_IN_PROGRESS = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, getattr(errno, "WSAEWOULDBLOCK", 10035)}


# ── endpoint ────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Endpoint:
    """A normalized endpoint: lowercase host (IPv6 without brackets) and port."""

    host: str
    port: int

    @property
    def authority(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"

    @property
    def origin(self) -> str:
        return f"https://{self.authority}"


_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")
_LABEL = re.compile(r"[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?")


def _bad_endpoint(reason: str) -> ValidationError:
    return ValidationError(f"endpoint {reason}", path="endpoint")


def parse_endpoint(value: object) -> Endpoint:
    """Normalizes ``https://host``, ``https://host:port``, ``host:port`` or ``host`` (admin API v3).

    A bare host means port 7400, an ``https://`` URL without a port means 443. Refuses other
    schemes, userinfo, query, fragment, a non-root path, whitespace, a missing host and a port
    outside 1-65535 with ``ValidationError``. Messages never echo the value.
    """
    if not isinstance(value, str):
        raise _bad_endpoint("must be a string")
    if not value:
        raise _bad_endpoint("must not be empty")
    if not value.isascii() or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        raise _bad_endpoint("must be ASCII without whitespace or control characters")
    scheme_match = _SCHEME.match(value)
    if scheme_match is not None:
        scheme = scheme_match.group(1).lower()
        if scheme == "http":
            raise _bad_endpoint("must use https://; plain HTTP is never allowed")
        if scheme != "https":
            raise _bad_endpoint("must use the https:// scheme")
        rest = value[scheme_match.end():]
        default_port = 443
    else:
        if "://" in value:
            raise _bad_endpoint("must use the https:// scheme")
        rest = value
        default_port = DEFAULT_PORT
    if "#" in rest:
        raise _bad_endpoint("must not have a fragment")
    if "?" in rest:
        raise _bad_endpoint("must not have a query string")
    slash = rest.find("/")
    authority, path = (rest, "") if slash < 0 else (rest[:slash], rest[slash:])
    if path not in ("", "/"):
        raise _bad_endpoint("must not have a path other than /")
    if "@" in authority:
        raise _bad_endpoint("must not contain user information")
    if not authority:
        raise _bad_endpoint("has no host")

    port_text: str | None
    if authority.startswith("["):
        end = authority.find("]")
        if end < 0:
            raise _bad_endpoint("has an unterminated IPv6 literal")
        literal, after = authority[1:end], authority[end + 1:]
        if "%" in literal:
            raise _bad_endpoint("must not use an IPv6 zone")
        try:
            host = ipaddress.IPv6Address(literal).compressed
        except ValueError:
            raise _bad_endpoint("has a bracketed host that is not an IPv6 address") from None
        if after == "":
            port_text = None
        elif after.startswith(":"):
            port_text = after[1:]
        else:
            raise _bad_endpoint("has text after the IPv6 literal")
    else:
        if authority.count(":") > 1:
            raise _bad_endpoint("must put IPv6 addresses in brackets")
        host_part, colon, port_part = authority.partition(":")
        port_text = port_part if colon else None
        host = host_part.lower()
        if not host:
            raise _bad_endpoint("has no host")
        labels = host.split(".")
        if len(host) > 253 or not all(_LABEL.fullmatch(label) for label in labels):
            raise _bad_endpoint("has an invalid host name")
        if all(label.isdigit() for label in labels):
            try:
                host = str(ipaddress.IPv4Address(host))
            except ValueError:
                raise _bad_endpoint("has an invalid IPv4 address") from None
    if port_text is None:
        port = default_port
    else:
        if not port_text.isdigit() or len(port_text) > 5 or not 1 <= int(port_text) <= 65535:
            raise _bad_endpoint("port must be an integer from 1 to 65535")
        port = int(port_text)
    return Endpoint(host, port)


def seg(value: str) -> str:
    """One path segment, percent-encoded per RFC 3986 (only unreserved characters stay literal)."""
    return quote(str(value), safe="")


# The errors ``Transport._call`` raised because its retry budget ran out on transient failures.
_EXHAUSTED: weakref.WeakSet[ContainerAppsError] = weakref.WeakSet()
_EXHAUSTED_LOCK = threading.Lock()


def _exhausted(error: ContainerAppsError) -> ContainerAppsError:
    with _EXHAUSTED_LOCK:
        _EXHAUSTED.add(error)
    return error


def retries_exhausted(error: BaseException) -> bool:
    """True when ``error`` ended a call only because every attempt of its retry budget failed in a
    way that permits retrying (no complete answer, ``503``, ``504``), so the same call may succeed later.
    False for every answer (any other status, a malformed answer), a redirect, a failed
    certificate verification, a closed or unusable client."""
    if not isinstance(error, ContainerAppsError):
        return False
    with _EXHAUSTED_LOCK:
        return error in _EXHAUSTED


def _query_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    raise TypeError("query values must be strings, numbers or booleans")


def _encode_query(query: Query | None) -> str:
    """``?k=v&...``. ``None`` values are left out; a list or tuple value repeats the key (join
    comma lists yourself). Booleans become ``true``/``false``."""
    if not query:
        return ""
    pairs = query.items() if isinstance(query, Mapping) else query
    items: list[str] = []
    for name, value in pairs:
        if value is None:
            continue
        values = value if isinstance(value, (list, tuple)) else (value,)
        for one in values:
            items.append(f"{quote(name, safe='')}={quote(_query_value(one), safe='')}")
    return "?" + "&".join(items) if items else ""


# ── low-level I/O ───────────────────────────────────────────────────────────────────────────


class _Cancelled(Exception):
    """The client or the stream was closed while waiting."""


class _Deadline(Exception):
    """The attempt deadline or the stream idle timeout passed."""


class _Protocol(Exception):
    """The peer sent something that is not a valid HTTP/1.1 answer, or closed it early."""


Cancelled = Callable[[], bool]


def _ready(sock: socket.socket, write: bool, timeout: float) -> bool:
    if hasattr(select, "poll"):
        poller = select.poll()
        poller.register(sock, select.POLLOUT if write else select.POLLIN)
        return bool(poller.poll(max(0, int(timeout * 1000))))
    if write:
        _, writable, failed = select.select([], [sock], [sock], timeout)
        return bool(writable or failed)
    readable, _, failed = select.select([sock], [], [sock], timeout)
    return bool(readable or failed)


def _wait_io(sock: socket.socket, *, write: bool, deadline: float | None, cancelled: Cancelled) -> None:
    """Waits until ``sock`` is ready, in short slices so a close from another thread is seen
    within ``_POLL`` seconds."""
    while True:
        if cancelled():
            raise _Cancelled()
        if deadline is None:
            slice_ = _POLL
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise _Deadline()
            slice_ = min(_POLL, remaining)
        if _ready(sock, write, slice_):
            return


_RESOLVE_SLOTS = threading.BoundedSemaphore(8)


def _resolve(endpoint: Endpoint, deadline: float, cancelled: Cancelled) -> list[Any]:
    try:
        return socket.getaddrinfo(endpoint.host, endpoint.port, type=socket.SOCK_STREAM, flags=socket.AI_NUMERICHOST)
    except socket.gaierror:
        pass
    while not _RESOLVE_SLOTS.acquire(timeout=_POLL):
        if cancelled():
            raise _Cancelled()
        if time.monotonic() >= deadline:
            raise _Deadline()
    box: queue.Queue[Any] = queue.Queue(1)

    def run() -> None:
        try:
            box.put(socket.getaddrinfo(endpoint.host, endpoint.port, type=socket.SOCK_STREAM))
        except OSError as error:
            box.put(OSError(error.errno, error.strerror))
        except UnicodeError:  # the IDNA codec refused the host name
            box.put(OSError(None, "the host name cannot be resolved"))
        finally:
            _RESOLVE_SLOTS.release()

    try:
        threading.Thread(target=run, name="nca-resolve", daemon=True).start()
    except RuntimeError:
        _RESOLVE_SLOTS.release()
        raise OSError("cannot start the name resolver") from None
    while True:
        if cancelled():
            raise _Cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Deadline()
        try:
            result = box.get(timeout=min(_POLL, remaining))
        except queue.Empty:
            continue
        if isinstance(result, OSError):
            raise result
        return list(result)


class _VerifyFailed(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _connect(endpoint: Endpoint, ctx: ssl.SSLContext, deadline: float, cancelled: Cancelled) -> ssl.SSLSocket:
    last: OSError | None = None
    sock: socket.socket | None = None
    for family, kind, proto, _, address in _resolve(endpoint, deadline, cancelled):
        candidate = socket.socket(family, kind, proto)
        try:
            candidate.setblocking(False)
            code = candidate.connect_ex(address)
            if code != 0:
                if code not in _IN_PROGRESS:
                    raise OSError(code, _strerror(code))
                _wait_io(candidate, write=True, deadline=deadline, cancelled=cancelled)
                code = candidate.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if code != 0:
                    raise OSError(code, _strerror(code))
            candidate.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError as error:
            candidate.close()
            last = error
            continue
        except BaseException:
            candidate.close()
            raise
        sock = candidate
        break
    if sock is None:
        raise last if last is not None else OSError("the host name resolved to no address")
    try:
        tls = ctx.wrap_socket(sock, server_hostname=endpoint.host, do_handshake_on_connect=False)
    except BaseException:
        sock.close()
        raise
    verify_failure: str | None = None
    try:
        while True:
            try:
                tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                _wait_io(tls, write=False, deadline=deadline, cancelled=cancelled)
            except ssl.SSLWantWriteError:
                _wait_io(tls, write=True, deadline=deadline, cancelled=cancelled)
    except ssl.SSLCertVerificationError as error:
        tls.close()
        verify_failure = str(error.verify_message or error.reason or "certificate verification failed")
    except BaseException:
        tls.close()
        raise
    if verify_failure is not None:
        raise _VerifyFailed(verify_failure)
    return tls


def _strerror(code: int) -> str:
    try:
        return os.strerror(code)
    except ValueError:
        return f"error {code}"


class _Conn:
    """One TLS connection with a read buffer. Every wait honours a deadline and ``cancelled``."""

    def __init__(self, sock: ssl.SSLSocket, cancelled: Cancelled) -> None:
        self.sock = sock
        self.cancelled = cancelled
        self.buf = bytearray()
        self.checked = False
        self.received = 0  # bytes of the answer to the current request
        # The end, or the error, that a read met after others in the same ``_fill``: the next
        # ``_fill`` returns or raises it, once the bytes read before it have been used.
        self.eof = False
        self.failed: OSError | ValueError | None = None

    def send_all(self, head: bytes, body: bytes | None, deadline: float | None) -> None:
        for data in (head, body):
            if not data:
                continue
            view = memoryview(data)
            offset = 0
            while offset < len(view):
                if self.cancelled():
                    raise _Cancelled()
                try:
                    offset += self.sock.send(view[offset:offset + _READ])
                except ssl.SSLWantReadError:
                    _wait_io(self.sock, write=False, deadline=deadline, cancelled=self.cancelled)
                except (ssl.SSLWantWriteError, BlockingIOError):
                    _wait_io(self.sock, write=True, deadline=deadline, cancelled=self.cancelled)

    def _fill(self, deadline: float | None) -> bool:
        """Reads more bytes into the buffer: waits for the first, then takes without waiting
        what else has arrived, up to ``_READ`` bytes in all (one TLS read returns one record, and
        a stream may come as a record per line). ``False`` on EOF."""
        if self.failed is not None:
            raise self.failed
        if self.eof:
            return False
        while True:
            if self.cancelled():
                raise _Cancelled()
            try:
                data = self.sock.recv(_READ)
            except (ssl.SSLWantReadError, BlockingIOError):
                _wait_io(self.sock, write=False, deadline=deadline, cancelled=self.cancelled)
                continue
            except ssl.SSLWantWriteError:
                _wait_io(self.sock, write=True, deadline=deadline, cancelled=self.cancelled)
                continue
            except ssl.SSLZeroReturnError:
                return False
            if not data:
                return False
            size = len(data)
            self.buf += data
            try:
                while size < _READ:
                    data = self.sock.recv(_READ - size)
                    if not data:
                        self.eof = True
                        break
                    size += len(data)
                    self.buf += data
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                pass  # nothing more has arrived yet
            except ssl.SSLZeroReturnError:
                self.eof = True
            except (OSError, ValueError) as error:
                self.failed = error
            self.received += size
            return True

    def readline(self, limit: int, deadline: float | None) -> bytes:
        """One line including ``\\n``; the partial rest at EOF (empty if nothing)."""
        start = 0
        while True:
            index = self.buf.find(b"\n", start)
            if index >= 0:
                line = bytes(self.buf[: index + 1])
                del self.buf[: index + 1]
                return line
            if len(self.buf) > limit:
                raise _Protocol("a line of the answer is too long")
            start = len(self.buf)
            if not self._fill(deadline):
                line = bytes(self.buf)
                self.buf.clear()
                return line

    def stale(self) -> bool:
        """An idle kept-alive connection the peer closed or wrote to."""
        if self.buf or self.eof or self.failed is not None:
            return True
        try:
            if self.sock.pending():
                return True
            return _ready(self.sock, False, 0)
        except (OSError, ValueError):
            return True

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


_STATUS_LINE = re.compile(rb"HTTP/1\.([01]) ([0-9]{3})(?: [^\r\n]*)?\r?\n")
_HEADER_NAME = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")


def _read_head(conn: _Conn, deadline: float) -> tuple[int, dict[str, str], bool]:
    """Status, lowercase headers and whether the peer speaks HTTP/1.1. Skips 1xx answers."""
    while True:
        line = conn.readline(MAX_HEAD, deadline)
        if not line:
            raise _Protocol("the connection closed before an answer arrived")
        match = _STATUS_LINE.fullmatch(line)
        if match is None:
            raise _Protocol("the answer is not HTTP/1.1")
        http11 = match.group(1) == b"1"
        status = int(match.group(2))
        headers: dict[str, str] = {}
        size = 0
        while True:
            raw = conn.readline(MAX_HEAD, deadline)
            size += len(raw)
            if not raw.endswith(b"\n") or size > MAX_HEAD:
                raise _Protocol("the answer's headers are cut or too large")
            raw = raw.rstrip(b"\r\n")
            if not raw:
                break
            name, colon, value = raw.partition(b":")
            if not colon or not _HEADER_NAME.fullmatch(name):
                raise _Protocol("the answer has a malformed header")
            key = name.decode("ascii").lower()
            text = value.strip().decode("latin-1")
            headers[key] = f"{headers[key]}, {text}" if key in headers else text
        if 100 <= status < 200 and status != 101:
            continue
        return status, headers, http11


class _Body:
    """The body framing of one answer: none, Content-Length, chunked or until EOF."""

    def __init__(self, conn: _Conn, method: str, status: int, headers: Mapping[str, str], http11: bool) -> None:
        self.conn = conn
        self.done = False
        self.remaining = 0
        self.chunk_left = 0
        self.after_chunk = False
        self.trailers = False
        encoding = headers.get("transfer-encoding", "").strip().lower()
        if method == "HEAD" or status in (204, 304) or 100 <= status < 200:
            self.mode = "none"
            self.done = True
        elif encoding:
            if encoding.split(",")[-1].strip() != "chunked":
                raise _Protocol("the answer uses an unsupported transfer encoding")
            self.mode = "chunked"
        elif "content-length" in headers:
            values = {v.strip() for v in headers["content-length"].split(",")}
            if len(values) != 1 or not next(iter(values)).isdigit():
                raise _Protocol("the answer has an invalid Content-Length")
            self.mode = "length"
            self.remaining = int(next(iter(values)))
            self.done = self.remaining == 0
        else:
            self.mode = "eof"
        connection = headers.get("connection", "").lower()
        self.reusable = self.mode != "eof" and http11 and "close" not in connection

    def read_into(self, out: bytearray, deadline: float | None) -> bool:
        """Appends to ``out`` every byte of the body the connection has received, waiting only
        while that is none; ``False`` at the clean end. Raises ``_Protocol`` when the connection
        ends before the framing says the body is complete."""
        if self.done:
            return False
        conn = self.conn
        buf = conn.buf
        if self.mode == "chunked":
            size = len(out)
            while True:
                self._unchunk(out)
                if len(out) > size or self.done:
                    return len(out) > size
                if not conn._fill(deadline):
                    if self.chunk_left:
                        raise _Protocol("the answer ended inside a chunk")
                    if self.trailers:
                        raise _Protocol("the answer ended inside its trailers")
                    raise _Protocol("the answer ended inside its chunked body")
        if not buf and not conn._fill(deadline):
            if self.mode == "length":
                raise _Protocol("the answer ended before its declared length")
            self.done = True
            return False
        take = len(buf) if self.mode == "eof" else min(self.remaining, len(buf))
        out += buf[:take]
        del buf[:take]
        if self.mode == "length":
            self.remaining -= take
            self.done = self.remaining == 0
        return True

    def _unchunk(self, out: bytearray) -> None:
        """Moves the chunk data in the connection's buffer to ``out``, reading the chunk framing
        in place (a log stream may send a chunk per line). A fault in the framing after some
        data raises at the next call, so the data before it is used first."""
        buf = self.conn.buf
        pos, size, start = 0, len(buf), len(out)
        try:
            while pos < size and not self.done:
                if self.chunk_left:
                    take = min(self.chunk_left, size - pos)
                    out += buf[pos:pos + take]
                    pos += take
                    self.chunk_left -= take
                    self.after_chunk = self.chunk_left == 0
                    continue
                end = buf.find(b"\n", pos)
                if end < 0:
                    if size - pos > (16 if self.after_chunk else MAX_HEAD if self.trailers else 4096):
                        raise _Protocol("a line of the answer is too long")
                    break
                blank = buf.count(b"\r", pos, end) == end - pos  # nothing but "\r" before the "\n"
                if self.after_chunk:
                    if not blank:
                        raise _Protocol("the answer has a malformed chunk")
                    self.after_chunk = False
                elif self.trailers:
                    self.done = blank
                else:
                    semi = buf.find(b";", pos, end)
                    try:
                        chunk = int(buf[pos:end if semi < 0 else semi], 16)
                    except ValueError:
                        raise _Protocol("the answer has a malformed chunk size") from None
                    if chunk < 0:
                        raise _Protocol("the answer has a malformed chunk size")
                    self.chunk_left = chunk
                    self.trailers = chunk == 0
                pos = end + 1
        except _Protocol:
            if len(out) == start:
                raise
            # ``pos`` is still at the faulty line, which the next call reads again.
        del buf[:pos]


# ── answers ─────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Response:
    """A complete 2xx answer: status, lowercase headers, ``X-Request-Id`` and decoded JSON."""

    status: int
    headers: Mapping[str, str]
    request_id: str | None
    data: Any


@dataclass
class _Answer:
    status: int
    headers: dict[str, str]
    body: bytes = b""
    conn: _Conn | None = None
    reader: _Body | None = None

    def chunks(self, timeout: float) -> Iterator[bytes]:
        """Read a file response with an idle deadline and bounded buffering."""
        assert self.reader is not None
        data = bytearray()
        try:
            while self.reader.read_into(data, time.monotonic() + timeout):
                yield bytes(data)
                data.clear()
        except _Cancelled:
            raise TransportError("the client is closed") from None
        except (OSError, ValueError, _Deadline, _Protocol) as error:
            raise TransportError(f"file transfer interrupted: {_describe(error)}") from None


class _AttemptFailed(Exception):
    """One attempt got no complete answer. ``sent``: every request byte was written, so the
    daemon may have received it. ``fresh``: a reused kept-alive connection failed before any
    answer byte; one immediate retry on a new connection is not counted as an attempt."""

    def __init__(self, detail: str, *, sent: bool, fresh: bool = False) -> None:
        super().__init__(detail)
        self.detail = detail
        self.sent = sent
        self.fresh = fresh


def _describe(error: BaseException) -> str:
    if isinstance(error, _Deadline):
        return "timed out"
    if isinstance(error, _Protocol):
        return str(error)
    if isinstance(error, ssl.SSLError):
        return f"TLS error: {error.reason or error.__class__.__name__}"
    if isinstance(error, OSError):
        return error.strerror or error.__class__.__name__
    return error.__class__.__name__


def _decode_json(data: bytes) -> Any:
    """Decoded JSON, ``None`` for an empty body; raises ``NotJSON`` when it is not JSON."""
    if not data:
        return None
    return decode(data)


# ── streams ─────────────────────────────────────────────────────────────────────────────────


class Stream:
    """An NDJSON stream on its own connection.

    Iterating yields one decoded JSON value per non-empty line (ended by ``\\n`` or ``\\r\\n``);
    empty keepalive lines are skipped. A line is decoded only once it is whole, so a line (or a
    multi-byte character) split across reads comes out whole. With ``replace_invalid`` (the log
    streams, PYCOR-019) bytes of a line that are not UTF-8 are replaced by U+FFFD before the line
    is read as JSON; without it such a line is a line that is not JSON. A line that is not JSON
    raises ``TransportError`` (``invalid_response``) and ends the stream. A line
    ``{"error": {...}}`` raises the mapped error and ends the stream. The clean end of the body
    ends the iteration; a last line the body ends without a terminator is read like any other
    line when it is whole JSON, so its record is not lost, and is a break when it is cut short
    (not JSON). A connection that breaks, or ``idle_timeout`` seconds
    without any line, raises ``TransportError`` and sets ``broken`` (a resumable break). After
    :meth:`close` (from any thread) the iteration ends with ``StopIteration`` within 0.1 s; after
    the client closes it raises ``TransportError``. ``headers`` are the answer's lowercase
    headers. Use it as a context manager or call :meth:`close`.
    """

    def __init__(
        self,
        transport: Transport,
        conn: _Conn,
        reader: _Body,
        headers: Mapping[str, str],
        idle: float | None,
        *,
        replace_invalid: bool = False,
    ) -> None:
        self._transport = transport
        self._conn: _Conn | None = conn
        self._reader = reader
        self._idle = idle
        self._replace_invalid = replace_invalid
        # Body bytes after the lines of ``_text``; at most one line and one read.
        self._pending = bytearray()
        # The whole lines the last read completed, decoded at once, and where the next begins:
        # a line is read from it in place, which costs much less per line than a copy each.
        self._text = ""
        self._start = 0
        # The body ended cleanly; what is left in ``_pending`` is its last, unterminated line.
        self._eof = False
        self._lock = threading.Lock()
        self._closed = False
        self._done = False
        self.broken = False
        self.headers: Mapping[str, str] = dict(headers)
        request_id = headers.get("x-request-id")
        # Carried by the errors the stream raises: masked like every wire value of an error.
        self.request_id: str | None = None if request_id is None else transport.mask(request_id)
        conn.cancelled = self._cancelled

    def _cancelled(self) -> bool:
        return self._closed or self._transport.closed

    def _release(self) -> None:
        conn, self._conn = self._conn, None
        self._done = True
        if conn is not None:
            conn.close()

    def __iter__(self) -> Stream:
        return self

    def __next__(self) -> Any:
        with self._lock:
            failure: ContainerAppsError | None = None
            while failure is None:
                if self._closed or self._done:
                    self._release()
                    raise StopIteration
                text, start = self._text, self._start
                if start < len(text):
                    end = text.find("\n", start)
                    self._start = end + 1
                    if text[start] in _BLANK and not text[start:end].strip(_BLANK):
                        continue
                    try:
                        value = decode_at(text, start, end)
                    except NotJSON as error:
                        failure = self._not_json(error)
                        break
                    if isinstance(value, dict) and len(value) == 1 and isinstance(value.get("error"), dict):
                        failure = self._transport._wire_error(None, value, self.request_id, ())
                        break
                    return value
                pending = self._pending
                self._text = ""
                index = -1
                cut = pending.rfind(b"\n") + 1
                if cut:
                    # Every whole line that has arrived, decoded at once.
                    try:
                        self._text = pending[:cut].decode("utf-8", "replace" if self._replace_invalid else "strict")
                    except UnicodeDecodeError as error:
                        # Without ``replace_invalid``: only the lines before the first one that
                        # is not UTF-8. That one, once it comes first, is read alone below.
                        cut = pending.rfind(b"\n", 0, error.start) + 1
                        self._text = pending[:cut].decode("utf-8")
                        if not cut:
                            index = pending.find(b"\n")
                    self._start = 0
                    del pending[:cut]
                    if cut:
                        continue
                if index >= 0 or (self._eof and pending):
                    # A line read alone: one that is not UTF-8, or the last, unterminated one.
                    last = index < 0
                    if last:
                        raw = bytes(pending)
                        pending.clear()
                    else:
                        raw = bytes(pending[:index])
                        del pending[: index + 1]
                    raw = raw.rstrip(b"\r")
                    if not raw.strip():
                        continue
                    try:
                        value = decode(raw.decode("utf-8", "replace") if self._replace_invalid else raw)
                    except NotJSON as error:
                        if last:
                            # Cut short: the rest of the line never came (a resumable break).
                            self.broken = True
                            failure = TransportError(f"the stream from {self._transport.endpoint} ended inside a line")
                            break
                        failure = self._not_json(error)
                        break
                    if isinstance(value, dict) and len(value) == 1 and isinstance(value.get("error"), dict):
                        failure = self._transport._wire_error(None, value, self.request_id, ())
                        break
                    return value
                if self._eof:
                    self._release()
                    raise StopIteration
                if len(pending) > MAX_LINE:
                    failure = TransportError(f"the stream from {self._transport.endpoint} sent a line that is too long")
                    break
                problem: str | None = None
                cancelled = False
                try:
                    deadline = None if self._idle is None else time.monotonic() + self._idle
                    more = self._reader.read_into(pending, deadline)
                except _Cancelled:
                    cancelled = True
                except _Deadline:
                    problem = f"no data for {self._idle:g} s"
                except (_Protocol, OSError, ValueError) as error:
                    # ValueError: the ssl module's answer to I/O on a socket that went away,
                    # the same set ``Transport._attempt`` treats as a failed attempt.
                    problem = _describe(error)
                if cancelled:
                    self._release()
                    if self._closed:
                        raise StopIteration
                    failure = TransportError("the client is closed")
                    break
                if problem is not None:
                    self.broken = True
                    failure = TransportError(f"the stream from {self._transport.endpoint} broke: {problem}")
                    break
                if not more:
                    # The body is complete: release the connection now, then read what is left.
                    self._eof = True
                    conn, self._conn = self._conn, None
                    if conn is not None:
                        conn.close()
            self._release()
        raise failure

    def _not_json(self, error: NotJSON) -> ContainerAppsError:
        return self._transport.mask_error(
            _malformed_answer(
                f"the stream from {self._transport.endpoint} sent a line that is not JSON: {error.reason}",
                request_id=self.request_id,
            )
        )

    def close(self) -> None:
        """Ends the stream and releases its connection; safe from any thread, idempotent."""
        self._closed = True
        if self._lock.acquire(blocking=False):
            try:
                self._release()
            finally:
                self._lock.release()

    def __enter__(self) -> Stream:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# ── transport ───────────────────────────────────────────────────────────────────────────────


@dataclass
class _Fatal:
    cls: type[ContainerAppsError]
    code: str
    message: str

    def error(self) -> ContainerAppsError:
        return self.cls(self.message, code=self.code)


class Transport:
    """HTTPS to one endpoint with the key's CA and bearer. See the module docstring."""

    def __init__(self, endpoint: str, key: ApiKey, timeout: float) -> None:
        self._endpoint = parse_endpoint(endpoint)
        self._key = key
        self.timeout = float(timeout)
        self._ctx = key.tls_context()
        self._lock = threading.Lock()
        self._handshake_lock = threading.Lock()
        self._closed_event = threading.Event()
        self._idle: list[_Conn] = []
        self._streams: weakref.WeakSet[Stream] = weakref.WeakSet()
        self._info: dict[str, Any] | None = None
        self._fatal: _Fatal | None = None

    # ── properties ──────────────────────────────────────────────────────────────────────────
    @property
    def endpoint(self) -> str:
        """The normalized origin ``https://host:port``."""
        return self._endpoint.origin

    @property
    def cluster_id(self) -> str:
        """The key's cluster ID."""
        return self._key.cluster_id

    @property
    def closed(self) -> bool:
        return self._closed_event.is_set()

    @property
    def server_info(self) -> dict[str, Any] | None:
        """The ``GET /v3/info`` answer of the handshake, once it has happened."""
        return None if self._info is None else dict(self._info)

    def __repr__(self) -> str:
        return f"Transport({self.endpoint!r})"

    # ── lifecycle ───────────────────────────────────────────────────────────────────────────
    def close(self) -> None:
        """Idempotent. Every later call raises ``TransportError``; calls and streams in flight
        end within 0.1 s."""
        with self._lock:
            if self._closed_event.is_set():
                return
            self._closed_event.set()
            idle, self._idle = self._idle, []
            streams = list(self._streams)
        for conn in idle:
            conn.close()
        for stream in streams:
            stream.close()

    def _check_usable(self) -> None:
        if self._closed_event.is_set():
            raise TransportError("the client is closed")
        fatal = self._fatal
        if fatal is not None:
            raise fatal.error()

    def _poison(self, cls: type[ContainerAppsError], code: str, message: str) -> ContainerAppsError:
        with self._lock:
            if self._fatal is None:
                self._fatal = _Fatal(cls, code, message)
            fatal = self._fatal
            idle, self._idle = self._idle, []
        for conn in idle:
            conn.close()
        return fatal.error()

    # ── public calls ────────────────────────────────────────────────────────────────────────
    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: Query | None = None,
        write: WriteKind | None = None,
        if_match: int | None = None,
        redact: Sequence[str] = (),
        budget: float | None = None,
    ) -> Any:
        """One API call; the decoded JSON answer (``None`` when empty). See :meth:`exchange`."""
        return self.exchange(
            method, path, body, query=query, write=write, if_match=if_match, redact=redact, budget=budget
        ).data

    def exchange(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        query: Query | None = None,
        write: WriteKind | None = None,
        if_match: int | None = None,
        redact: Sequence[str] = (),
        budget: float | None = None,
    ) -> Response:
        """One API call with the retry budget.

        ``path`` starts with ``/`` and has its segments encoded with :func:`seg`. ``body`` is any
        JSON value (``None``: no body). ``query``: a mapping or a sequence of pairs (see
        ``_encode_query``). ``write``: ``"repeatable"``, ``"non_repeatable"`` or ``None`` (a read,
        also for a ``POST``: no ``Idempotency-Key``).
        ``if_match``: the expected resource version. ``redact``: secret values sent in this
        call (a secret value, a password) that must never appear in an error message.
        ``budget``: when set, the call's time budget is at most that many seconds (a poll of a
        wait never runs far past the wait's deadline).
        """
        method = self._check_request(method, path, write)
        self._check_usable()
        payload = self._encode_body(body)
        if if_match is not None and (not isinstance(if_match, int) or isinstance(if_match, bool) or if_match < 0):
            raise ValidationError("if_version must be a nonnegative integer", path="if_version")
        target = path + self._query(query)
        call_deadline = self._call_deadline(budget)
        self._ensure_handshake(call_deadline)
        answer = self._call(method, path, target, payload, write, if_match, tuple(redact), call_deadline, stream=False)
        return self._success(answer, write, tuple(redact))

    def paginate(
        self,
        path: str,
        *,
        query: Query | None = None,
        limit: int | None = None,
        extra: Mapping[str, list[Any]] | None = None,
    ) -> list[Any]:
        """Every item of a paginated list, following ``next_page_token``.
        ``limit`` stops after that many items and is sent as the page size (at most 1000).
        ``extra`` collects the pages' other lists, by name."""
        return list(self.iter_pages(path, query=query, limit=limit, extra=extra))

    def iter_pages(
        self,
        path: str,
        *,
        query: Query | None = None,
        limit: int | None = None,
        extra: Mapping[str, list[Any]] | None = None,
    ) -> Iterator[Any]:
        """The items of a paginated list, fetched page by page as the iterator advances."""
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 1):
            raise ValidationError("limit must be a positive integer", path="limit")
        base: list[tuple[str, QueryValue]] = []
        if query:
            base.extend(query.items() if isinstance(query, Mapping) else query)
        if limit is not None:
            base.append(("limit", min(limit, PAGE_MAX)))
        seen: set[str] = set()
        token: str | None = None
        count = 0
        while True:
            params = list(base)
            if token is not None:
                params.append(("page_token", token))
            page = self.request("GET", path, query=params)
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list):
                raise _malformed_answer(f"the list answer of {path} is malformed: items is missing or not a list", path="items")
            for name, into in (extra or {}).items():
                more = page.get(name)
                if isinstance(more, list):
                    into.extend(more)
            for item in items:
                yield item
                count += 1
                if limit is not None and count >= limit:
                    return
            token = page.get("next_page_token")
            if token is None:
                return
            if not isinstance(token, str) or not token or token in seen:
                raise _malformed_answer(
                    f"the list answer of {path} has an invalid or repeated page token", path="next_page_token"
                )
            seen.add(token)

    def stream(
        self,
        path: str,
        *,
        query: Query | None = None,
        idle_timeout: float | None = STREAM_IDLE_SECONDS,
        retry: bool = True,
        budget: float | None = None,
        replace_invalid: bool = False,
    ) -> Stream:
        """Opens an NDJSON ``GET`` stream. Opening follows the budget for reads
        (``retry=False``: one attempt, for callers with their own reconnect loop; ``budget``: at
        most that many seconds, as for :meth:`exchange`). Errors before the stream starts
        (``410 cursor_expired``, ``404``...) raise the mapped error. ``replace_invalid``: bytes
        of a line that are not UTF-8 are replaced by U+FFFD (the log streams, see :class:`Stream`)."""
        self._check_request("GET", path, None)
        self._check_usable()
        target = path + self._query(query)
        call_deadline = self._call_deadline(budget)
        self._ensure_handshake(call_deadline)
        answer = self._call(
            "GET", path, target, None, None, None, (), call_deadline, stream=True, attempts=MAX_ATTEMPTS if retry else 1
        )
        assert answer.conn is not None and answer.reader is not None
        stream = Stream(
            self, answer.conn, answer.reader, answer.headers, idle_timeout, replace_invalid=replace_invalid
        )
        with self._lock:
            closed = self._closed_event.is_set()
            if not closed:
                self._streams.add(stream)
        if closed:
            stream.close()
            raise TransportError("the client is closed")
        return stream

    @contextmanager
    def transfer(
        self, method: str, path: str, *, query: Query | None = None,
        data: bytes | Iterable[bytes] | None = None, content_type: str = "application/octet-stream",
        upgrade: bool = False, redact: Sequence[str] = (),
    ) -> Iterator[_Answer]:
        """One dedicated connection for a tunnel, file or command mutation.

        A guest operation has no Raft receipt. Never retry it, even on a stale
        connection or 503. Each upload chunk gets a fresh idle deadline.
        """
        self._check_request(method, path, None)
        self._check_usable()
        target = path + self._query(query)
        self._ensure_handshake(self._call_deadline())
        conn = None
        try:
            try:
                deadline = time.monotonic() + self.timeout
                conn = _Conn(_connect(self._endpoint, self._ctx, deadline, self._closed_event.is_set),
                             self._closed_event.is_set)
                payload = data if isinstance(data, bytes) else None
                chunked = data is not None and payload is None
                key = uuid.uuid4().hex if method != "GET" else None
                head = self._head(method, target, payload, key, None, True, content_type=content_type,
                                  chunked=chunked, upgrade=upgrade)
                conn.send_all(head, payload, deadline)
                if data is not None and not isinstance(data, bytes):
                    for part in data:
                        if part:
                            conn.send_all(f"{len(part):x}\r\n".encode(), part + b"\r\n", time.monotonic() + self.timeout)
                    conn.send_all(b"0\r\n\r\n", None, time.monotonic() + self.timeout)
                deadline = time.monotonic() + self._sandbox_timeout()
                status, headers, http11 = _read_head(conn, deadline)
                self._check_cluster_header(conn, headers, redact)
                reader = _Body(conn, method, status, headers, http11)
                if upgrade and status == 101:
                    if not http11 or headers.get("upgrade", "").lower() != "tcp" or "upgrade" not in {
                        token.strip().lower() for token in headers.get("connection", "").split(",")
                    }:
                        raise _Protocol("invalid TCP upgrade")
                    answer = _Answer(status, headers, conn=conn)
                elif not upgrade and method == "GET" and status == 200:
                    answer = _Answer(status, headers, conn=conn, reader=reader)
                else:
                    body = bytearray()
                    while reader.read_into(body, deadline):
                        if len(body) > MAX_BODY:
                            raise _Protocol("the answer is too large")
                    if not 200 <= status < 300:
                        try:
                            error_body = _decode_json(body)
                        except NotJSON:
                            error_body = None
                        raise self._wire_error(status, error_body, headers.get("x-request-id"), redact)
                    if method == "GET":
                        raise _Protocol("unexpected transfer status")
                    answer = _Answer(status, headers, bytes(body))
            except _VerifyFailed as error:
                raise TransportError(f"TLS verification of {self.endpoint} failed: {error.reason}") from None
            except _Cancelled:
                raise TransportError("the client is closed") from None
            except (OSError, ValueError, _Deadline, _Protocol) as error:
                reason = self.mask(_describe(error), redact)
                if method != "GET" and conn is not None:
                    raise UnknownOutcomeError(f"{method} {path}: {reason}. Check before repeating the write") from None
                raise TransportError(f"{method} {path}: {reason}") from None
            yield answer
        finally:
            if conn is not None:
                conn.close()

    def guest_write(
        self, method: str, path: str, body: Any = None, *, query: Query | None = None,
        redact: Sequence[str] = (),
    ) -> Any:
        with self.transfer(method, path, query=query, data=self._encode_body(body),
                           content_type="application/json", redact=redact) as answer:
            return self._success(answer, "non_repeatable", redact).data

    def _sandbox_timeout(self) -> float:
        # A wake can take 60 s. Keep explicit shorter client budgets.
        return 65.0 if self.timeout == 30.0 else self.timeout

    # ── helpers ─────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _check_request(method: str, path: str, write: WriteKind | None) -> str:
        method = method.upper()
        if method not in _METHODS:
            raise ValueError(f"unsupported method {method}")
        if not path.startswith("/") or not path.isascii() or any(c in path for c in " \r\n\t?#"):
            raise ValueError("path must start with / and be percent-encoded, without a query")
        if write not in (None, "repeatable", "non_repeatable"):
            raise ValueError("write must be 'repeatable', 'non_repeatable' or None")
        if method == "GET" and write is not None:
            raise ValueError("a GET is a read")
        return method

    @staticmethod
    def _encode_body(body: Any) -> bytes | None:
        if body is None:
            return None
        try:
            return json.dumps(body, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            raise ValidationError("the request body is not valid JSON") from None

    @staticmethod
    def _query(query: Query | None) -> str:
        try:
            return _encode_query(query)
        except TypeError as error:
            message = str(error)
        except ValueError:  # UnicodeEncodeError: a lone surrogate (the message would echo it)
            message = "query values must be text that can be encoded as UTF-8"
        raise ValidationError(message)

    def _call_deadline(self, budget: float | None = None) -> float:
        seconds = min(BUDGET_SECONDS, MAX_ATTEMPTS * self.timeout)
        if budget is not None:
            seconds = min(seconds, max(0.0, budget))
        return time.monotonic() + seconds

    def _head(
        self, method: str, target: str, payload: bytes | None, key: str | None, if_match: int | None,
        stream: bool, *, content_type: str | None = None, chunked: bool = False, upgrade: bool = False,
    ) -> bytes:
        accept = "*/*" if content_type else ("application/x-ndjson" if stream else "application/json")
        lines = [
            f"{method} {target} HTTP/1.1",
            f"Host: {self._endpoint.authority}",
            f"User-Agent: nabedra-container-apps-python/{__version__}",
            f"Accept: {accept}",
            f"X-NCA-API-Version: {API_VERSION}",
            f"X-Request-Id: req_{uuid.uuid4().hex}",
            f"Authorization: Bearer {self._key.bearer()}",
        ]
        if chunked:
            lines.extend([f"Content-Type: {content_type}", "Transfer-Encoding: chunked"])
        elif payload is not None:
            lines.append(f"Content-Type: {content_type or 'application/json; charset=utf-8'}")
            lines.append(f"Content-Length: {len(payload)}")
        elif method != "GET":
            lines.append("Content-Length: 0")
        if key is not None:
            lines.append(f"Idempotency-Key: {key}")
        if if_match is not None:
            lines.append(f"If-Match: {if_match}")
        if upgrade:
            lines.extend(["Connection: Upgrade", "Upgrade: tcp"])
        else:
            lines.append("Connection: close" if stream else "Connection: keep-alive")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")

    def _take_conn(self, deadline: float) -> tuple[_Conn, bool]:
        while True:
            with self._lock:
                conn = self._idle.pop() if self._idle else None
            if conn is None:
                break
            if conn.stale():
                conn.close()
                continue
            conn.cancelled = self._closed_event.is_set
            return conn, True
        sock = _connect(self._endpoint, self._ctx, deadline, self._closed_event.is_set)
        return _Conn(sock, self._closed_event.is_set), False

    def _give_back(self, conn: _Conn) -> None:
        with self._lock:
            if not self._closed_event.is_set() and self._fatal is None and len(self._idle) < MAX_IDLE_CONNECTIONS:
                self._idle.append(conn)
                return
        conn.close()

    def _check_cluster_header(self, conn: _Conn, headers: Mapping[str, str], redact: Sequence[str]) -> None:
        if conn.checked:
            return
        conn.checked = True
        reported = headers.get("x-nca-cluster-id")
        if reported is not None and reported != self._key.cluster_id:
            raise self._cluster_mismatch(reported, redact)

    def _cluster_mismatch(self, reported: str, redact: Sequence[str] = ()) -> ContainerAppsError:
        # The header is the peer's text: masked, with the values of the call it answered too,
        # before ``repr`` escapes it into a form the masking would no longer recognise.
        shown = self.mask(reported, redact)
        return self._poison(
            AuthenticationError,
            "unauthenticated",
            self.mask(
                f"the endpoint {self.endpoint} belongs to cluster {shown!r}, "
                f"but the API key is for cluster {self._key.cluster_id!r}"
            ),
        )

    def _attempt(
        self, method: str, target: str, payload: bytes | None, key: str | None, if_match: int | None,
        deadline: float, stream: bool, redact: Sequence[str],
    ) -> _Answer:
        """One attempt. Raises ``_AttemptFailed`` (no complete answer), ``_VerifyFailed`` (TLS
        verification), ``_Cancelled`` (client closed) or a ``ContainerAppsError`` (cluster ID)."""
        failure: _AttemptFailed | None = None
        conn: _Conn | None = None
        reused = False
        sent = False
        try:
            try:
                conn, reused = self._take_conn(deadline)
            except (OSError, ValueError, _Deadline, _Protocol) as error:
                failure = _AttemptFailed(f"cannot connect to {self.endpoint}: {_describe(error)}", sent=False)
            if conn is not None:
                conn.received = 0
                conn.send_all(self._head(method, target, payload, key, if_match, stream), payload, deadline)
                sent = True
                status, headers, http11 = _read_head(conn, deadline)
                self._check_cluster_header(conn, headers, redact)
                reader = _Body(conn, method, status, headers, http11)
                if stream and 200 <= status < 300:
                    answer = _Answer(status, headers, conn=conn, reader=reader)
                    conn = None
                    return answer
                body = bytearray()
                while reader.read_into(body, deadline):
                    if len(body) > MAX_BODY:
                        raise _Protocol("the answer is too large")
                if reader.reusable and not stream and not (payload is not None and status >= 300):
                    self._give_back(conn)
                    conn = None
                return _Answer(status, headers, bytes(body))
        except (OSError, ValueError, _Deadline, _Protocol) as error:
            fresh = reused and conn is not None and conn.received == 0
            failure = _AttemptFailed(f"{_describe(error)} talking to {self.endpoint}", sent=sent, fresh=fresh)
        finally:
            if conn is not None:
                conn.close()
        assert failure is not None
        raise failure

    def _call(
        self,
        method: str,
        path: str,
        target: str,
        payload: bytes | None,
        write: WriteKind | None,
        if_match: int | None,
        redact: tuple[str, ...],
        call_deadline: float,
        *,
        stream: bool,
        attempts: int = MAX_ATTEMPTS,
    ) -> _Answer:
        """The attempts of one call. Returns a 2xx answer or raises."""
        # The write class decides the key, never the method: a read POST carries none.
        key = uuid.uuid4().hex if write is not None else None
        outcomes: list[str] = []  # "unreached" | "reached" | "unavailable"
        last_detail = ""
        last_error: ContainerAppsError | None = None  # the error of the last answer (503 or 504)
        unknown_answer: ContainerAppsError | None = None  # the error of the last 504 answer
        verify_failure: str | None = None
        # One free resend per call. Its failed request is not an attempt, but whether it may
        # have reached the daemon still decides the class of the error.
        fresh_used = False
        free: list[str] = []
        while len(outcomes) < attempts:
            if outcomes:
                delay = BACKOFF_SECONDS[min(len(outcomes), len(BACKOFF_SECONDS)) - 1] * (1 + random.uniform(0, JITTER))
                if time.monotonic() + delay >= call_deadline:
                    break
                if self._closed_event.wait(delay):
                    raise TransportError("the client is closed")
            self._check_usable()
            now = time.monotonic()
            if now >= call_deadline:
                break
            timeout = self._sandbox_timeout() if path.startswith("/v3/sandboxes") else self.timeout
            deadline = min(now + timeout, call_deadline)
            answer: _Answer | None = None
            cancelled = False
            while True:
                try:
                    answer = self._attempt(method, target, payload, key, if_match, deadline, stream, redact)
                except _AttemptFailed as failure:
                    if failure.fresh and not fresh_used and time.monotonic() < deadline:
                        fresh_used = True
                        free.append("reached" if failure.sent else "unreached")
                        continue
                    outcomes.append("reached" if failure.sent else "unreached")
                    last_detail = failure.detail
                except _VerifyFailed as verify_error:
                    verify_failure = verify_error.reason
                except _Cancelled:
                    cancelled = True
                break
            if cancelled:
                raise TransportError("the client is closed")
            if verify_failure is not None:
                raise TransportError(f"TLS verification of {self.endpoint} failed: {verify_failure}")
            if answer is None:
                continue
            status = answer.status
            request_id = answer.headers.get("x-request-id")
            if 200 <= status < 300:
                return answer
            if 300 <= status < 400:
                raise self.mask_error(
                    TransportError(
                        f"{self.endpoint} answered {method} {path} with a redirect (HTTP {status}); "
                        "redirects are never followed",
                        request_id=request_id,
                        status=status,
                    ),
                    redact,
                )
            try:
                decoded = _decode_json(answer.body)
            except NotJSON:
                decoded = None
            wire_error = self._wire_error(status, decoded, request_id, redact)
            if status == 503 and isinstance(wire_error, UnavailableError):
                outcomes.append("unavailable")
                last_error = wire_error
                last_detail = wire_error.message
                continue
            if isinstance(wire_error, UnknownOutcomeError):
                outcomes.append("reached")
                last_error = unknown_answer = wire_error
                last_detail = wire_error.message
                continue
            raise wire_error

        # The budget ran out and every attempt failed in a way that permits retrying: the errors below are
        # marked as such (``retries_exhausted``), except UnknownOutcomeError (writes only).
        count = len(outcomes)
        if not count:
            raise _exhausted(
                TransportError(f"{method} {path}: the call's time budget ran out before an attempt to {self.endpoint}")
            )
        known = outcomes + free
        if all(outcome == "unavailable" for outcome in known) and last_error is not None:
            if isinstance(last_error, UnavailableError):
                raise _exhausted(last_error)
            raise _exhausted(
                UnavailableError(
                    last_error.message, code=last_error.code, request_id=last_error.request_id, status=last_error.status
                )
            )
        request_id = last_error.request_id if last_error is not None else None
        if write == "non_repeatable" and "reached" in known:
            if unknown_answer is not None:
                # The daemon itself said the outcome is unknown (504): its answer is the error,
                # with its code, message, request ID and status.
                raise UnknownOutcomeError(
                    unknown_answer.message,
                    code=unknown_answer.code,
                    request_id=unknown_answer.request_id,
                    status=unknown_answer.status,
                    path=unknown_answer.path,
                )
            what = (
                "no answer arrived"
                if last_error is None
                else "the daemon answered only 'unavailable' and the other attempts got no answer"
            )
            raise UnknownOutcomeError(
                f"{method} {path} to {self.endpoint}: {what} in {count} attempt(s) (last: {last_detail}); "
                "the write may or may not have happened; check before repeating it",
                request_id=request_id,
            )
        raise _exhausted(
            TransportError(
                f"{method} {path}: no answer from {self.endpoint} after {count} attempt(s): {last_detail}",
                request_id=request_id,
            )
        )

    def mask(self, text: str, redact: Sequence[str] = ()) -> str:
        """``text`` with the API key, every non-empty string of ``redact`` and the components of
        each (an issued key's or join token's parts, ``_key.components``) replaced by ``***``, raw,
        JSON-escaped up to three times, in base64 (standard or URL-safe, from 6 bytes of UTF-8 on),
        in hex (lower or upper case, from 4 bytes on) or percent-encoded (``_key.mask``)."""
        return self._key.redact(text, redact)

    def mask_error(self, error: ContainerAppsError, redact: Sequence[str] = ()) -> ContainerAppsError:
        """The one place an error is masked: every field of ``error`` that can carry text from the
        wire (``message``, ``code``, ``path``, ``request_id`` and ``args``) passes through
        :meth:`mask`. A careless daemon or a proxy may quote a secret value, a password, a token
        or the key in any of them (an envelope field, an ``X-Request-Id`` header, a status
        message), and each one reaches ``str()``, ``repr()`` or an attribute of the exception.
        A ``code`` the contract defines (``errors._WIRE_CODES``) is kept as received.
        Masks ``error`` in place and returns it; masking twice changes nothing."""
        message = self.mask(error.message, redact)
        error.message = message
        if error.code and error.code not in _WIRE_CODES:
            error.code = self.mask(error.code, redact)
        error.path = None if error.path is None else self.mask(error.path, redact)
        error.request_id = None if error.request_id is None else self.mask(error.request_id, redact)
        error.args = (message,)
        return error

    def _wire_error(
        self, status: int | None, decoded: Any, request_id: str | None, redact: Sequence[str]
    ) -> ContainerAppsError:
        error = error_from_wire(status, decoded, request_id=request_id)
        incompatible = error.code == "incompatible_api"  # decided on the code as received
        self.mask_error(error, redact)
        if incompatible:
            info = self._info or {}
            return self._incompatible(error.message, info.get("daemon_version"))
        return error

    def _incompatible(self, cause: str, daemon_version: object) -> ContainerAppsError:
        """Makes the client unusable with the ``incompatible_api`` error: ``cause`` (masked
        already), the daemon's version when it reported one, the SDK's, and the releases to use.
        An SDK and a daemon of one release line share the major and the admin API version; the
        SDK knows its own line and the daemon's, never which releases exist."""
        shown = daemon_version if isinstance(daemon_version, str) and daemon_version else None
        text = cause.rstrip(" .") + "."
        if shown is not None:
            text += f" The daemon reported nca {shown}."
        text += f" This SDK is nabedra-container-apps {__version__} with admin API version {API_VERSION}."
        text += f" Run an nca {_SDK_LINE} release on the daemon"
        match = None if shown is None else re.match(r"v?([0-9]+\.[0-9]+)", shown)
        if match is None:
            text += ", or use the nabedra-container-apps release line of the daemon's version (nca version)."
        elif match.group(1) != _SDK_LINE:
            text += f", or use a nabedra-container-apps {match.group(1)} release with this daemon."
        else:
            text += "."
        return self._poison(UnavailableError, "incompatible_api", self.mask(text))

    def _success(self, answer: _Answer, write: WriteKind | None, redact: Sequence[str] = ()) -> Response:
        request_id = answer.headers.get("x-request-id")
        reason: str | None = None
        try:
            data = _decode_json(answer.body)
        except NotJSON as error:
            reason = error.reason
        if reason is not None:
            malformed: ContainerAppsError = _malformed_answer(
                f"the answer from {self.endpoint} is not valid JSON (HTTP {answer.status}): {reason}",
                request_id=request_id,
                status=answer.status,
            )
            if write == "non_repeatable":
                # Calling again is not safe for a non-repeatable write (``_common.written_result``).
                malformed = UnknownOutcomeError(
                    malformed.message + "; the write may or may not have happened",
                    code=malformed.code,
                    request_id=request_id,
                    status=answer.status,
                )
            raise self.mask_error(malformed, redact)
        return Response(answer.status, answer.headers, request_id, data)

    # ── handshake ──────────────────────────────────────────────────────────────────────
    def _ensure_handshake(self, call_deadline: float) -> None:
        if self._info is not None:
            return
        with self._handshake_lock:
            self._check_usable()
            if self._info is not None:
                return
            missing = False
            try:
                answer = self._call("GET", "/v3/info", "/v3/info", None, None, None, (), call_deadline, stream=False)
            except ContainerAppsError as error:
                if not isinstance(error, NotFoundError) and error.status != 404:
                    raise
                missing = True
            if missing:
                raise self._incompatible(f"the daemon at {self.endpoint} does not serve admin API v{API_VERSION}", None)
            info = self._success(answer, None).data
            if not isinstance(info, dict):
                raise _malformed_answer(f"the /v3/info answer of {self.endpoint} is malformed: expected a JSON object")
            api_version = info.get("api_version")
            daemon_version = info.get("daemon_version")
            daemon_major = _major(daemon_version)
            if (
                not isinstance(api_version, int)
                or isinstance(api_version, bool)
                or api_version != API_VERSION
                or (daemon_major is not None and daemon_major != _SDK_MAJOR)
            ):
                raise self._incompatible(
                    f"the daemon at {self.endpoint} serves admin API version {api_version!r}", daemon_version
                )
            cluster_id = info.get("cluster_id")
            if not isinstance(cluster_id, str) or not cluster_id:
                raise _malformed_answer(f"the /v3/info answer of {self.endpoint} has no cluster_id", path="cluster_id")
            if cluster_id != self._key.cluster_id:
                raise self._cluster_mismatch(cluster_id)
            self._info = dict(info)


def _major(version: object) -> int | None:
    if not isinstance(version, str):
        return None
    match = re.match(r"v?([0-9]+)\.", version)
    return int(match.group(1)) if match else None
