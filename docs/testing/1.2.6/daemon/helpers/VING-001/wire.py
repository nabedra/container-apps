"""The clients of VING-001: raw HTTP/1.1 in clear and over TLS, HTTP/2 over TLS frame by frame, TLS handshakes."""

import base64, hashlib, select, socket, ssl, struct, time

H1NAMES = {"{H}": ("plain.test", "tls.test"), "{P}": ("path.test", "tlspath.test"), "{Q}": ("path2.test", "tlspath2.test"), "{S}": ("tls.test", "tls.test")}


def fill(data, tls, ip):
    for mark, pair in H1NAMES.items():
        name = pair[tls]
        data = data.replace(mark.encode(), name.encode())
        if mark in ("{H}", "{S}"):
            data = data.replace((mark[:2] + "U}").encode(), name.upper().encode()).replace((mark[:2] + "M}").encode(), name.title().encode())
    return data.replace(b"{IP}", ip.encode())


def sni_of(case):
    blob = case["data"] if isinstance(case["data"], bytes) else b"".join(p for p in case["data"] if isinstance(p, bytes))
    for mark in ("{P}", "{Q}"):
        if mark.encode() in blob:
            return H1NAMES[mark][1]
    return "tls.test"


def context(ca, alpn, check=True):
    c = ssl.create_default_context(cafile=ca)
    if not check:
        c.check_hostname, c.verify_mode = False, ssl.CERT_NONE
    if alpn:
        c.set_alpn_protocols(alpn)
    return c


def body_record(data):
    out = {"len": len(data), "sha": hashlib.sha256(data).hexdigest()}
    if len(data) <= 400:
        out["text"] = data.decode("latin1")
    return out


class Responses:
    """Parses what a server sends, as far as it got."""

    def __init__(self, methods):
        self.methods, self.buf, self.final, self.interim, self.cur, self.raw = methods, bytearray(), [], [], None, None
        self.first_body = self.last_body = None

    def feed(self, data):
        self.buf += data
        while self.step():
            pass

    def step(self):
        b = self.buf
        if self.raw is not None:
            self.raw += b
            del b[:]
            return False
        if self.cur is None:
            end = b.find(b"\r\n\r\n")
            if end < 0:
                return False
            lines = bytes(b[:end]).split(b"\r\n")
            del b[: end + 4]
            first = lines[0].split(b" ", 2)
            status = int(first[1]) if len(first) > 1 and first[1].isdigit() else 0
            headers = [(k.decode("latin1"), v.strip(b" \t").decode("latin1")) for k, _, v in (l.partition(b":") for l in lines[1:])]
            head = {"status": status, "version": first[0].decode("latin1"), "reason": first[2].decode("latin1") if len(first) > 2 else "", "headers": headers}
            if status == 101:
                self.final.append(head)
                self.raw = bytearray()
                return True
            if 100 <= status < 200:
                self.interim.append(head)
                return True
            low = {k.lower(): v for k, v in headers}
            method = self.methods[len(self.final)] if len(self.final) < len(self.methods) else self.methods[-1]
            if method == "HEAD" or status in (204, 304):
                mode = 0
            elif "chunked" in low.get("transfer-encoding", "").lower():
                mode = "chunked"
            elif "content-length" in low and low["content-length"].isdigit():
                mode = int(low["content-length"])
            else:
                mode = "close"
            self.cur = dict(head, mode=mode, data=bytearray(), trailers=[], chunk=None)
            return True
        c = self.cur
        if c["mode"] == "close":
            c["data"] += b
            del b[:]
            return False
        if c["mode"] == "chunked":
            if c["chunk"] is None:
                end = b.find(b"\r\n")
                if end < 0:
                    return False
                try:
                    c["chunk"] = int(bytes(b[:end]).split(b";")[0], 16)
                except ValueError:
                    c["bad"] = True
                    return False
                del b[: end + 2]
                return True
            if c["chunk"]:
                if len(b) < c["chunk"] + 2:
                    return False
                self.mark()
                c["data"] += b[: c["chunk"]]
                del b[: c["chunk"] + 2]
                c["chunk"] = None
                return True
            end = b.find(b"\r\n")
            if end < 0:
                return False
            line = bytes(b[:end])
            del b[: end + 2]
            if line:
                c["trailers"].append(line.decode("latin1"))
                return True
            self.done()
            return True
        take = min(c["mode"] - len(c["data"]), len(b))
        if take:
            self.mark()
        c["data"] += b[:take]
        del b[:take]
        if len(c["data"]) == c["mode"]:
            self.done()
            return True
        return False

    def mark(self):
        self.last_body = time.monotonic()
        self.first_body = self.first_body or self.last_body

    def done(self, complete=True):
        c, self.cur = self.cur, None
        out = {k: c[k] for k in ("status", "version", "reason", "headers", "trailers")}
        out["body"] = body_record(bytes(c["data"]))
        if not complete:
            out["incomplete"] = True
        self.final.append(out)

    def end(self, closed):
        if self.cur:
            self.done(self.cur["mode"] == "close" and closed)
        if self.buf:
            self.final.append({"status": 0, "junk": body_record(bytes(self.buf))})


