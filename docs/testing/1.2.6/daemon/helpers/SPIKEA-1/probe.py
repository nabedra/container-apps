import socket, ssl, threading, subprocess, os, time, re, json, sys
os.chdir("/b/p")
seen = []
def pod(c):
    try:
        buf = b""
        while True:
            while b"\r\n\r\n" not in buf:
                d = c.recv(65536)
                if not d: return
                buf += d
            head, buf = buf.split(b"\r\n\r\n", 1)
            low = head.lower(); body = b""
            if b"transfer-encoding: chunked" in low:
                while not (body.endswith(b"0\r\n\r\n") or re.search(rb"0\r\n(?:.+\r\n)*\r\n$", body)):
                    if buf: body += buf; buf = b""; continue
                    d = c.recv(65536)
                    if not d: break
                    body += d
            elif m := re.search(rb"content-length: (\d+)", low):
                n = int(m[1])
                while len(buf) < n: buf += c.recv(65536)
                body, buf = buf[:n], buf[n:]
            seen.append(head + b"\r\n\r\n" + body)
            if b"upgrade: websocket" in low:
                c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade, X-Hop\r\nX-Hop: 1\r\nKeep-Alive: 5\r\nSec-WebSocket-Accept: x\r\n\r\n")
                while d := c.recv(100): c.sendall(b"echo " + d)
                return
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: X-Hop\r\nX-Hop: 1\r\nx_under: 1\r\nx-low-case: 1\r\nKeep-Alive: 5\r\n\r\nok")
    except OSError: pass
def listen():
    s = socket.create_server(("127.0.0.1", 19000), backlog=50)
    while True: threading.Thread(target=pod, args=(s.accept()[0],), daemon=True).start()
threading.Thread(target=listen, daemon=True).start()
nca = "/b/bin/nca"
subprocess.run([nca, "spike", "make", "in", "127.0.0.1:19000", "0"], check=True)
def sub(f, *p):
    t = open(f).read()
    for a, b in p: t = t.replace(a, b)
    open(f, "w").write(t)
sub("in/caddy.json", ('":80"', '":18080"'), ('":443"', '":18443"'), ("/certs/", "/b/p/in/certs/"))
# a second route below a path, in both
c = json.load(open("in/caddy.json")); srv = c["apps"]["http"]["servers"]["nca_http"]
r = json.loads(json.dumps(srv["routes"][0])); r["match"][0] = {"host": ["path.test"], "path_regexp": {"pattern": "^/api(?:/|\\z)"}}
srv["routes"].insert(0, r); json.dump(c, open("in/caddy.json", "w"))
t = json.load(open("in/one.json")); r = dict(t["table"]["routes"][0]); r.update(domain="path.test", path="/api"); t["table"]["routes"].append(r); json.dump(t, open("in/one.json", "w"))
sub("in/upstreams/Corefile", ("/etc/nca-upstreams", "/b/p/in/upstreams"))
env = {**os.environ, "XDG_DATA_HOME": "/tmp/d", "XDG_CONFIG_HOME": "/tmp/c"}
q = dict(stdout=open("log.txt", "w"), stderr=subprocess.STDOUT, env=env)
ps = [subprocess.Popen(["/b/bin/coredns", "-conf", "in/upstreams/Corefile"], **q), subprocess.Popen(["/b/bin/caddy", "run", "--config", "in/caddy.json"], **q), subprocess.Popen([nca, "spike", "ingress", "28080", "28443", "in/one.json", "1", "multi"], **q)]
time.sleep(3)
def raw(port, data, more=None, wait=0.6):
    s = socket.create_connection(("127.0.0.1", port)); s.settimeout(wait); out = b""
    try:
        s.sendall(data)
        while True:
            d = s.recv(65536)
            if not d: out += b"<closed>"; break
            out += d
            if more and b"\r\n\r\n" in out: s.sendall(more); more = None
    except socket.timeout: pass
    except OSError as e: out += b"<%s>" % type(e).__name__.encode()
    s.close(); return out
