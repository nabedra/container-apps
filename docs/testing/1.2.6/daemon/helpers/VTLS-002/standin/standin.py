#!/usr/bin/env python3
"""A stand-in for the cluster, to see that each sentence of VTLS-002 fails when it should. Not evidence.

Three "machines" are TLS listeners on three ports, a "leader" is a process that orders certificates from a
real Pebble (through tap.py) with ARI and `replaces`, keeps its order on disk so that the next leader goes
on, and can be told to behave badly. Needs python3-cryptography.

  standin.py run DIR --fault NAME --base-port P --directory URL --ca tap-ca.pem --domain a --domain b
  standin.py ctl DIR leader|kill-leader M|start-daemon M|off M|on M|daemon-back M

Faults: none, never-renews (the control of the record), renews-late, breaks-a-handshake, loses-the-order,
stale-after-return, no-replaces, ignores-ari, late-without-ari, logs-a-key. Of the returned machine:
silent-while-off (no fault: it answers nobody while it is off, instead of refusing), refused-after-return,
silent-after-return, fails-after-return, refused-late, drops-over-return, hangs-over-return.
"""
import base64, datetime, hashlib, json, os, signal, socket, ssl, subprocess, sys, threading, time
import urllib.error, urllib.request

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

MACHINES = ["m1", "m2", "m3"]
b = lambda x: base64.urlsafe_b64encode(x).rstrip(b"=").decode()
j = lambda o: json.dumps(o, separators=(",", ":")).encode()


def load(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, value):
    with open(path + ".new", "w") as f:
        json.dump(value, f)
    os.replace(path + ".new", path)


def pem_key(key):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()).decode()


class Acme:
    def __init__(self, directory, ca, keyfile):
        self.context = ssl.create_default_context(cafile=ca)
        self.context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                                  urllib.request.HTTPSHandler(context=self.context))
        if not os.path.exists(keyfile):
            with open(keyfile, "w") as f:
                f.write(pem_key(ec.generate_private_key(ec.SECP256R1())))
        with open(keyfile, "rb") as f:
            self.key = serialization.load_pem_private_key(f.read(), None)
        n = self.key.public_key().public_numbers()
        self.jwk = {"crv": "P-256", "kty": "EC", "x": b(n.x.to_bytes(32, "big")), "y": b(n.y.to_bytes(32, "big"))}
        self.kid = self.nonce = None
        self.dir = json.loads(self.raw("GET", directory)[2])
        _, h, _ = self.post(self.dir["newAccount"], {"termsOfServiceAgreed": True})
        self.kid = h["location"]

    def raw(self, method, url, body=None, headers={}):
        request = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            answer = self.opener.open(request, timeout=20)
        except urllib.error.HTTPError as e:
            answer = e
        return answer.status, {k.lower(): v for k, v in answer.headers.items()}, answer.read()

    def post(self, url, payload):
        for _ in range(10):
            if not self.nonce:
                self.nonce = self.raw("HEAD", self.dir["newNonce"])[1]["replay-nonce"]
            protected = {"alg": "ES256", "nonce": self.nonce, "url": url}
            protected.update({"kid": self.kid} if self.kid else {"jwk": self.jwk})
            p, q = b(j(protected)), "" if payload is None else b(j(payload))
            r, s = decode_dss_signature(self.key.sign(f"{p}.{q}".encode(), ec.ECDSA(hashes.SHA256())))
            body = j({"protected": p, "payload": q, "signature": b(r.to_bytes(32, "big") + s.to_bytes(32, "big"))})
            status, headers, reply = self.raw("POST", url, body, {"Content-Type": "application/jose+json"})
            self.nonce = headers.get("replay-nonce")
            if b"badNonce" in reply:
                continue
            try:
                reply = json.loads(reply)
            except ValueError:
                reply = reply.decode()
            return status, headers, reply
        raise RuntimeError("bad nonce ten times")

    def poll(self, url, until):
        for _ in range(100):
            status, _, o = self.post(url, None)
            if o.get("status") in until:
                return o
            time.sleep(0.2)
        raise RuntimeError("never " + str(until))