def exchange(ip, port, case, tls, ca):
    """One H1 case on one connection."""
    sni = case.get("sni", sni_of(case)) if tls or "sni" in case else None
    sock = socket.create_connection((ip, port), timeout=10)
    if tls:
        try:
            sock = context(ca, ["http/1.1"], check=sni is not None).wrap_socket(sock, server_hostname=sni)
        except (OSError, ssl.SSLError) as e:
            return {"responses": [], "tls": "refused", "closed": True}
    data = case["data"]
    phases = [data] if isinstance(data, bytes) else list(data)
    if case.get("expect100"):
        at = phases[0].find(b"\r\n\r\n") + 4
        phases = [phases[0][:at], ("continue",), phases[0][at:]]
    if case.get("phases_end"):
        phases.append((case["phases_end"],))
    got = Responses(case.get("methods", ["HEAD" if phases[0][:5] == b"HEAD " else "GET"] if phases and isinstance(phases[0], bytes) else ["GET"]))
    n, wait, seen = case.get("n", 1), case.get("wait", 3), bytearray()
    sock.setblocking(False)
    out, closed, start, last, sleep_until, until = memoryview(b""), None, time.monotonic(), time.monotonic(), 0, None
    deadline = start + wait * 2 + sum(p[1] for p in phases if isinstance(p, tuple) and p[0] == "sleep") + 30
    while True:
        now = time.monotonic()
        while not out and phases and now >= sleep_until:
            p = phases[0]
            if isinstance(p, bytes):
                out = memoryview(fill(p, tls, ip))
            elif p[0] == "sleep":
                sleep_until = now + p[1]
            elif p[0] == "halfclose":
                try:
                    socket.socket.shutdown(sock, socket.SHUT_WR)
                except OSError:
                    pass
            elif p[0] == "continue":
                if got.final:
                    phases = []
                    break
                if not any(r["status"] == 100 for r in got.interim) and now - last < 2:
                    break
            elif p[0] == "until":
                if p[1] not in seen and now - last < wait:
                    break
            phases.pop(0)
        if closed is not None:
            break
        idle = now - last
        sending = bool(out or phases)
        if not sending and ((len(got.final) >= n and got.raw is None and idle > case.get("settle", 0.4) and not case.get("idle")) or idle > wait):
            break
        if now > deadline:
            break
        try:
            r, w, _ = select.select([sock], [sock] if out else [], [], 0.05)
            if tls and sock.pending():
                r = [sock]
            if w:
                try:
                    sent = sock.send(out[:65536])
                    out, last = out[sent:], time.monotonic()
                except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError):
                    pass
                except OSError:
                    out, phases = memoryview(b""), []
            if r:
                try:
                    d = sock.recv(262144)
                    if not d:
                        closed = "fin"
                    else:
                        last = time.monotonic()
                        if len(seen) < 100000:
                            seen += d
                        got.feed(d)
                except (ssl.SSLWantWriteError, ssl.SSLWantReadError, BlockingIOError):
                    pass
        except ssl.SSLEOFError:
            closed = "eof"
        except OSError:
            closed = "reset"
    got.end(closed is not None)
    sock.close()
    record = {"responses": got.final, "closed": closed is not None}
    if got.interim:
        record["interim"] = got.interim
    if got.raw is not None:
        record["tunnel"] = body_record(bytes(got.raw))
    if case.get("stream"):
        record["streamed"] = bool(got.first_body and got.last_body - got.first_body > 1.2)
    if case.get("idle") or case["id"].startswith("t-"):
        record["seconds"] = round(time.monotonic() - start)
    return record


# --- HTTP/2 ---

def integer(value, prefix, first=0):
    top = (1 << prefix) - 1
    if value < top:
        return bytes([first | value])
    out, value = [first | top], value - top
    while value >= 128:
        out.append(value & 127 | 128)
        value >>= 7
    return bytes(out + [value])


