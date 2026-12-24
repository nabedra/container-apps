"""The echo app of VING-001: it answers on 8080 and writes down, one JSON line each, exactly what reached it.

Events on stdout (the check follows `docker logs`): `head` when a header block is complete, `req` when the request
ended (or the connection did before it), `part` for bytes that never became a header block. `bad` lists what a
strict reader objects to in a head: nothing that an ingress forwards may have any.
The answer is chosen by `__do=` in the request target."""

import base64, gzip, hashlib, json, os, re, socket, struct, sys, threading, time

APP = os.environ.get("APP", "root")
LOCK = threading.Lock()
TOKEN = re.compile(rb"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
BIG = 65536


def emit(**event):
    event["app"] = APP
    line = json.dumps(event, separators=(",", ":"))
    with LOCK:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def packed(data):
    """Bytes for the log: whole when small, else length, hash and both ends."""
    if len(data) <= BIG:
        return {"b64": base64.b64encode(data).decode()}
    return {"len": len(data), "sha": hashlib.sha256(data).hexdigest(), "start": base64.b64encode(data[:512]).decode()}


def packed_head(head):
    """A head for the log. In a big one each long line is cut and hashed, so that every header is still there."""
    if len(head) > BIG:
        lines = [l if len(l) <= 200 else l[:100] + b" <%d bytes %s>" % (len(l), hashlib.sha256(l).hexdigest()[:16].encode())
                 for l in head[:-4].split(b"\r\n")]
        head = b"\r\n".join(lines) + b"\r\n\r\n"
        return {"b64": base64.b64encode(head).decode()}
    return packed(head)


def objections(head):
    out, lines = [], head[:-4].split(b"\r\n")
    if any(b"\n" in l or b"\r" in l for l in lines):
        out.append("bare CR or LF")
    if b"\0" in head:
        out.append("NUL")
    if not re.match(rb"^[^ \x00-\x20]+ [^ \x00-\x20]+ HTTP/1\.[01]$", lines[0]):
        out.append("request line")
    names = {}
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if not sep or not TOKEN.match(name):
            out.append("header line")
            continue
        names.setdefault(name.lower(), []).append(value.strip(b" \t"))
    lengths, coding = names.get(b"content-length", []), names.get(b"transfer-encoding", [])
    if len(set(lengths)) > 1 or any(not v.isdigit() for v in lengths):
        out.append("content-length")
    if lengths and coding:
        out.append("content-length with transfer-encoding")
    if coding and [v.lower() for v in coding] != [b"chunked"]:
        out.append("transfer-encoding")
    hosts = names.get(b"host", [])
    if len(hosts) != 1 or not re.match(rb"^[A-Za-z0-9.\-_~%!$&'()*+,;=:\[\]]+$", hosts[0] if hosts else b""):
        out.append("host")
    return out, names


class Conn:
    def __init__(self, sock, number):
        self.s, self.n, self.buf = sock, number, b""

    def more(self):
        data = self.s.recv(262144)
        if not data:
            raise EOFError
        self.buf += data

    def until(self, mark, limit=4 << 20):
        while (at := self.buf.find(mark)) < 0:
            if len(self.buf) > limit:
                raise EOFError
            self.more()
        out, self.buf = self.buf[: at + len(mark)], self.buf[at + len(mark):]
        return out

    def take(self, size, digest):
        while size:
            if not self.buf:
                self.more()
            piece, self.buf = self.buf[:size], self.buf[size:]
            digest.update(piece)
            size -= len(piece)


def body_of(c, names):
    """Reads the body as a strict server does. Returns what of it goes into the log."""
    digest, info = hashlib.sha256(), {"framing": "none", "len": 0, "trailers": [], "complete": False}
    try:
        if b"transfer-encoding" in names:
            info["framing"] = "chunked"
            while True:
                line = c.until(b"\r\n", 70000)[:-2]
                m = re.match(rb"^([0-9A-Fa-f]{1,16})([ \t]*;.*)?$", line)
                if not m:
                    info["badframe"] = True
                    break
                size = int(m[1], 16)
                if not size:
                    while (line := c.until(b"\r\n")) != b"\r\n":
                        info["trailers"].append(line[:-2].decode("latin1")[:300])
                    info["complete"] = True
                    break
                c.take(size, digest)
                info["len"] += size
                if c.until(b"\r\n", 2) != b"\r\n":
                    info["badframe"] = True
                    break
        else:
            if lengths := names.get(b"content-length"):
                info["framing"] = "length"
                size = int(lengths[0])
                c.take(size, digest)
                info["len"] = size
            info["complete"] = True
    except (EOFError, OSError, ValueError):
        pass
    info["sha"] = digest.hexdigest()
    return info


def pattern(size):
    block = bytes(range(256)) * 256
    while size > 0:
        yield block[:size]
        size -= len(block)


def response(status=b"200 OK", headers=(), body=b"", ctype=b"text/plain", length=True, version=b"HTTP/1.1"):
    out = [version + b" " + status, b"X-App: " + APP.encode()]
    if ctype:
        out.append(b"Content-Type: " + ctype)
    out += list(headers)
    if length:
        out.append(b"Content-Length: %d" % len(body))
    return b"\r\n".join(out) + b"\r\n\r\n" + body


def chunk(data):
    return b"%x\r\n%s\r\n" % (len(data), data)


def websocket(c, names):
    key = names.get(b"sec-websocket-key", [b""])[0]
    accept = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
    c.s.sendall(
        b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade, X-Hop\r\nX-Hop: 1\r\n"
        b"Keep-Alive: timeout=5\r\nProxy-Authenticate: x\r\nX-App: %s\r\nSec-WebSocket-Accept: %s\r\n\r\n" % (APP.encode(), accept)
    )

    def need(n):
        while len(c.buf) < n:
            c.more()
        out, c.buf = c.buf[:n], c.buf[n:]
        return out

    while True:
        first, second = need(2)
        size = second & 127
        if size == 126:
            size = struct.unpack(">H", need(2))[0]
        elif size == 127:
            size = struct.unpack(">Q", need(8))[0]
        mask = need(4) if second & 128 else b"\0\0\0\0"
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(need(size)))
        head = bytes([first])
        if size < 126:
            head += bytes([size])
        elif size < 65536:
            head += b"\x7e" + struct.pack(">H", size)
        else:
            head += b"\x7f" + struct.pack(">Q", size)
        c.s.sendall(head + data)
        if first & 15 == 8:
            return