H = b"Host: plain.test\r\n"
def get(path, host=b"plain.test"): return b"GET " + path + b" HTTP/1.1\r\nHost: " + host + b"\r\n\r\n"
cases = {
 "plain": get(b"/a?b=c%20d"),
 "forged forwarded": b"GET / HTTP/1.1\r\n" + H + b"X-Forwarded-For: 9.9.9.9\r\nX-Forwarded-Proto: x\r\nX-Forwarded-Host: y\r\nX-Forwarded-Port: 1\r\nForwarded: for=1\r\nx_under: 1\r\nuser-agent: u\r\naccept-encoding: br\r\n\r\n",
 "hop by hop": b"GET / HTTP/1.1\r\n" + H + b"Connection: close, X-Me\r\nX-Me: 1\r\nKeep-Alive: 1\r\nProxy-Connection: 1\r\nProxy-Authorization: 1\r\nTE: trailers, gzip\r\nTrailer: x\r\nUpgrade: h2c\r\n\r\n",
 "host case and port": get(b"/", b"PLAIN.test:18080"), "host final dot": get(b"/", b"plain.test."),
 "unknown host": get(b"/", b"no.test"), "https only host on 80": get(b"/x?y=%2F", b"tls.test:18080"),
 "absolute form": b"GET http://plain.test/z HTTP/1.1\r\nHost: other.test\r\n\r\n",
 "options *": b"OPTIONS * HTTP/1.1\r\n" + H + b"\r\n", "connect": b"CONNECT plain.test:80 HTTP/1.1\r\n" + H + b"\r\n",
 "http/1.0": b"GET / HTTP/1.0\r\n" + H + b"\r\n", "http/1.0 no host": b"GET / HTTP/1.0\r\n\r\n",
 "post cl": b"POST / HTTP/1.1\r\n" + H + b"Content-Length: 3\r\n\r\nabc", "post cl 0": b"POST / HTTP/1.1\r\n" + H + b"Content-Length: 0\r\n\r\n", "post none": b"POST / HTTP/1.1\r\n" + H + b"\r\n",
 "chunked with trailer": b"POST / HTTP/1.1\r\n" + H + b"Trailer: X-T\r\nTransfer-Encoding: chunked\r\n\r\n3;ext=1\r\nabc\r\n0\r\nX-T: 1\r\n\r\n",
 "get chunked": b"GET / HTTP/1.1\r\n" + H + b"Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n0\r\n\r\n",
 "! two lengths differ": b"POST / HTTP/1.1\r\n" + H + b"Content-Length: 3\r\nContent-Length: 4\r\n\r\nabcd",
 "! two lengths same": b"POST / HTTP/1.1\r\n" + H + b"Content-Length: 3\r\nContent-Length: 3\r\n\r\nabc",
 "! length list": b"POST / HTTP/1.1\r\n" + H + b"Content-Length: 3, 3\r\n\r\nabc", "! length +3": b"POST / HTTP/1.1\r\n" + H + b"Content-Length: +3\r\n\r\nabc",
 "! cl then te": b"POST / HTTP/1.1\r\n" + H + b"Content-Length: 3\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
 "! te then cl": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: chunked\r\nContent-Length: 3\r\n\r\n0\r\n\r\n",
 "! te gzip, chunked": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: gzip, chunked\r\n\r\n0\r\n\r\n",
 "! te chunked twice": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: chunked\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
 "! te identity": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: identity\r\nContent-Length: 3\r\n\r\nabc",
 "! te on 1.0": b"POST / HTTP/1.0\r\n" + H + b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
 "! te \\x0b": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: \x0bchunked\r\n\r\n0\r\n\r\n",
 "! space before colon": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding : chunked\r\n\r\n0\r\n\r\n",
 "! obs-fold": b"GET / HTTP/1.1\r\n" + H + b"X-A: 1\r\n  folded\r\n\r\n", "! fold first": b"GET / HTTP/1.1\r\n X: 1\r\n" + H + b"\r\n",
 "! bare LF lines": b"GET / HTTP/1.1\nHost: plain.test\n\n", "! one bare LF": b"GET / HTTP/1.1\r\n" + H + b"X-A: 1\nX-B: 2\r\n\r\n",
 "! bare CR": b"GET / HTTP/1.1\r\n" + H + b"X-A: 1\rX-B: 2\r\n\r\n", "! NUL": b"GET / HTTP/1.1\r\n" + H + b"X-A: a\0b\r\n\r\n", "! NUL in name": b"GET / HTTP/1.1\r\n" + H + b"X\0A: a\r\n\r\n",
 "! no host": b"GET / HTTP/1.1\r\n\r\n", "! two hosts": b"GET / HTTP/1.1\r\n" + H + H + b"\r\n", "! empty host": b"GET / HTTP/1.1\r\nHost:\r\n\r\n",
 "! host with space": get(b"/", b"plain.test x"), "! host with slash": get(b"/", b"plain.test/x"), "! host with @": get(b"/", b"a@plain.test"), "! host bad port": get(b"/", b"plain.test:8x"),
 "! chunk size bare LF": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: chunked\r\n\r\n3\nabc\n0\n\n", "! chunk size huge": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: chunked\r\n\r\nfffffffffffffffff\r\nabc", "! chunk 0x": b"POST / HTTP/1.1\r\n" + H + b"Transfer-Encoding: chunked\r\n\r\n0x3\r\nabc\r\n0\r\n\r\n",
 "! 1 MiB of headers": b"GET / HTTP/1.1\r\n" + H + b"".join(b"X-%d: %s\r\n" % (i, b"a" * 1000) for i in range(1100)) + b"\r\n",
 "900 KiB of headers": b"GET / HTTP/1.1\r\n" + H + b"".join(b"X-%d: %s\r\n" % (i, b"a" * 1000) for i in range(900)) + b"\r\n",
 "90 KiB of headers": b"GET / HTTP/1.1\r\n" + H + b"".join(b"X-%d: %s\r\n" % (i, b"a" * 1000) for i in range(90)) + b"\r\n",
 "150 small headers": b"GET / HTTP/1.1\r\n" + H + b"".join(b"X-%d: a\r\n" % i for i in range(150)) + b"\r\n",
 "70 KiB path": get(b"/" + b"a" * 70000), "8 bit in path": get(b"/\xc3\xa9"), "quote in path": get(b'/a"b<c>{d}|e^`\\'), "bad escape": get(b"/%zz"), "8 bit header": b"GET / HTTP/1.1\r\n" + H + b"X-A: \xe9\r\n\r\n",
 "lower method": b"get / HTTP/1.1\r\n" + H + b"\r\n", "odd method": b"BREW / HTTP/1.1\r\n" + H + b"\r\n", "http/1.2": b"GET / HTTP/1.2\r\n" + H + b"\r\n", "http/2.0 text": b"GET / HTTP/2.0\r\n" + H + b"\r\n", "leading CRLF": b"\r\n\r\n" + get(b"/"), "two spaces": b"GET  / HTTP/1.1\r\n" + H + b"\r\n",
 "pipelined": get(b"/1") + get(b"/2") + get(b"/3"), "tls to http port": b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03", "garbage": b"hello\r\n\r\n",
}
for p in [b"/api", b"/api/", b"/api/x", b"/apix", b"/API", b"/%61pi", b"/api%2Fx", b"/x/../api", b"/x/%2e%2e/api/", b"/api/../x", b"//api", b"/./api", b"/api/%2e%2e/x", b"/x/..%2fapi", b"/api;v=1", b"/api%00", b"/api//x", b"/api/.", b"/a%zz/../api", b"/..//api", b"/api%3Fx", b"/api?x", b"/api%"]:
    cases["path " + p.decode()] = get(p, b"path.test")