def block(headers):
    """Literal fields without indexing and without Huffman: exactly what the case says, however wrong."""
    return b"".join(b"\0" + integer(len(k), 7) + k + integer(len(v), 7) + v for k, v in headers)


def frame(kind, flags, stream, payload=b""):
    return struct.pack(">I", len(payload))[1:] + bytes([kind, flags]) + struct.pack(">I", stream) + payload


PREFACE = b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + frame(4, 0, 0, struct.pack(">HI", 4, 1 << 30)) + frame(8, 0, 0, struct.pack(">I", (1 << 30) - 65535))


def header_frames(stream, payload, end):
    parts = [payload[i:i + 16384] for i in range(0, len(payload), 16384)] or [b""]
    out = b""
    for i, part in enumerate(parts):
        flags = (4 if i == len(parts) - 1 else 0) | (1 if end and i == 0 else 0)
        out += frame(1 if i == 0 else 9, flags, stream, part)
    return out


def h2_exchange(ip, case, ca):
    import hpack

    sni = case.get("sni", "tls.test")
    if any(b"tlspath.test" == v for _, v in case["headers"]):
        sni = "tlspath.test"
    raw = context(ca, ["h2"]).wrap_socket(socket.create_connection((ip, 443), timeout=10), server_hostname=sni)
    decoder = hpack.Decoder(max_header_list_size=1 << 24)
    decoder.max_allowed_table_size = 65536
    headers = [(k, v.replace(b"{IP}", ip.encode())) for k, v in case["headers"]]
    body, trailers, count, wait = case.get("body"), case.get("trailers"), case.get("streams", 1), case.get("wait", 3)
    streams = {}
    out = bytearray(PREFACE)
    pending = {}
    for i in range(count):
        sid = 1 + 2 * i
        streams[sid] = {"interim": [], "data": bytearray(), "done": False}
        out += header_frames(sid, block(headers), body is None and trailers is None)
        if body is not None or trailers is not None:
            pending[sid] = 0
    raw.setblocking(False)
    window, peer_initial, stream_window = 65535, 65535, {}
    inbuf, frag, goaway, closed, settings = bytearray(), None, None, False, {}
    start = last = time.monotonic()
    firsts = lasts = None
    hold = case.get("expect100", False)
    while True:
        now = time.monotonic()
        if hold and (any(s["interim"] or s.get("status") for s in streams.values()) or now - start > 2):
            hold = False
        if not hold and len(out) < 65536:
            for sid in list(pending):
                off = pending[sid]
                s = streams[sid]
                if s["done"]:
                    del pending[sid]
                    continue
                data = body or b""
                while off < len(data) and len(out) < 262144:
                    room = min(window, peer_initial + stream_window.get(sid, 0) - off, 16384, len(data) - off)
                    if room <= 0:
                        break
                    off += room
                    window -= room
                    out += frame(0, 1 if off == len(data) and trailers is None else 0, sid, data[off - room:off])
                pending[sid] = off
                if off == len(data):
                    if trailers is not None:
                        out += header_frames(sid, block(trailers), True)
                    elif not data:
                        out += frame(0, 1, sid)
                    del pending[sid]
        if all(s["done"] for s in streams.values()) or closed or now - last > wait or now - start > wait * 3 + 30:
            break
        try:
            r, w, _ = select.select([raw], [raw] if out else [], [], 0.05)
            if raw.pending():
                r = [raw]
            if w:
                try:
                    sent = raw.send(out[:65536])
                    del out[:sent]
                    last = time.monotonic()
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                    pass
                except OSError:
                    out = bytearray()
            if r:
                try:
                    d = raw.recv(262144)
                    if not d:
                        closed = True
                    inbuf += d
                    last = time.monotonic()
                except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                    pass
        except OSError:
            closed = True
        at = 0
        while len(inbuf) - at >= 9:
            size = int.from_bytes(inbuf[at:at + 3], "big")
            if len(inbuf) - at < 9 + size:
                break
            kind, flags = inbuf[at + 3], inbuf[at + 4]
            sid = int.from_bytes(inbuf[at + 5:at + 9], "big") & 0x7FFFFFFF
            payload = bytes(inbuf[at + 9:at + 9 + size])
            at += 9 + size
            s = streams.get(sid)
            if kind == 4 and not flags & 1:
                for i in range(0, len(payload), 6):
                    k, v = struct.unpack(">HI", payload[i:i + 6])
                    settings[k] = v
                peer_initial = settings.get(4, 65535)
                out += frame(4, 1, 0)
            elif kind == 8:
                inc = int.from_bytes(payload, "big")
                if sid:
                    stream_window[sid] = stream_window.get(sid, 0) + inc
                else:
                    window += inc
            elif kind == 6 and not flags & 1:
                out += frame(6, 1, 0, payload)
            elif kind == 7:
                goaway = int.from_bytes(payload[4:8], "big")
            elif kind == 3 and s:
                s["reset"], s["done"] = int.from_bytes(payload, "big"), True
            elif kind in (1, 9):
                if kind == 1:
                    skip = (1 if flags & 8 else 0) + (5 if flags & 32 else 0)
                    pad = payload[0] if flags & 8 else 0
                    frag = [sid, payload[skip:len(payload) - pad], flags & 1]
                else:
                    frag[1] += payload
                if flags & 4:
                    fields = [(k, v) for k, v in decoder.decode(frag[1])]
                    s = streams.get(frag[0])
                    if s is not None:
                        status = dict(fields).get(":status")
                        rest = [(k, v) for k, v in fields if k != ":status"]
                        if status and status.startswith("1"):
                            s["interim"].append({"status": int(status), "headers": rest})
                        elif status:
                            s["status"], s["headers"] = int(status), rest
                        else:
                            s["trailers"] = rest
                        if frag[2]:
                            s["done"] = True
            elif kind == 0 and s:
                pad = payload[0] if flags & 8 else 0
                data = payload[1:len(payload) - pad] if flags & 8 else payload
                if data:
                    lasts = time.monotonic()
                    firsts = firsts or lasts
                s["data"] += data
                if flags & 1:
                    s["done"] = True
        del inbuf[:at]
        if goaway is not None and closed:
            break
    raw.close()
    responses = []
    for sid, s in streams.items():
        if "status" in s:
            r = {"status": s["status"], "headers": s["headers"], "trailers": s.get("trailers", []), "body": body_record(bytes(s["data"]))}
            if not s["done"]:
                r["incomplete"] = True
        else:
            r = {"status": 0, "refused": "RST %d" % s["reset"] if "reset" in s else "GOAWAY %s" % goaway if goaway is not None else "closed" if closed else "silent"}
        if s["interim"]:
            r["interim"] = s["interim"]
        responses.append(r)
    record = {"responses": responses, "settings": settings}
    if case.get("stream"):
        record["streamed"] = bool(firsts and lasts - firsts > 1.2)
    return record


