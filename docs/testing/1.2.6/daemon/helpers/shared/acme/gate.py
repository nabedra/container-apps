#!/usr/bin/env python3
"""The DNS server and the door in front of Pebble. See README.md. Standard library only."""
import base64, http.client, http.server, json, os, socket, socketserver, ssl, struct, threading, time

SELF_IP = os.environ["GATE_IP"]
AUTHORITY_IP = os.environ["PEBBLE_IP"]
STATE = os.environ.get("GATE_STATE", "/state")
FORWARD = os.environ.get("GATE_FORWARD", "127.0.0.11")
# Names of the authority. The Let's Encrypt one is for a product that has no setting (1.2.5's Caddy).
# Its staging server is another authority in real life, so it does not exist here: Caddy would otherwise
# make a second account and order every name twice in the same log.
NAMES = ["pebble", "acme-v02.api.letsencrypt.org"]
# Never forwarded: a check must not reach a real authority.
SINKS = ["letsencrypt.org", "zerossl.com", "pebble"]

lock = threading.RLock()
records = {n: {"A": [SELF_IP]} for n in NAMES}
nxdomain, zones, rules = set(), {"nca.test"}, {}
flags = {"ari": True, "down": False, "negative_ttl": 1}
urls = {"order": {}, "authz": {}, "chall": {}, "finalize": {}, "cert": {}, "serial": {}}
failed_authz, failed_orders, told = {}, {}, set()


def event(kind, **f):
    f = {"t": round(time.time(), 3), "kind": kind, **f}
    with lock, open(os.path.join(STATE, "events.jsonl"), "a") as out:
        out.write(json.dumps(f, sort_keys=True) + "\n")


# ---------------------------------------------------------------- DNS
TYPES = {"A": 1, "NS": 2, "SOA": 6, "AAAA": 28, "CAA": 257}


def wire_name(n):
    return b"".join(bytes([len(p)]) + p.encode() for p in n.rstrip(".").split(".") if p) + b"\0"


def rr(name, rtype, data, ttl=1):
    return wire_name(name) + struct.pack(">HHIH", TYPES[rtype], 1, ttl, len(data)) + data


def rdata(rtype, value):
    if rtype == "A":
        return socket.inet_aton(value)
    if rtype == "AAAA":
        return socket.inet_pton(socket.AF_INET6, value)
    if rtype == "NS":
        return wire_name(value)
    flag, tag, val = value.split(" ", 2)  # CAA: '0 issue letsencrypt.org'
    return bytes([int(flag), len(tag)]) + tag.encode() + val.strip('"').encode()


def zone_of(name):
    for z in sorted(zones, key=len, reverse=True):
        if name == z or name.endswith("." + z):
            return z


def soa(zone):
    ttl = int(flags["negative_ttl"])
    data = wire_name("ns1." + zone) + wire_name("admin." + zone) + struct.pack(">IIIII", 1, 60, 60, 600, ttl)
    return rr(zone, "SOA", data, ttl)


def answer(query):
    qid, qflags = struct.unpack(">HH", query[:4])
    p, parts = 12, []
    while query[p]:
        parts.append(query[p + 1:p + 1 + query[p]].decode("ascii", "replace"))
        p += query[p] + 1
    qtype = struct.unpack(">H", query[p + 1:p + 3])[0]
    question = query[12:p + 5]
    name = ".".join(parts).lower()
    tname = next((k for k, v in TYPES.items() if v == qtype), None)
    with lock:
        zone = zone_of(name)
        sunk = any(name == s or name.endswith("." + s) for s in SINKS)
        if not (name in records or name in nxdomain or zone or sunk):
            return None
        rec = records.get(name, {})
        an, ns, ar, rcode = [], [], [], 0
        if name in nxdomain:
            rcode = 3
        elif zone and name == zone and tname == "NS":
            an = [rr(zone, "NS", wire_name("ns1." + zone))]
            ar = [rr("ns1." + zone, "A", socket.inet_aton(SELF_IP))]
        elif zone and name == zone and tname == "SOA":
            an = [soa(zone)]
        elif zone and name == "ns1." + zone:
            if tname == "A":
                an = [rr(name, "A", socket.inet_aton(SELF_IP))]
        elif tname in rec:
            an = [rr(name, tname, rdata(tname, v)) for v in rec[tname]]
        elif not rec and name != zone and not any(k.endswith("." + name) for k in records):
            rcode = 3
        if not an and zone:
            ns = [soa(zone)]
    head = struct.pack(">HHHHHH", qid, 0x8480 | (qflags & 0x0100) | rcode, 1, len(an), len(ns), len(ar))
    return head + question + b"".join(an + ns + ar)