def orderer(root, fault, directory, ca, domains):
    """The leader's part: one pass every quarter second."""
    acme = Acme(directory, ca, os.path.join(root, "account.pem"))
    state_of = lambda d: os.path.join(root, f"state-{d}.json")
    resumed = os.path.exists(os.path.join(root, "killed"))
    while True:
        for d in domains:
            state = load(state_of(d), {})
            now = time.time()
            if "order" not in state:
                if "certificate" in state:
                    nb, na = state["not_before"], state["not_after"]
                    life = na - nb
                    if fault == "never-renews":
                        continue
                    if state.get("window_at") is None or now - state["window_at"] > 3600:
                        state["window_at"], state["pick"] = now, None
                        directory_now = json.loads(acme.raw("GET", directory)[2])
                        if "renewalInfo" in directory_now and fault != "ignores-ari":
                            s, _, reply = acme.raw("GET", directory_now["renewalInfo"] + "/" + state["certid"])
                            if s == 200:
                                w = json.loads(reply)["suggestedWindow"]
                                at = lambda t: datetime.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
                                state["pick"] = at(w["start"]) + 0.3 * (at(w["end"]) - at(w["start"]))
                        if not state["pick"]:
                            state["pick"] = nb + life * (0.95 if fault == "late-without-ari" else 0.53)
                        save(state_of(d), state)
                    if fault == "renews-late":
                        state["pick"] = na + 3
                    if now < state["pick"]:
                        continue
                wanted = {"identifiers": [{"type": "dns", "value": d}]}
                if state.get("certid") and fault != "no-replaces":
                    wanted["replaces"] = state["certid"]
                status, headers, o = acme.post(acme.dir["newOrder"], wanted)
                if status >= 300:
                    wanted.pop("replaces", None)
                    status, headers, o = acme.post(acme.dir["newOrder"], wanted)
                state["order"] = headers["location"]
                state["key"] = pem_key(ec.generate_private_key(ec.SECP256R1()))
                save(state_of(d), state)
                continue
            if fault == "loses-the-order" and resumed:
                continue
            status, _, o = acme.post(state["order"], None)
            if status >= 300 or o.get("status") == "invalid":
                state.pop("order")
                save(state_of(d), state)
                continue
            if o["status"] == "pending":
                for authz in o["authorizations"]:
                    z = acme.post(authz, None)[2]
                    if z["status"] == "pending":
                        acme.post(next(c for c in z["challenges"] if c["type"] == "http-01")["url"], {})
                o = acme.poll(state["order"], ("ready", "valid", "invalid"))
            if o["status"] == "ready":
                key = serialization.load_pem_private_key(state["key"].encode(), None)
                csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).add_extension(
                    x509.SubjectAlternativeName([x509.DNSName(d)]), False).sign(key, hashes.SHA256())
                try:
                    acme.post(o["finalize"], {"csr": b(csr.public_bytes(serialization.Encoding.DER))})
                except Exception as e:
                    print("finalize", type(e).__name__, flush=True)
                    continue
            o = acme.poll(state["order"], ("valid", "invalid", "ready"))
            if o["status"] != "valid":
                continue
            chain = acme.post(o["certificate"], None)[2]
            c = x509.load_pem_x509_certificate(chain.encode())
            aki = c.extensions.get_extension_for_class(x509.AuthorityKeyIdentifier).value.key_identifier
            n = c.serial_number
            state = {"certificate": chain, "key": state["key"], "serial": n,
                     "certid": b(aki) + "." + b(n.to_bytes(n.bit_length() // 8 + 1, "big")),
                     "not_before": c.not_valid_before_utc.timestamp(), "not_after": c.not_valid_after_utc.timestamp()}
            save(state_of(d), state)
            print("issued", d, format(n, "x"), flush=True)
            if fault == "logs-a-key":
                print("debug: order finished, key", state["key"].replace("\n", "\\n"), flush=True)
        time.sleep(0.25)


def self_signed(root, domain):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, domain)])
    c = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
         .serial_number(1).not_valid_before(now - datetime.timedelta(hours=1))
         .not_valid_after(now + datetime.timedelta(hours=1))
         .add_extension(x509.SubjectAlternativeName([x509.DNSName(domain)]), False).sign(key, hashes.SHA256()))
    path = os.path.join(root, f"self-{domain}.pem")
    with open(path, "w") as f:
        f.write(c.public_bytes(serialization.Encoding.PEM).decode() + pem_key(key))
    return path