def show(b, n=420): return re.sub(r"(a{50,})", lambda m: f"a*{len(m[1])}", b.decode("latin1")).replace("\r\n", "⏎").replace("\0", "␀")[:n]
def norm(b): return re.sub(rb"(?i)\r\n(date|server|via|alt-svc): [^\r]*", b"", b)
for name, d in cases.items():
    r = {}
    for who, port in ("caddy", 18080), ("ours", 28080):
        seen.clear(); a = raw(port, d); time.sleep(.02); r[who] = (a, list(seen))
    pods = {w: len(v[1]) for w, v in r.items()}; st = {w: re.findall(rb"HTTP/1.[01] (\d+)", v[0]) for w, v in r.items()}
    same = st["caddy"] == st["ours"] and pods["caddy"] == pods["ours"]
    print(("  " if same else "≠ ") + name, "| caddy", *[s.decode() for s in st["caddy"]], "pod", pods["caddy"], "| ours", *[s.decode() for s in st["ours"]], "pod", pods["ours"])
    if name in ("plain", "forged forwarded", "hop by hop", "absolute form", "chunked with trailer", "https only host on 80", "http/1.0", "get chunked", "options *", "! cl then te", "! one bare LF", "! no host", "unknown host", "post none", "path /x/%2e%2e/api/", "quote in path", "host case and port"):
        for w, (a, s) in r.items(): print("     ", w, "answer", show(a)); [print("     ", w, "pod got", show(x)) for x in s]