def resolve(query):
    try:
        out = answer(query)
        if out is None:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(3)
                s.sendto(query, (FORWARD, 53))
                out = s.recv(4096)
        return out
    except (OSError, IndexError, ValueError, struct.error):
        return None


class UDP(socketserver.BaseRequestHandler):
    def handle(self):
        data, sock = self.request
        out = resolve(data)
        if out:
            sock.sendto(out, self.client_address)


class TCP(socketserver.BaseRequestHandler):
    def handle(self):
        f = self.request.makefile("rb")
        head = f.read(2)
        if len(head) == 2:
            out = resolve(f.read(struct.unpack(">H", head)[0]))
            if out:
                self.request.sendall(struct.pack(">H", len(out)) + out)


# ---------------------------------------------------------------- the door
def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class ToAuthority(http.client.HTTPSConnection):
    ctx = None

    def connect(self):
        raw = socket.create_connection((AUTHORITY_IP, 14000), 30)
        self.sock = self.ctx.wrap_socket(raw, server_hostname="localhost")


def upstream(method, path, headers, body=None):
    c = ToAuthority("localhost", 14000, timeout=60)
    try:
        c.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in headers:
            c.putheader(k, v)
        if body is not None:
            c.putheader("Content-Length", str(len(body)))
        c.endheaders(body)
        r = c.getresponse()
        return r.status, r.getheaders(), r.read()
    finally:
        c.close()


def serial_of(pem):
    der = base64.b64decode(pem.split("-----BEGIN CERTIFICATE-----")[1].split("-----END")[0])

    def tlv(p):
        n = der[p + 1]
        start = p + 2
        if n & 0x80:
            k = n & 0x7F
            n = int.from_bytes(der[start:start + k], "big")
            start += k
        return der[p], start, start + n

    _, cert, _ = tlv(0)
    _, tbs, _ = tlv(cert)
    tag, s, e = tlv(tbs)
    if tag == 0xA0:
        tag, s, e = tlv(e)
    return format(int.from_bytes(der[s:e], "big"), "x")