def answer(c, method, do, args, names):
    """Sends the answer. True if the connection may serve another request."""
    s, text = c.s, b"ok " + APP.encode() + b"\n"
    number = lambda k, d: int(args.get(k, d))
    keep = True
    if do == "close":
        return False
    if do == "reset":
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        return False
    if do == "half":
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Le")
        return False
    if do == "short":
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 10\r\n\r\nabc")
        return False
    if do == "bad":
        s.sendall(b"nonsense\r\n\r\n")
        return False
    if do == "slow":
        time.sleep(number("ms", 1500) / 1000)
    fixed = {
        "hop": response(headers=[b"Connection: X-Hop, keep-alive", b"X-Hop: 1", b"Keep-Alive: timeout=5", b"Proxy-Authenticate: x",
                                 b"Proxy-Connection: keep-alive", b"TE: x", b"Upgrade: foo", b"x_under: 1", b"x-low-case: 1"], body=text),
        "noct": response(body=b"<html><body>no type</body></html>", ctype=None),
        "server": response(headers=[b"Server: mypod/1", b"Via: 1.1 pod", b'Alt-Svc: h3=":1"', b"Date: Tue, 15 Nov 1994 08:12:31 GMT",
                                    b"Set-Cookie: a=1", b"Set-Cookie: b=2", b"X-Forwarded-For: 1.1.1.1", b"Location: /x"], body=text),
        "chunked": response(headers=[b"Transfer-Encoding: chunked"], body=chunk(b"ok ") + chunk(b"chunked") + b"0\r\n\r\n", length=False),
        "trailer": response(headers=[b"Trailer: X-T", b"Transfer-Encoding: chunked"], body=chunk(b"ok") + b"0\r\nX-T: 1\r\n\r\n", length=False),
        "trailer2": response(headers=[b"Transfer-Encoding: chunked"], body=chunk(b"ok") + b"0\r\nX-T: 2\r\n\r\n", length=False),
        "early103": b"HTTP/1.1 103 Early Hints\r\nLink: </a.css>; rel=preload\r\n\r\n" + response(body=text),
        "c100": b"HTTP/1.1 100 Continue\r\n\r\n" + response(body=text),
        "s204": b"HTTP/1.1 204 No Content\r\nX-App: %s\r\n\r\n" % APP.encode(),
        "s205": response(status=b"205 Reset Content"),
        "s304": b'HTTP/1.1 304 Not Modified\r\nETag: "a"\r\nContent-Length: 5\r\n\r\n',
        "s206": response(status=b"206 Partial Content", headers=[b"Content-Range: bytes 0-1/5"], body=b"ok"),
        "noreason": b"HTTP/1.1 200\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nok",
        "s101": b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\nConnection: Upgrade\r\n\r\n",
        "twolen": b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nContent-Length: 3\r\n\r\nokk",
        "both": b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n",
        "fold": b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nX-F: 1\r\n  2\r\nContent-Length: 2\r\n\r\nok",
        "badchunk": b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\nzz\r\n",
        "ctl": b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nX-C: a\x00b\r\nContent-Length: 2\r\n\r\nok",
        "v10": response(version=b"HTTP/1.0", body=text),
        "closing": response(headers=[b"Connection: close"], body=text),
    }
    if do in fixed:
        out = fixed[do]
        if method == "HEAD":
            out = out.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
        s.sendall(out)
        keep = do not in ("twolen", "both", "badchunk", "ctl", "v10", "closing", "s101")
    elif do == "eof":
        s.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: text/plain\r\n\r\nuntil the end")
        return False
    elif do == "status":
        code = number("code", 418)
        s.sendall(response(status=b"%d Custom Reason" % code, headers=[b"Location: /y", b"Retry-After: 7", b'WWW-Authenticate: Basic realm="x"'], body=text))
    elif do == "many":
        s.sendall(response(headers=[b"X-%d: a" % i for i in range(number("n", 90))], body=text))
    elif do == "bighdr":
        s.sendall(response(headers=[b"X-Big: " + b"a" * number("n", 8000)], body=text))
    elif do == "big":
        size = number("n", 0)
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: %d\r\n\r\n" % size)
        for piece in pattern(0 if method == "HEAD" else size):
            s.sendall(piece)
    elif do == "bigchunk":
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
        for piece in pattern(number("n", 0)):
            s.sendall(chunk(piece))
        s.sendall(b"0\r\n\r\n")
    elif do == "sse":
        s.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nCache-Control: no-cache\r\nTransfer-Encoding: chunked\r\n\r\n")
        for i in range(3):
            s.sendall(chunk(b"data: %d\n\n" % i))
            time.sleep(1.0)
        s.sendall(b"0\r\n\r\n")
    elif do == "gzip" and any(b"gzip" in v for v in names.get(b"accept-encoding", [])):
        s.sendall(response(headers=[b"Content-Encoding: gzip"], body=gzip.compress(text * 50, mtime=0)))
    elif do == "gzip":
        s.sendall(response(body=text * 50))
    elif method == "HEAD":
        s.sendall(response(headers=[b"Content-Length: %d" % len(text)], length=False))
    else:
        s.sendall(response(body=text))
    return keep


