import socket, ssl, threading, subprocess, os, time, re, json, sys
os.chdir("/b/p")
seen = []
def pod(c):
    try:
        while True:
            buf = b""
            while b"\r\n\r\n" not in buf:
                d = c.recv(65536)
                if not d: return
                buf += d
            head, body = buf.split(b"\r\n\r\n", 1); low = head.lower(); path = head.split(b" ")[1]
            seen.append(head + b"\r\n\r\n" + body); n = len(seen)
            R = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
            A = {b"/close": b"", b"/once": R, b"/half": b"HTTP/1.1 200 OK\r\nContent-Le", b"/short": b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nabc", b"/bad": b"nonsense\r\n\r\n",
              b"/1xx": b"HTTP/1.1 103 Early Hints\r\nLink: </a>\r\n\r\n" + R, b"/100": b"HTTP/1.1 100 Continue\r\n\r\n" + R,
              b"/trailer": b"HTTP/1.1 200 OK\r\nTrailer: X-T\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\nX-T: 1\r\n\r\n", b"/eof": b"HTTP/1.0 200 OK\r\n\r\nuntil the end",
              b"/twolen": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 3\r\n\r\nokk", b"/both": b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nok\r\n0\r\n\r\n",
              b"/204": b"HTTP/1.1 204 No Content\r\n\r\n", b"/304": b"HTTP/1.1 304 Not Modified\r\nETag: a\r\nContent-Length: 5\r\n\r\n", b"/head": b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n",
              b"/dup": b"HTTP/1.1 200 Fine\r\nSet-Cookie: a=1\r\nSet-Cookie: b=2\r\nDate: x\r\nServer: me\r\nVia: 1.1 you\r\nAlt-Svc: h3\r\nContent-Length: 2\r\n\r\nok", b"/fold": b"HTTP/1.1 200 OK\r\nX: 1\r\n  2\r\nContent-Length: 2\r\n\r\nok",
              b"/413": b"HTTP/1.1 413 Too Big\r\nContent-Length: 0\r\nConnection: close\r\n\r\n", b"/ws403": b"HTTP/1.1 403 No\r\nContent-Length: 0\r\n\r\n", b"/101": b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: x\r\nConnection: Upgrade\r\n\r\n"}.get(path, R)
            if path == b"/reset":
                c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\1\0\0\0\0\0\0\0"); c.close(); return
            if path == b"/slow": time.sleep(1.2)
            if path == b"/once" and n == 1: return
            if b"expect" in low: time.sleep(.3)
            c.sendall(A)
            if path not in (b"/ok", b"/slow", b"/1xx", b"/100"): return
    except OSError: pass
    finally: c.close()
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
cases = {}
for p in "close half short bad reset once slow 1xx 100 trailer eof twolen both 204 304 dup fold 413 101".split():
    cases["GET " + p] = get(b"/" + p.encode())
for p in "close reset once half 413".split():
    cases["POST " + p] = b"POST /" + p.encode() + b" HTTP/1.1\r\n" + H + b"Content-Length: 3\r\n\r\nabc"
cases["HEAD"] = b"HEAD /head HTTP/1.1\r\n" + H + b"\r\n"; cases["DELETE close"] = b"DELETE /close HTTP/1.1\r\n" + H + b"\r\n"; cases["HEAD close"] = b"HEAD /close HTTP/1.1\r\n" + H + b"\r\n"
cases["expect"] = b"POST /ok HTTP/1.1\r\n" + H + b"Expect: 100-continue\r\nContent-Length: 3\r\n\r\n"
cases["expect refused"] = b"POST /413 HTTP/1.1\r\n" + H + b"Expect: 100-continue\r\nContent-Length: 3\r\n\r\n"
cases["ws refused"] = b"GET /ws403 HTTP/1.1\r\n" + H + b"Connection: Upgrade\r\nUpgrade: websocket\r\n\r\n"; cases["CONNECT"] = b"CONNECT plain.test:80 HTTP/1.1\r\n" + H + b"\r\n"
def show(b, n=420): return b.decode("latin1").replace("\r\n", "⏎")[:n]
for name, d in cases.items():
    print(name, flush=True)
    for who, port in ("caddy", 18080), ("ours", 28080):
        seen.clear(); a = raw(port, d, wait=1.6); print("   ", who, "tries", len(seen), "|", show(a), "| pod got", show(seen[0], 90) if seen else "")
        if name.startswith(("expect", "CONN")): print("       pod:", [show(x) for x in seen])
        if any(w in name for w in ("close", "reset", "half", "bad", "short", "once", "twolen")): time.sleep(10.2)
[p.kill() for p in ps]