ws = b"GET /ws HTTP/1.1\r\n" + H + b"Connection: keep-alive, Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Key: x\r\n\r\n"
for who, port in ("caddy", 18080), ("ours", 28080):
    seen.clear(); print("websocket", who, show(raw(port, ws, b"hi")), "| pod got", [show(x) for x in seen])
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
def tls(port, name, **k):
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT); c.check_hostname = False; c.verify_mode = ssl.CERT_NONE; c.set_alpn_protocols(k.get("alpn", ["h2", "http/1.1"]))
    if "v" in k: c.maximum_version = k["v"]; c.set_ciphers(k.get("ciphers", "DEFAULT@SECLEVEL=0")); c.minimum_version = k["v"]
    try:
        s = c.wrap_socket(socket.create_connection(("127.0.0.1", port)), server_hostname=name)
        return s.version(), s.cipher()[0], s.selected_alpn_protocol()
    except Exception as e: return str(e)[:90]
V = ssl.TLSVersion
for label, name, k in [("tls 1.3", "tls.test", {}), ("no name", None, {}), ("unknown name", "no.test", {}), ("host of :80 only", "plain.test", {}), ("alpn none fits", "tls.test", {"alpn": ["foo"]}), ("alpn http/1.0", "tls.test", {"alpn": ["http/1.0"]}), ("1.2", "tls.test", {"v": V.TLSv1_2}), ("1.1", "tls.test", {"v": V.TLSv1_1}), ("1.2 cbc", "tls.test", {"v": V.TLSv1_2, "ciphers": "ECDHE-ECDSA-AES128-SHA"}), ("upper case name", "TLS.TEST", {})]:
    print("tls", label, "| caddy", tls(18443, name, **k), "| ours", tls(28443, name, **k))
for who, port in ("caddy", 18443), ("ours", 28443):
    out = subprocess.run(["nghttp", "-nv", "--no-dep", f"https://127.0.0.1:{port}/", "-H", ":authority: tls.test"], capture_output=True, text=True).stdout
    print("h2 settings", who, re.findall(r"\[(SETTINGS_\w+)\(0x\w+\):(\d+)\]", out)); print("   ", re.findall(r"recv \(stream_id=\d+\) (.*)", out))
    r = subprocess.run(["curl", "-sk", "--http2", "-o", "/dev/null", "-w", "%{http_code}", "--connect-to", f"::127.0.0.1:{port}", "-H", "Host: other.test", "https://tls.test/"], capture_output=True, text=True).stdout
    print("   h2 authority other than the TLS name:", r)
    seen.clear(); subprocess.run(["curl", "-sk", "--http2", "-o", "/dev/null", "--connect-to", f"::127.0.0.1:{port}", "-d", "abc", "-H", "Cookie: a=1", "https://tls.test/p?q"]); print("    h2 pod got", [show(x) for x in seen])
[p.kill() for p in ps]