def serve(sock, number):
    c, seq = Conn(sock, number), 0
    try:
        while True:
            try:
                sock.settimeout(None if c.buf else 8)  # idle only: the 10.5 s pause of a failing case outlasts it
                head = c.until(b"\r\n\r\n")
                sock.settimeout(None)
            except (EOFError, OSError):
                if c.buf:
                    emit(ev="part", c=number, n=seq, raw=packed(c.buf))
                return
            bad, names = objections(head)
            line = head.split(b"\r\n", 1)[0].split(b" ")
            method = line[0].decode("latin1")
            target = line[1].decode("latin1") if len(line) > 1 else ""
            emit(ev="head", c=number, n=seq, head=packed_head(head), bad=bad)
            args = dict(p.partition("=")[::2] for p in target.partition("?")[2].split("&"))
            do = args.get("__do", "")
            if do == "refuse":
                c.s.sendall(response(status=b"413 Content Too Large", headers=[b"Connection: close"], body=b"no"))
                emit(ev="req", c=number, n=seq, refused=True)
                return
            if names.get(b"expect"):
                c.s.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            body = body_of(c, names)
            emit(ev="req", c=number, n=seq, **body)
            if not body["complete"]:
                return
            seq += 1
            if do == "h2c" and names.get(b"upgrade"):  # a pod that takes the switch and answers what comes after
                c.s.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: h2c\r\nConnection: Upgrade\r\n\r\n")
                sock.settimeout(8)
                c.s.sendall(b"tunnel " + (bytes(c.buf) or sock.recv(100)))
                return
            if do == "ws" and names.get(b"upgrade"):
                websocket(c, names)
                return
            if not answer(c, method, do, args, names):
                return
    except (EOFError, OSError, ValueError):
        pass
    finally:
        sock.close()


def main():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", 8080))
    s.listen(4096)
    threading.stack_size(256 * 1024)
    number = 0
    while True:
        sock, _ = s.accept()
        number += 1
        threading.Thread(target=serve, args=(sock, number), daemon=True).start()


if __name__ == "__main__":
    main()