# --- TLS handshakes ---

HANDSHAKES = [
    ("sni-ok", "tls.test", {}), ("sni-upper", "TLS.TEST", {}), ("sni-none", None, {}), ("sni-unknown", "nothing.test", {}), ("sni-http-only", "plain.test", {}),
    ("alpn-h2", "tls.test", {"alpn": ["h2"]}), ("alpn-both", "tls.test", {"alpn": ["h2", "http/1.1"]}), ("alpn-reverse", "tls.test", {"alpn": ["http/1.1", "h2"]}),
    ("alpn-10", "tls.test", {"alpn": ["http/1.0"]}), ("alpn-foo", "tls.test", {"alpn": ["foo"]}), ("alpn-none", "tls.test", {"alpn": None}),
    ("tls12", "tls.test", {"v": "TLSv1_2"}), ("tls11", "tls.test", {"v": "TLSv1_1"}), ("tls10", "tls.test", {"v": "TLSv1"}),
    ("tls12-cbc", "tls.test", {"v": "TLSv1_2", "ciphers": "ECDHE-ECDSA-AES128-SHA"}), ("tls12-no-ecdhe", "tls.test", {"v": "TLSv1_2", "ciphers": "AES128-GCM-SHA256"}),
]


def handshake(ip, name, opts, ca):
    c = context(ca, opts.get("alpn", ["h2", "http/1.1"]), check=False)
    if "v" in opts:
        c.set_ciphers(opts.get("ciphers", "DEFAULT") + ":@SECLEVEL=0")
        c.minimum_version = c.maximum_version = getattr(ssl.TLSVersion, opts["v"])
    try:
        with c.wrap_socket(socket.create_connection((ip, 443), timeout=10), server_hostname=name) as s:
            der = s.getpeercert(binary_form=True)
            return {"tls": s.version(), "alpn": s.selected_alpn_protocol(), "certificate": hashlib.sha256(der).hexdigest()[:12]}
    except (OSError, ssl.SSLError, ValueError):
        return {"tls": "refused"}
