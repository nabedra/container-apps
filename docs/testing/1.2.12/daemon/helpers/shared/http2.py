"""As much of an HTTP/2 client as load.py needs: many small requests over one connection. It sends every header as
plain text and reads what the peer compresses (RFC 7541), so nothing has to be installed.
"""
import asyncio
import collections
import functools
import struct

DATA, HEADERS, RST_STREAM, SETTINGS, PING, GOAWAY, WINDOW_UPDATE, CONTINUATION = 0, 1, 3, 4, 6, 7, 8, 9
END_STREAM, ACK, END_HEADERS, PADDED, PRIORITY = 1, 1, 4, 8, 32
MOST = 100  # streams at once on one connection

STATIC = [("", "")] + [tuple((line + "=").split("=")[:2]) for line in """:authority
:method=GET
:method=POST
:path=/
:path=/index.html
:scheme=http
:scheme=https
:status=200
:status=204
:status=206
:status=304
:status=400
:status=404
:status=500
accept-charset
accept-encoding=gzip, deflate
accept-language
accept-ranges
accept
access-control-allow-origin
age
allow
authorization
cache-control
content-disposition
content-encoding
content-language
content-length
content-location
content-range
content-type
cookie
date
etag
expect
expires
from
host
if-match
if-modified-since
if-none-match
if-range
if-unmodified-since
last-modified
link
location
max-forwards
proxy-authenticate
proxy-authorization
range
referer
refresh
retry-after
server
set-cookie
strict-transport-security
transfer-encoding
user-agent
vary
via
www-authenticate""".split("\n")]

# How many bits the code of each byte has, 5 as A to 30 as Z. The codes follow from that: they are canonical.
BITS = ("ISXXXXXXXTZXXZXXXXXXXXZXXXXXXXXXBFFHIBDGFFDGDBBBAAABBBBBBBCDKBHFIBCCCCCCCCCCCCCCCCCCCC"
        "CCDCDIOIJBKABABABBBACCBBBABCBAABCCCCCKGJIXPRPPRRRSRSSSSSTSTTRSTSSSSQRSRSSTRQPRRSSQSRRT"
        "QRSSQQRQSRSSPRRRSRRSVVPORSRUVVVWWVTUOQVWWVWTQQVVXWWWPTPQRQQSRRUUTTVSVWVVWWWWWXWWWWWV")
CODES = {}
_code = _last = 0
for _bits, _byte in sorted((ord(bits) - 60, byte) for byte, bits in enumerate(BITS)):
    _code <<= _bits - _last
    CODES[_bits, _code] = _byte
    _code, _last = _code + 1, _bits


@functools.lru_cache(4096)
def plain(data):
    """Huffman-coded bytes as text."""
    out, bits, code = bytearray(), 0, 0
    for byte in data:
        for shift in range(7, -1, -1):
            bits, code = bits + 1, code << 1 | byte >> shift & 1
            if (bits, code) in CODES:
                out.append(CODES[bits, code])
                bits = code = 0
    return out.decode("latin-1")


class Headers:
    """The peer's side of the header compression of one connection."""

    def __init__(self):
        self.table, self.size, self.limit = collections.deque(), 0, 4096

    def read(self, data):
        out, at = [], 0
        while at < len(data):
            first = data[at]
            if first & 0x80:
                index, at = self.integer(data, at, 7)
                out.append(self.entry(index))
            elif first & 0xE0 == 0x20:
                self.limit, at = self.integer(data, at, 5)
                self.trim()
            else:
                keep = first & 0x40
                index, at = self.integer(data, at, 6 if keep else 4)
                if index:
                    name = self.entry(index)[0]
                else:
                    name, at = self.text(data, at)
                value, at = self.text(data, at)
                out.append((name, value))
                if keep:
                    self.table.appendleft((name, value))
                    self.size += len(name) + len(value) + 32
                    self.trim()
        return out

    def entry(self, index):
        return STATIC[index] if index < len(STATIC) else self.table[index - len(STATIC)]

    def trim(self):
        while self.size > self.limit:
            name, value = self.table.pop()
            self.size -= len(name) + len(value) + 32

    @staticmethod
    def integer(data, at, bits):
        value, at = data[at] & (1 << bits) - 1, at + 1
        if value == (1 << bits) - 1:
            shift = 0
            while True:
                byte, at = data[at], at + 1
                value += (byte & 127) << shift
                shift += 7
                if byte < 128:
                    break
        return value, at

    def text(self, data, at):
        packed = data[at] & 0x80
        length, at = self.integer(data, at, 7)
        part = bytes(data[at:at + length])
        return plain(part) if packed else part.decode("latin-1"), at + length