def run(root, fault, base_port, directory, ca, domains):
    os.makedirs(root, exist_ok=True)
    save(os.path.join(root, "cluster.json"), {"leader": "m1", "off": {}, "back": {}})
    tables = {m: {} for m in MACHINES}  # domain -> (serial, context)
    broken = {d: self_signed(root, d) for d in domains}
    began = time.time()

    def mode(machine):
        """A machine's port just now: "open", "closed" (refused) or "silent" (a new connection gets nothing)."""
        cluster = load(os.path.join(root, "cluster.json"), {})
        if machine in cluster.get("off", {}):
            return "silent" if fault in ("silent-while-off", "refused-late") else "closed"
        back = cluster.get("back", {}).get(machine)
        since = time.time() - back if back else 100.0
        if fault == "silent-while-off" and since < -0.2:
            return "silent"
        if fault == "refused-late" and since < 0.5:
            return "closed" if since > -0.2 else "silent"
        if fault == "refused-after-return" and 0.5 < since < 1.5:
            return "closed"
        if fault == "silent-after-return" and 0.5 < since < 6.5:
            return "silent"
        return "open"

    def serve(machine, port):
        def pick(sock, name, _):
            back = load(os.path.join(root, "cluster.json"), {}).get("back", {}).get(machine)
            late = fault == "fails-after-return" and back and 0.5 < time.time() - back < 1.5
            if late or (fault == "breaks-a-handshake" and machine == "m2" and 40 < time.time() - began < 41):
                c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                c.load_cert_chain(broken[name])
                sock.context = c
            elif name in tables[machine]:
                sock.context = tables[machine][name][1]

        def handshake(connection, accepted):
            back = load(os.path.join(root, "cluster.json"), {}).get("back", {}).get(machine)
            if back and back - 0.9 < accepted < back - 0.2:  # begun before the daemon is back
                if fault == "drops-over-return":
                    time.sleep(max(0, back + 0.3 - time.time()))
                    connection.close()
                    return
                if fault == "hangs-over-return":
                    time.sleep(6)
                    connection.close()
                    return
            c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            c.sni_callback = pick
            try:
                connection.settimeout(3)
                with c.wrap_socket(connection, server_side=True) as tls:
                    tls.recv(1)
            except OSError:
                pass

        def answer(connection):
            threading.Thread(target=handshake, args=(connection, time.time()), daemon=True).start()

        listener, filler, now_is = None, None, "closed"
        while True:
            want = mode(machine)
            if want != now_is:
                if filler:
                    filler.close()
                    filler = None
                if want == "closed":
                    if listener:
                        listener.close()
                        listener = None
                else:
                    if not listener:
                        listener = socket.create_server(("127.0.0.1", port), backlog=128)
                        listener.settimeout(0.05)
                    if want == "silent":
                        # Take what waits, then fill a queue of one with a connection of our own.
                        while True:
                            try:
                                answer(listener.accept()[0])
                            except OSError:
                                break
                        listener.listen(0)
                        try:
                            filler = socket.create_connection(("127.0.0.1", port), timeout=0.5)
                        except OSError:
                            pass
                    else:
                        listener.listen(128)
                now_is = want
            if want != "open":
                time.sleep(0.05)
                continue
            try:
                connection = listener.accept()[0]
            except OSError:
                continue
            answer(connection)

    for i, m in enumerate(MACHINES):
        threading.Thread(target=serve, args=(m, base_port + i), daemon=True).start()

    child = None
    while True:
        cluster = load(os.path.join(root, "cluster.json"), {})
        if child is None or child.poll() is not None:
            if child is not None:
                time.sleep(1.5)  # an election
                names = [m for m in MACHINES if m != cluster["leader"] and m not in cluster["off"]]
                cluster["leader"] = names[0]
                save(os.path.join(root, "cluster.json"), cluster)
            child = subprocess.Popen([sys.executable, __file__, "orderer", root, fault, directory, ca, *domains])
            save(os.path.join(root, "leader.pid"), child.pid)
        for m in MACHINES:
            if m in cluster["off"]:
                continue
            for d in domains:
                state = load(os.path.join(root, f"state-{d}.json"), {})
                if "certificate" not in state or tables[m].get(d, (None,))[0] == state["serial"]:
                    continue
                back = cluster["back"].get(m)
                if fault == "stale-after-return" and back and time.time() < back + 14:
                    continue
                path = os.path.join(root, f"{m}-{d}.pem")
                with open(path, "w") as f:
                    f.write(state["certificate"] + state["key"])
                c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                c.load_cert_chain(path)
                tables[m][d] = (state["serial"], c)
        time.sleep(0.2)


def ctl(root, what, machine=None):
    path = os.path.join(root, "cluster.json")
    cluster = load(path, {"leader": "", "off": {}, "back": {}})
    if what == "leader":
        print(cluster["leader"])
    elif what == "kill-leader":
        open(os.path.join(root, "killed"), "w").close()
        os.kill(load(os.path.join(root, "leader.pid")), signal.SIGKILL)
    elif what == "off":
        cluster["off"][machine] = time.time()
        save(path, cluster)
        time.sleep(0.5)
    elif what == "on":
        cluster["off"].pop(machine, None)
        cluster["back"][machine] = time.time() + 1  # its daemon takes a second
        save(path, cluster)
    elif what == "daemon-back":
        when = cluster["back"].get(machine, time.time())
        time.sleep(max(0, when - time.time()))
        print(when)


if __name__ == "__main__":
    mode, root = sys.argv[1], sys.argv[2]
    if mode == "orderer":
        orderer(root, sys.argv[3], sys.argv[4], sys.argv[5], sys.argv[6:])
    elif mode == "ctl":
        ctl(root, *sys.argv[3:])
    else:
        import argparse
        ap = argparse.ArgumentParser()
        ap.add_argument("--fault", default="none")
        ap.add_argument("--base-port", type=int, required=True)
        ap.add_argument("--directory", required=True)
        ap.add_argument("--ca", required=True)
        ap.add_argument("--domain", action="append", required=True)
        x = ap.parse_args(sys.argv[3:])
        run(root, x.fault, x.base_port, x.directory, x.ca, x.domain)