class Door(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *a):
        pass

    def reply(self, status, headers, body):
        self.send_response_only(status)
        for k, v in headers:
            if k.lower() not in ("content-length", "transfer-encoding", "connection"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def nonce(self):
        _, h, _ = upstream("HEAD", "/nonce-plz", [("Host", self.headers["Host"])])
        return next((v for k, v in h if k.lower() == "replay-nonce"), "")

    def problem(self, status, kind, detail, extra=()):
        body = json.dumps({"type": "urn:ietf:params:acme:error:" + kind, "detail": detail, "status": status}).encode()
        self.reply(status, [("Content-Type", "application/problem+json"), ("Replay-Nonce", self.nonce()), *extra], body)

    def do_GET(self):
        self.pass_on()

    do_HEAD = do_GET

    def do_POST(self):
        self.pass_on()

    def pass_on(self):
        if flags["down"]:
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        try:
            body = None
            if self.command == "POST":
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            self.acme(body)
        except (OSError, ValueError, KeyError, http.client.HTTPException) as e:
            event("gate_error", path=self.path, error=type(e).__name__)
            self.close_connection = True

    def acme(self, body):
        path = "/dir" if self.path == "/directory" else self.path
        url = "https://%s%s" % (self.headers["Host"], self.path)
        protected, payload = {}, None
        if body:
            j = json.loads(body)
            protected = json.loads(unb64(j["protected"]))
            payload = json.loads(unb64(j["payload"])) if j["payload"] else None
        who = protected.get("kid", "").rsplit("/", 1)[-1]
        client = self.client_address[0]
        ari = "renewalInfo" in path or "renewal-info" in path
        if ari and not flags["ari"]:
            event("ari_off_request", path=self.path, client=client)
            return self.reply(404, [("Content-Type", "application/problem+json")], b'{"status":404}')

        domain = None
        if payload and "identifiers" in payload:  # newOrder
            domain = payload["identifiers"][0]["value"].lower()
            rule = rules.get(domain, {})
            if rule.get("kind") == "rateLimited":
                extra = []
                if rule.get("retry_after") is not None:
                    extra = [("Retry-After", str(rule["retry_after"]))]
                detail = rule.get("detail") or (
                    'too many certificates (50) already issued for "%s" in the last 168h0m0s: see '
                    "https://letsencrypt.org/docs/rate-limits/" % ".".join(domain.split(".")[-2:]))
                event("order_refused", domain=domain, account=who, error="rateLimited",
                      retry_after=rule.get("retry_after"), client=client)
                return self.problem(429, "rateLimited", detail, extra)

        chall = urls["chall"].get(url)
        if chall and payload is not None:
            domain = chall["domain"]
            event("challenge_asked", domain=domain, type=chall["type"], chall=url.rsplit("/", 1)[-1], account=who,
                  client=client)
            if rules.get(domain, {}).get("kind") == "caa":
                # Pebble does not read CAA records. The authority's answer is made here: the check fails.
                err = {"type": "urn:ietf:params:acme:error:caa", "status": 403,
                       "detail": "CAA record for %s prevents issuance" % domain}
                failed_authz[chall["authz"]] = err
                event("validation", domain=domain, type=chall["type"], ok=False, by="gate", error="caa")
                out = json.dumps({"type": chall["type"], "url": url, "token": chall["token"], "status": "processing"})
                return self.reply(200, [("Content-Type", "application/json"), ("Replay-Nonce", self.nonce()),
                                        ("Link", '<%s>;rel="up"' % chall["authz"])], out.encode())
        if url in urls["finalize"]:
            domain = urls["order"].get(urls["finalize"][url])
            event("finalize", domain=domain, order=urls["finalize"][url], account=who, client=client)
            if rules.get(domain, {}).get("kind") == "caa":
                return self.problem(403, "caa", "CAA record for %s prevents issuance" % domain)

        headers = [(k, v) for k, v in self.headers.items() if k.lower() not in ("content-length", "connection")]
        status, rh, rb = upstream(self.command, path, headers, body)
        try:  # Watching must never lose the authority's answer.
            rb = self.observe(path, url, status, rh, rb, payload, who, client, ari, domain)
        except (ValueError, KeyError, IndexError, TypeError) as e:
            event("gate_error", path=self.path, error=type(e).__name__, where="observe")
        self.reply(status, rh, rb)

    def observe(self, path, url, status, rh, rb, payload, who, client, ari, domain):
        h = {k.lower(): v for k, v in rh}
        ctype = h.get("content-type", "")
        if path == "/dir" and status == 200 and not flags["ari"]:
            d = json.loads(rb)
            d.pop("renewalInfo", None)
            rb = json.dumps(d).encode()
        if ari:
            d = json.loads(rb) if status == 200 else {}
            serial = None
            try:
                serial = format(int.from_bytes(unb64(path.rsplit("/", 1)[-1].split(".")[1]), "big"), "x")
            except (IndexError, ValueError):
                pass
            event("ari", domain=urls["serial"].get(serial), serial=serial, status=status,
                  window=d.get("suggestedWindow"), client=client)
        if "pem-certificate-chain" in ctype and status == 200:
            domain = urls["order"].get(urls["cert"].get(url))
            serial = serial_of(rb.decode())
            urls["serial"][serial] = domain
            event("certificate", domain=domain, serial=serial, account=who, client=client)
        elif "json" in ctype and rb:
            d = json.loads(rb)
            if status >= 400:
                event("error", domain=domain, path=self.path, status=status, type=d.get("type"),
                      detail=d.get("detail"), account=who, client=client)
            elif "sign-me-up" in path or "newAccount" in path:
                event("account_new" if status == 201 else "account_seen",
                      account=h.get("location", "").rsplit("/", 1)[-1], client=client)
            elif "identifiers" in d:  # an order
                loc = h.get("location", url)
                domain = d["identifiers"][0]["value"].lower()
                if status == 201:
                    event("order", domain=domain, order=loc, account=who, client=client,
                          replaces=(payload or {}).get("replaces"), status=d["status"])
                urls["order"][loc] = domain
                urls["finalize"][d["finalize"]] = loc
                for a in d.get("authorizations", []):
                    urls["authz"][a] = domain
                    if a in failed_authz:
                        failed_orders[loc] = failed_authz[a]
                if loc in failed_orders:
                    d.update(status="invalid", error=failed_orders[loc])
                    rb = json.dumps(d).encode()
                if d.get("certificate"):
                    urls["cert"][d["certificate"]] = loc
                if d["status"] == "valid":
                    event("order_valid", domain=domain, order=loc)
            elif "challenges" in d:  # an authorization
                domain = d["identifier"]["value"].lower()
                for c in d["challenges"]:
                    if c.get("error") and url not in told:
                        told.add(url)
                        event("authz_invalid", domain=domain, type=c["error"].get("type"), challenge=c["type"],
                              detail=c["error"].get("detail"))
                urls["authz"][url] = domain
                for c in d["challenges"]:
                    urls["chall"][c["url"]] = {"domain": domain, "authz": url, "type": c["type"], "token": c.get("token")}
                if url in failed_authz:
                    d["status"] = "invalid"
                    for c in d["challenges"]:
                        c.update(status="invalid", error=failed_authz[url])
                    rb = json.dumps(d).encode()
        return rb


# ---------------------------------------------------------------- what a check sets
class Control(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def done(self, body=b'{"ok":true}'):
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/log":
            try:
                with open(os.path.join(STATE, "events.jsonl"), "rb") as f:
                    return self.done(f.read())
            except FileNotFoundError:
                return self.done(b"")
        with lock:
            self.done(json.dumps({"records": records, "nxdomain": sorted(nxdomain), "zones": sorted(zones),
                                  "rules": rules, "flags": flags}).encode())

    def do_POST(self):
        j = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        with lock:
            if self.path == "/dns":
                name = j["name"].lower().rstrip(".")
                if j.get("zone"):
                    zones.add(name)
                if j.get("nx") is not None:
                    if j["nx"]:
                        nxdomain.add(name)
                        records.pop(name, None)
                    else:
                        nxdomain.discard(name)
                if j.get("type"):
                    nxdomain.discard(name)
                    rec = records.setdefault(name, {})
                    if j["values"]:
                        rec[j["type"]] = j["values"]
                    else:
                        rec.pop(j["type"], None)
                    if not rec:
                        del records[name]
            elif self.path == "/rule":
                if j.get("kind") in (None, "none"):
                    rules.pop(j["domain"].lower(), None)
                else:
                    rules[j["domain"].lower()] = j
            elif self.path == "/flags":
                flags.update(j)
        event("set", path=self.path, value=j)
        self.done()


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def handle_error(self, request, client_address):
        pass  # A client that goes away is not news.


def main():
    ToAuthority.ctx = ssl.create_default_context(cafile=os.path.join(STATE, "minica.pem"))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(os.path.join(STATE, "gate.pem"), os.path.join(STATE, "gate.key"))
    servers = []
    for port in (443, 14000):
        s = Server(("0.0.0.0", port), Door)
        s.socket = tls.wrap_socket(s.socket, server_side=True, do_handshake_on_connect=False)
        servers.append(s)
    servers.append(Server(("0.0.0.0", 8055), Control))
    socketserver.ThreadingUDPServer.allow_reuse_address = True
    socketserver.ThreadingTCPServer.allow_reuse_address = True
    servers.append(socketserver.ThreadingUDPServer(("0.0.0.0", 53), UDP))
    servers.append(socketserver.ThreadingTCPServer(("0.0.0.0", 53), TCP))
    for s in servers[1:]:
        threading.Thread(target=s.serve_forever, daemon=True).start()
    print("gate up", flush=True)
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