def frame(kind, flags, stream, payload=b""):
    return struct.pack(">I", len(payload))[1:] + bytes((kind, flags)) + struct.pack(">I", stream) + payload


def word(text):
    data = text.encode()
    if len(data) < 127:
        return bytes((len(data),)) + data
    out, rest = bytearray((127,)), len(data) - 127
    while rest > 127:
        out.append(rest & 127 | 128)
        rest >>= 7
    out.append(rest)
    return bytes(out) + data


class Refused(ConnectionError):
    """The peer said that it did not process this request: it can be sent again."""


class Connection:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.headers, self.streams, self.next, self.open = Headers(), {}, 1, True
        writer.write(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + frame(SETTINGS, 0, 0))
        self.task = asyncio.create_task(self.run())

    @property
    def free(self):
        return self.open and len(self.streams) < MOST

    async def ask(self, method, scheme, host, path, headers, body):
        """One request: (status, headers) of its answer once the whole answer is there."""
        stream, self.next = self.next, self.next + 2
        block = b"".join(b"\0" + word(name.lower()) + word(value) for name, value in [
            (":method", method), (":scheme", scheme), (":authority", host), (":path", path), *headers])
        self.streams[stream] = [asyncio.get_running_loop().create_future(), []]
        self.writer.write(frame(HEADERS, END_HEADERS | (0 if body else END_STREAM), stream, block)
                          + (frame(DATA, END_STREAM, stream, body) if body else b""))
        try:
            return await self.streams[stream][0]
        except asyncio.CancelledError:
            if self.open and stream in self.streams:
                self.writer.write(frame(RST_STREAM, 0, stream, struct.pack(">I", 8)))
            raise
        finally:
            self.streams.pop(stream, None)

    def finish(self, stream, result):
        future = self.streams[stream][0] if stream in self.streams else None
        if future is None or future.done():
            return
        if isinstance(result, Exception):
            future.set_exception(result)
        else:
            future.set_result(result)

    async def run(self):
        why = ConnectionError("closed")
        try:
            block, ends = b"", False
            while True:
                head = await self.reader.readexactly(9)
                kind, flags, stream = head[3], head[4], int.from_bytes(head[5:]) & 0x7FFFFFFF
                data = await self.reader.readexactly(int.from_bytes(head[:3]))
                if kind in (HEADERS, DATA) and flags & PADDED:
                    data = data[1:len(data) - data[0]]
                if kind == DATA:
                    if data:  # what was read may be sent again, for the whole connection
                        self.writer.write(frame(WINDOW_UPDATE, 0, 0, struct.pack(">I", len(data))))
                    if flags & END_STREAM:
                        self.answered(stream)
                elif kind in (HEADERS, CONTINUATION):
                    if kind == HEADERS:
                        block, ends = data[5:] if flags & PRIORITY else data, bool(flags & END_STREAM)
                    else:
                        block += data
                    if flags & END_HEADERS:
                        headers = self.headers.read(block)
                        if stream in self.streams:
                            self.streams[stream][1] = headers or self.streams[stream][1]
                        if ends:
                            self.answered(stream)
                elif kind == RST_STREAM:
                    code = int.from_bytes(data)
                    self.finish(stream, Refused("refused") if code == 7 else ConnectionError(f"reset_{code}"))
                elif kind == SETTINGS and not flags & ACK:
                    self.writer.write(frame(SETTINGS, ACK, 0))
                elif kind == PING and not flags & ACK:
                    self.writer.write(frame(PING, ACK, 0, data))
                elif kind == GOAWAY:
                    self.open = False
                    last = int.from_bytes(data[:4]) & 0x7FFFFFFF
                    for number in [n for n in self.streams if n > last]:
                        self.finish(number, Refused("goaway"))
        except (OSError, asyncio.IncompleteReadError) as error:
            if isinstance(error, OSError):
                why = error
        finally:
            self.open = False
            for stream in list(self.streams):
                self.finish(stream, why)
            self.writer.close()

    def answered(self, stream):
        if stream in self.streams:
            headers = self.streams[stream][1]
            status = next((int(value) for name, value in headers if name == ":status"), 0)
            self.finish(stream, (status, headers))

    def close(self):
        self.open = False
        self.task.cancel()
