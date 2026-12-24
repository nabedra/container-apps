#!/usr/bin/env python3
# 1.2.6 copy of scripts/live/vcert.py: `cert_list` is the uploaded certificates.
"""VCERT-002 followed by VCERT-003: the live check of 1.2.1 stored certificates.

  python3 scripts/live/vcert.py NCA_BIN OUTDIR [--bootstrap-only]

NCA_BIN is the Linux `nca` binary installed on three Docker machines (scripts/live/vcert.sh, built on
scripts/live/lib.sh): m1 (`nca setup`: controller and ingress), m2 (worker, ingress), m3 (worker, no
ingress). OUTDIR gets `results.json` (one entry per observation: record, name, expected, observed,
verdict), `transcript.txt` (commands and answers), `vcert003-requests.log` (every request of the load)
and `pki.txt` (names, expiry and SHA-256 of each generated leaf). No private key, password or API key
is written to OUTDIR. Exit status: 0 when no observation failed, 1 otherwise, 2 when the machines did
not come up.

--bootstrap-only brings up the machines, deploys the six routes, probes handshakes and plain HTTP and
runs the load generator (15 s through both ingress machines) without any `nca cert` call.

Observations are independent: an exception or a failed answer is one failed observation, never the
end of the run. The cluster is always torn down at the end (only the prefix's own containers, volumes
and network).
"""

import argparse
import base64
import datetime
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.240")
PREFIX = os.environ.get("LIVE_PREFIX", "nca-vcert")
IPS = {"m1": f"{SUBNET}.11", "m2": f"{SUBNET}.12", "m3": f"{SUBNET}.13"}
INGRESS = ("m1", "m2")  # m1 voter, m2 worker
DOMAIN = "vcert.test"
APP = "vcertweb"
BODY_PREFIX = "web-"

# (key, domain, https): the six routes of VCERT-002
ROUTE_DEFS = [
    ("exact", f"exact.{DOMAIN}", True),
    ("covered", f"app.{DOMAIN}", True),
    ("twolabel", f"deep.sub.{DOMAIN}", True),
    ("uncovered", "uncovered.other.test", True),
    ("internal", f"internal.{DOMAIN}", "internal"),
    ("plain", f"plain.{DOMAIN}", False),
]
HOST = {k: d for k, d, _ in ROUTE_DEFS}
TLS_KEYS = ["exact", "covered", "twolabel", "uncovered", "internal"]


# ── transcript, results, redaction ────────────────────────────────────────────────────────────

class Out:
    def __init__(self, outdir, work):
        self.outdir, self.work = outdir, work
        self.results = []
        self.secrets = set()
        self.t = open(os.path.join(outdir, "transcript.txt"), "w", buffering=1)
        self.lock = threading.Lock()

    def redact(self, text):
        for s in self.secrets:
            if s:
                text = text.replace(s, "[redacted]")
        text = re.sub(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----", "[redacted key]", text, flags=re.S)
        return re.sub(r'("password"\s*:\s*)"[^"]*"', r'\1"[redacted]"', text)

    def say(self, text):
        with self.lock:
            self.t.write(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S.%f')[:-3]} {self.redact(str(text))}\n")

    def obs(self, record, name, expected, observed, verdict):
        assert verdict in ("pass", "fail", "info")
        self.results.append({"record": record, "name": name, "expected": expected, "observed": observed, "verdict": verdict})
        self.say(f"OBS {verdict.upper():4} {record} {name}: expected {expected} | observed {observed}")

    def check(self, record, name, fn):
        """fn() returns (expected, observed, ok); an exception is a failed observation."""
        try:
            expected, observed, ok = fn()
            self.obs(record, name, expected, observed, "pass" if ok else "fail")
        except Exception as e:  # noqa: BLE001 - one observation never stops the others
            self.say(traceback.format_exc())
            self.obs(record, name, "(observation completes)", f"{type(e).__name__}: {e}", "fail")


# ── PKI (cryptography): private root, intermediate and leaves ─────────────────────────────────────

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "NCA vcert test"), x509.NameAttribute(NameOID.COMMON_NAME, cn)])


class Pki:
    def __init__(self, directory):
        self.dir = directory
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self.now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
        self.root_key = ec.generate_private_key(ec.SECP256R1())
        self.root = self._ca("vcert test root", self.root_key, self.root_key, None, 3650)
        self.mid_key = ec.generate_private_key(ec.SECP256R1())
        self.mid = self._ca("vcert test intermediate", self.mid_key, self.root_key, self.root, 3600)
        self.chain_path = os.path.join(directory, "chain.crt")
        with open(self.chain_path, "wb") as f:
            f.write(self.mid.public_bytes(serialization.Encoding.PEM) + self.root.public_bytes(serialization.Encoding.PEM))
        self.leaves = {}

    def _ca(self, cn, key, issuer_key, issuer_cert, days):
        b = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(issuer_cert.subject if issuer_cert else _name(cn))
             .public_key(key.public_key()).serial_number(x509.random_serial_number())
             .not_valid_before(self.now - datetime.timedelta(days=1)).not_valid_after(self.now + datetime.timedelta(days=days))
             .add_extension(x509.BasicConstraints(ca=True, path_length=None if issuer_cert is None else 0), critical=True)
             .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True))
        return b.sign(issuer_key, hashes.SHA256())

    def leaf(self, label, names, days):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (x509.CertificateBuilder().subject_name(_name(names[0])).issuer_name(self.mid.subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(self.now - datetime.timedelta(hours=1)).not_valid_after(self.now + datetime.timedelta(days=days))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(self.mid_key, hashes.SHA256()))
        der = cert.public_bytes(serialization.Encoding.DER)
        crt, keyp = os.path.join(self.dir, f"{label}.crt"), os.path.join(self.dir, f"{label}.key")
        with open(crt, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        fd = os.open(keyp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        fp = hashlib.sha256(der).hexdigest()
        c = {"label": label, "names": sorted(names), "days": days, "files": [crt, self.chain_path, keyp], "fp": fp, "id": fp[:12],
             "not_after": cert.not_valid_after_utc, "b64": [base64.b64encode(open(p, "rb").read()).decode() for p in (crt, self.chain_path, keyp)]}
        self.leaves[label] = c
        return c


def covers(name, domain):
    if name.startswith("*."):
        rest = name[2:]
        label, _, tail = domain.partition(".")
        return bool(label) and tail == rest
    return name == domain


def select(domain, certs):
    """The stored certificate for a domain: exact name before wildcard, later expiry, smaller id."""
    best = None
    for c in certs:
        names = [n for n in c["names"] if covers(n, domain)]
        if not names:
            continue
        key = (0 if domain in names else 1, -c["not_after"].timestamp(), c["id"])
        if best is None or key < best[0]:
            best = (key, c)
    return best[1] if best else None


# ── TLS and HTTP probes ───────────────────────────────────────────────────────────────────────

def _ctx():
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


def handshake(ip, sni, timeout=5.0):
    """One TLS handshake to ip:443 with SNI; the SHA-256 of the returned leaf DER (no verification)."""
    try:
        with socket.create_connection((ip, 443), timeout=timeout) as raw, _ctx().wrap_socket(raw, server_hostname=sni) as tls:
            return {"fp": hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest(), "err": None}
    except Exception as e:  # noqa: BLE001
        return {"fp": None, "err": f"{type(e).__name__}: {e}"[:160]}


def https_get(ip, sni, timeout=5.0):
    """GET / over a fresh TLS connection: (leaf sha256, status, body prefix, error)."""
    fp = status = body = err = None
    try:
        with socket.create_connection((ip, 443), timeout=timeout) as raw, _ctx().wrap_socket(raw, server_hostname=sni) as tls:
            fp = hashlib.sha256(tls.getpeercert(binary_form=True)).hexdigest()
            tls.sendall(f"GET / HTTP/1.1\r\nHost: {sni}\r\nConnection: close\r\n\r\n".encode())
            data = b""
            while len(data) < 65536:
                chunk = tls.recv(4096)
                if not chunk:
                    break
                data += chunk
            head, _, rest = data.partition(b"\r\n\r\n")
            status = int(head.split(b" ", 2)[1])
            body = rest[:60].decode("latin-1")
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"[:160]
    return fp, status, body, err


def http_get(ip, host, timeout=5.0):
    try:
        c = http.client.HTTPConnection(ip, 80, timeout=timeout)
        c.request("GET", "/", headers={"Host": host})
        r = c.getresponse()
        return r.status, r.read(60).decode("latin-1")
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"[:160]
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass


class Load:
    """RATE requests per second through each ingress machine, each on a fresh TLS connection, so every
    request shows the leaf it was served with. Every request is one record."""

    def __init__(self, ips, sni, rate=20):
        self.ips, self.sni, self.rate = ips, sni, rate
        self.records = []  # (t_start, t_end, ip, status, fp, error)
        self.lock = threading.Lock()
        self.stop_flag = threading.Event()
        self.threads = []
        self.t0 = self.t1 = None

    def _one(self, ip):
        t = time.time()
        fp, status, _, err = https_get(ip, self.sni)
        with self.lock:
            self.records.append((t, time.time(), ip, status, fp, err))

    def _drive(self, ip):
        step = 1.0 / self.rate
        with ThreadPoolExecutor(max_workers=24) as pool:
            nxt = time.monotonic()
            while not self.stop_flag.is_set():
                pool.submit(self._one, ip)
                nxt += step
                time.sleep(max(0.0, nxt - time.monotonic()))

    def start(self):
        self.t0 = time.time()
        for ip in self.ips:
            th = threading.Thread(target=self._drive, args=(ip,), daemon=True)
            th.start()
            self.threads.append(th)

    def stop(self):
        self.stop_flag.set()
        for th in self.threads:
            th.join(30)
        self.t1 = time.time()

    def failed(self, lo, hi):
        with self.lock:
            return sum(1 for r in self.records if lo <= r[0] <= hi and (r[3] != 200 or r[5]))

    def total(self, lo, hi):
        with self.lock:
            return sum(1 for r in self.records if lo <= r[0] <= hi)

    def first_leaf(self, ip, fp):
        with self.lock:
            ts = [r[1] for r in self.records if r[2] == ip and r[4] == fp]
        return min(ts) if ts else None

    def write(self, path):
        with self.lock, open(path, "w") as f:
            f.write("# t_start_utc  t_end_ms  ingress  status  leaf_sha256_12  latency_ms  error\n")
            for t, te, ip, st, fp, err in sorted(self.records):
                f.write(f"{datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime('%H:%M:%S.%f')[:-3]} {int(te * 1000)} {ip} "
                        f"{st} {fp[:12] if fp else '-'} {int((te - t) * 1000)} {err or '-'}\n")


# ── the cluster: CLI and admin API ────────────────────────────────────────────────────────────

class Cluster:
    def __init__(self, out, nca_bin):
        self.out, self.nca_bin = out, nca_bin
        with open(os.path.join(out.work, "api_key")) as f:
            self.key = f.read().strip()
        out.secrets.add(self.key)
        self.env = {**os.environ, "HOME": os.path.join(out.work, "home")}
        self.ctx = _ctx()
        self.endpoint = f"https://{IPS['m1']}:7400"

    def nca(self, *args, timeout=180):
        cmd = [self.nca_bin, "--context", "vcert", "--json", *args]
        t = time.time()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=self.env)
            rc, so, se = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            rc, so, se = 124, "", f"timed out after {timeout} s"
        shown = " ".join(os.path.basename(a) if os.path.isabs(a) else a for a in args)
        self.out.say(f"$ nca --json {shown}  -> rc {rc} in {time.time() - t:.2f} s")
        if so.strip():
            self.out.say("  stdout: " + so.strip()[:3000])
        if se.strip():
            self.out.say("  stderr: " + se.strip()[:1500])
        return rc, so, se

    def nca_json(self, *args, **kw):
        rc, so, se = self.nca(*args, **kw)
        try:
            return rc, json.loads(so) if so.strip() else None, se
        except ValueError:
            return rc, None, se

    def api(self, method, path, body=None, tries=1):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = uuid.uuid4().hex
        status, payload = None, None
        for i in range(tries):
            req = urllib.request.Request(self.endpoint + path, data=data, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, context=self.ctx, timeout=30) as r:
                    status, text = r.status, r.read().decode()
            except urllib.error.HTTPError as e:
                status, text = e.code, e.read().decode()
            except (urllib.error.URLError, OSError) as e:
                status, text = None, f"{type(e).__name__}: {e}"
            try:
                payload = json.loads(text) if text.strip() else None
            except ValueError:
                payload = text
            if status is not None and status < 500:
                break
            time.sleep(1)
        shown = json.dumps(payload)[:1500] if not isinstance(payload, str) else payload[:300]
        self.out.say(f"HTTP {method} {path.split('?')[0]}{'?' + path.split('?')[1] if '?' in path else ''} -> {status} {shown}")
        return status, payload

    def events(self, cursor=0):
        items, token = [], None
        while True:
            q = f"/v3/events?cursor={cursor}&limit=1000" + (f"&page_token={token}" if token else "")
            status, d = self.api("GET", q)
            if status != 200 or not isinstance(d, dict):
                raise RuntimeError(f"events: {status}")
            items += d.get("items", [])
            token = d.get("next_page_token")
            if not token:
                return items

    def event_head(self):
        ev = self.events(0)
        return max([e["id"] for e in ev], default=0)

    def container_state(self):
        rows = {}
        script = ("ids=$(docker ps -aq --filter label=nca.alloc); [ -z \"$ids\" ] || docker inspect --format "
                  "'{{.Id}} {{index .Config.Labels \"nca.alloc\"}} restarts={{.RestartCount}} started={{.State.StartedAt}} running={{.State.Running}}' $ids")
        for m, ip in IPS.items():
            p = subprocess.run(["docker", "exec", f"{PREFIX}-{m}", "sh", "-c", script], capture_output=True, text=True, timeout=60)
            rows[m] = sorted(l[:12] + l[64:] for l in p.stdout.splitlines() if l.strip())
        return rows

    def snapshot(self, app=APP):
        _, pods, _ = self.nca_json("app", "pods", app)
        items = pods.get("items", pods) if isinstance(pods, dict) else (pods or [])
        _, st, _ = self.nca_json("app", "status", app)
        return {
            "pods": sorted((p.get("id"), p.get("generation"), p.get("machine_id")) for p in items),
            "app": {k: (st or {}).get(k) for k in ("revision", "generation", "desired_pods", "ready_pods")},
            "containers": self.container_state(),
        }

    def cert_list(self):
        rc, d, _ = self.nca_json("cert", "list")
        if rc != 0 or d is None:
            raise RuntimeError(f"nca cert list failed (rc {rc})")
        items = d.get("items", []) if isinstance(d, dict) else d
        # (1.2.6) the list also holds the cluster's own automatic and internal certificates
        return [c for c in items if c.get("kind", "uploaded") == "uploaded"]

    def deploy(self, app_dict, name, wait="180s"):
        path = os.path.join(self.out.work, f"deploy-{name}.json")
        with open(path, "w") as f:
            json.dump({"resources": [{"kind": "app", "spec": app_dict}]}, f)
        return self.nca("deploy", "-f", path, "--wait", wait, timeout=300)


def app_spec(app_id, routes, scale):
    sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
    from nabedra_container_apps import App, Route

    return App(
        app_id, image="busybox:stable", port=8080, health="/", reserved_cpu=0.1, reserved_memory="64Mi", scale=scale,
        command=["sh", "-c", "mkdir -p /www && echo web-$(hostname) > /www/index.html && exec httpd -f -p 8080 -h /www"],
        routes=[Route(d, https=h) for d, h in routes],
    ).to_dict()


def wait_for(fn, timeout, every=1.0):
    end = time.monotonic() + timeout
    while True:
        v = fn()
        if v:
            return v
        if time.monotonic() >= end:
            return None
        time.sleep(every)


# ── the observations ──────────────────────────────────────────────────────────────────────────

class Check:
    def __init__(self, out, cl, pki, bootstrap_only):
        self.out, self.cl, self.pki, self.boot = out, cl, pki, bootstrap_only
        self.stored = []  # certificates the model holds: what the daemon acknowledged
        self.all_fps = set()
        self.cursor = 0

    # -- probing
    def probe(self, keys=TLS_KEYS):
        return {(m, k): handshake(IPS[m], HOST[k]) for m in INGRESS for k in keys}

    def expected_fp(self, key):
        c = select(HOST[key], self.stored) if key in ("exact", "covered", "twolabel", "uncovered") else None
        return c

    def converge(self, timeout=40):
        """Polls until every name with an expected stored leaf shows it on both ingress machines."""
        t0 = time.monotonic()
        want = {k: self.expected_fp(k) for k in TLS_KEYS if self.expected_fp(k)}

        def done():
            return all(handshake(IPS[m], HOST[k])["fp"] == c["fp"] for m in INGRESS for k, c in want.items())

        ok = wait_for(done, timeout, 0.5)
        return time.monotonic() - t0 if ok else None

    @staticmethod
    def compare(observed, expected, stored_fps):
        """The checker: mismatches between observed handshakes and expected leaf fingerprints.
        observed/expected: {(machine, key): fp or None}; expected None means "no stored leaf"."""
        bad = []
        for k, want in expected.items():
            got = observed.get(k)
            if want is None:
                if got in stored_fps:
                    bad.append((k, "stored leaf served", got))
            elif got != want:
                bad.append((k, want, got))
        return bad

    def label(self, fp):
        for c in self.pki.leaves.values():
            if c["fp"] == fp:
                return c["label"]
        return "other" if fp else None

    def observe_serving(self, step, record="VCERT-002"):
        """TLS handshakes with each name as SNI to each ingress machine against the model, plain HTTP, routes."""
        conv = self.converge()
        self.out.say(f"[{step}] expected leaves seen on both ingress machines after "
                     + (f"{conv:.1f} s" if conv is not None else "(not within 40 s)"))
        time.sleep(1.5)
        stored_fps = {c["fp"] for c in self.pki.leaves.values()}  # any generated leaf, added or not
        first = self.probe()
        second = self.probe()  # a second sample: "never" is a property of every handshake
        observed = {}
        for (m, k), r in first.items():
            observed[(m, k)] = r["fp"]
        for m in INGRESS:
            for k in TLS_KEYS:
                r1, r2 = first[(m, k)], second[(m, k)]
                c = self.expected_fp(k)
                if c is not None:
                    exp = f"leaf sha256 {c['fp'][:16]} ({c['label']})"
                    ok = r1["fp"] == c["fp"] and r2["fp"] == c["fp"]
                else:
                    exp = "a leaf that is no stored certificate's (or a failed handshake)"
                    ok = r1["fp"] not in stored_fps and r2["fp"] not in stored_fps
                got = " / ".join(f"{(r['fp'] or '-')[:16]} ({self.label(r['fp']) or r['err']})" for r in (r1, r2))
                self.out.obs(record, f"{step}: {HOST[k]} SNI at {m}", exp, got, "pass" if ok else "fail")
            for ip_m in (m,):
                st, body = http_get(IPS[ip_m], HOST["plain"])
                ok = st == 200 and body.startswith(BODY_PREFIX)
                self.out.obs(record, f"{step}: {HOST['plain']} plain HTTP at {ip_m}", "200 and the workload's body, as before",
                             f"{st} {body[:30]!r}", "pass" if ok else "fail")
        # the observed handshakes against the expected, through the checker
        expected = {(m, k): (self.expected_fp(k)["fp"] if self.expected_fp(k) else None) for m in INGRESS for k in TLS_KEYS}
        mism = self.compare(observed, expected, stored_fps)
        self.out.obs(record, f"{step}: checker over all handshakes", "no mismatch", f"{len(mism)} mismatches {mism[:3]}" if mism else "no mismatch",
                     "pass" if not mism else "fail")
        return observed

    def observe_routes(self, step, observed, record="VCERT-002"):
        def fn():
            listed = {c["id"]: sorted(c.get("routes", [])) for c in self.cl.cert_list()}
            seen = {}
            for k in ("exact", "covered", "twolabel", "uncovered"):
                fps = {observed[(m, k)] for m in INGRESS}
                if len(fps) != 1:
                    seen.setdefault("__disagree__", []).append(HOST[k] + "/")
                    continue
                fp = next(iter(fps))
                if fp:
                    seen.setdefault(fp[:12], []).append(HOST[k] + "/")
            want = {i: sorted(seen.get(i, [])) for i in listed}
            ok = listed == want and "__disagree__" not in seen
            return f"routes in nca cert list = routes observed per leaf: {want}", f"listed {listed}" + (
                f"; ingress machines disagree on {seen['__disagree__']}" if "__disagree__" in seen else ""), ok

        self.out.check(record, f"{step}: routes in nca cert list equal the observed handshakes", fn)

    def observe_unchanged(self, step, before, after, ev_before, record="VCERT-002"):
        def fn():
            new = [e for e in self.cl.events(ev_before) if e["id"] > ev_before]
            bad = [e["type"] for e in new if e["type"].split(".")[0] in ("deployment", "app", "pod")]
            same = before == after
            return ("same pod IDs, restart counts, containers and app revision; no deploy, app or pod event",
                    ("identical" if same else f"changed: {json.dumps(before)[:500]} -> {json.dumps(after)[:500]}") + f"; events {[e['type'] for e in new]}",
                    same and not bad)

        self.out.check(record, f"{step}: pods unchanged and no deploy", fn)

    # -- adding
    def add(self, step, c, record):
        """`nca cert add` of the certificate; returns the answer or None. The model learns it on success."""
        t = time.time()
        rc, d, se = self.cl.nca_json("cert", "add", *c["files"])
        ans = time.time()
        ok = rc == 0 and isinstance(d, dict) and d.get("id") == c["id"]
        self.out.obs(record, f"{step}: nca cert add {c['label']}", f"answer with id {c['id']} (covers {c['names']})",
                     f"rc {rc}, id {d.get('id') if isinstance(d, dict) else None}, replaced {d.get('replaced') if isinstance(d, dict) else None}, routes {d.get('routes') if isinstance(d, dict) else None}"
                     + ("" if rc == 0 else f", stderr {se.strip()[:200]}"), "pass" if ok else "fail")
        if isinstance(d, dict) and d.get("id"):
            for old in d.get("replaced") or []:
                self.stored = [s for s in self.stored if s["id"] != old]
            if c not in self.stored:
                self.stored.append(c)
        return d, t, ans

    def step_add(self, step, c):
        ev = self.cl.event_head()
        before = self.cl.snapshot()
        self.add(step, c, "VCERT-002")
        obs = self.observe_serving(step)
        after = self.cl.snapshot()
        self.observe_unchanged(step, before, after, ev)
        self.observe_routes(step, obs)

    # -- VCERT-002
    def vcert002(self):
        r = "VCERT-002"
        w = self.pki.leaf("wildcard", [f"*.{DOMAIN}", DOMAIN], 365)
        e = self.pki.leaf("exact", [HOST["exact"]], 200)  # expires before the wildcard
        q = self.pki.leaf("later", [HOST["covered"], f"q-only.{DOMAIN}"], 330)
        p = self.pki.leaf("earlier", [HOST["covered"], f"p-only.{DOMAIN}"], 300)  # same shared name, earlier expiry
        self.certs = {"w": w, "e": e, "q": q, "p": p}
        self.step_add("add wildcard", w)
        self.step_add("add exact-name (earlier expiry than the wildcard)", e)
        self.step_add("add Q (later expiry, shares app.vcert.test)", q)
        self.step_add("add P (earlier expiry, shares app.vcert.test, added after Q)", p)

        # control: the checker must report a mismatch for a wrong expected fingerprint
        def control():
            obs = {(m, "exact"): handshake(IPS[m], HOST["exact"])["fp"] for m in INGRESS}
            right = self.expected_fp("exact")["fp"]
            wrong = hashlib.sha256(b"not the leaf").hexdigest()
            ok_right = self.compare(obs, {k: right for k in obs}, set()) == []
            mism = self.compare(obs, {k: wrong for k in obs}, set())
            return ("no mismatch for the true fingerprint, a mismatch for a wrong one",
                    f"true: {'no mismatch' if ok_right else 'mismatch'}; wrong: {len(mism)} mismatches", ok_right and len(mism) == len(obs))

        self.out.check(r, "control: wrong expected fingerprint is reported as a mismatch", control)

    # -- VCERT-003
    def vcert003(self):
        r = "VCERT-003"
        q, p = self.certs["q"], self.certs["p"]
        q2 = self.pki.leaf("later-renewed", q["names"], 360)  # the renewal of Q: the same names, a new leaf, a later expiry
        w2 = self.pki.leaf("wildcard-two", [f"*.{DOMAIN}"], 180)  # covers the exact name, a different name set from the wildcard
        u = self.pki.leaf("unrelated", [HOST["uncovered"]], 250)
        load = Load([IPS[m] for m in INGRESS], HOST["covered"])
        load.start()
        t0 = time.time()
        self.out.say("load started: 20 requests per second through each ingress machine to " + HOST["covered"])

        def at(sec):
            time.sleep(max(0.0, t0 + sec - time.time()))

        at(25)
        d, t_req, t_ans = self.add("renewal of Q under load", q2, r)
        self.out.say(f"renewal answer at +{t_ans - t0:.1f} s")
        at(58)
        ctl_req = time.time()
        rc, _, _ = self.cl.deploy(app_spec("vcertctl", [(f"ctl.{DOMAIN}", False)], 1), "ctl", "120s")
        ctl_ans = time.time()
        self.out.say(f"control (deploy of an unrelated route) rc {rc}, answer at +{ctl_ans - t0:.1f} s")
        time.sleep(max(0.0, ctl_ans + 20 - time.time(), t0 + 85 - time.time()))
        load.stop()
        load.write(os.path.join(self.out.outdir, "vcert003-requests.log"))

        def rate():
            dur = load.t1 - load.t0
            per = {m: sum(1 for x in load.records if x[2] == IPS[m]) for m in INGRESS}
            ok = dur >= 60 and all(n / dur >= 19.0 for n in per.values())
            return ("a load of at least 60 s at 20 requests per second through each ingress machine",
                    f"{dur:.1f} s; requests per ingress {per}; {sum(per.values()) / dur:.1f} per second in all", ok)

        self.out.check(r, "load: duration and rate", rate)

        def renewal_leaf():
            res = []
            ok = isinstance(d, dict)
            for m in INGRESS:
                tf = load.first_leaf(IPS[m], q2["fp"])
                lag = None if tf is None else tf - t_ans
                res.append(f"{m}: " + ("never" if tf is None else f"{lag:+.2f} s after the add answer"))
                ok = ok and tf is not None and lag <= 10.0
            return "each ingress machine first returns the new leaf at most 10 s after the add answer", "; ".join(res), ok

        self.out.check(r, "renewal: each ingress returns the new leaf within 10 s", renewal_leaf)

        def replaced():
            listed = [c["id"] for c in self.cl.cert_list()]
            rep = d.get("replaced") if isinstance(d, dict) else None
            ok = rep is not None and q["id"] in rep and q["id"] not in listed and q2["id"] in listed
            return f"replaced lists {q['id']}; nca cert list no longer holds it", f"replaced {rep}; list {listed}", ok

        self.out.check(r, "renewal: replaced and list", replaced)

        def failures():
            lo_r, hi_r = t_ans - 15, t_ans + 15
            lo_c, hi_c = ctl_ans - 15, ctl_ans + 15
            fr, fc = load.failed(lo_r, hi_r), load.failed(lo_c, hi_c)
            nr, nc = load.total(lo_r, hi_r), load.total(lo_c, hi_c)
            self.out.say(f"failed requests: whole run {load.failed(0, 1e12)} of {len(load.records)}")
            return ("failed requests in the 30 s around the renewal <= those in the 30 s around the control",
                    f"renewal window {fr} of {nr}; control window {fc} of {nc}; control deploy rc {rc}", fr <= fc and rc == 0)

        self.out.check(r, "renewal vs control: failed requests in the 30 s windows", failures)

        # a specific certificate survives a covering wildcard
        e = self.certs["e"]
        ev_w2 = self.cl.event_head()
        d2, _, _ = self.add("add a covering wildcard (different name set)", w2, r)
        self.converge()

        def survive():
            listed = [c["id"] for c in self.cl.cert_list()]
            fps = [handshake(IPS[m], HOST["exact"])["fp"] for m in INGRESS]
            ok = e["id"] in listed and all(f == e["fp"] for f in fps) and e["id"] not in ((d2 or {}).get("replaced") or [])
            return (f"specific certificate {e['id']} still stored and served for {HOST['exact']}",
                    f"listed {e['id'] in listed}; replaced {(d2 or {}).get('replaced')}; served {[(f or '-')[:12] for f in fps]}", ok)

        self.out.check(r, "specific certificate survives a covering wildcard", survive)

        # identical files again: 200, the same ID, no new event
        ev = self.cl.event_head()
        status, body = self.cl.api("POST", "/v3/certificates", {"files": w2["b64"]})
        ev_after = self.cl.events(ev)
        new = [x["type"] for x in ev_after if x["id"] > ev]

        def again():
            ok = status == 200 and isinstance(body, dict) and body.get("id") == w2["id"] and not new
            return ("200, the same ID, no new event",
                    f"status {status}, id {body.get('id') if isinstance(body, dict) else body}, new events {new}", ok)

        self.out.check(r, "identical re-add", again)
        rc2, d3, _ = self.cl.nca_json("cert", "add", *w2["files"])
        self.out.obs(r, "identical re-add through the CLI", f"id {w2['id']}", f"rc {rc2}, id {d3.get('id') if isinstance(d3, dict) else None}",
                     "info")

        # removal of the only covering certificate
        self.add("add the unrelated specific certificate", u, r)
        want_routes = [HOST["uncovered"] + "/"]

        def served_u():
            return all(handshake(IPS[m], HOST["uncovered"])["fp"] == u["fp"] for m in INGRESS)

        wait_for(served_u, 40, 0.5)
        st, ans = self.cl.api("DELETE", f"/v3/certificates/{u['id']}")

        def refused():
            err = ans.get("error", ans) if isinstance(ans, dict) else {}
            details = err.get("details") or (ans.get("details") if isinstance(ans, dict) else None) or {}
            routes = details.get("routes")
            ok = st == 409 and err.get("code") == "conflict" and sorted(routes or []) == sorted(want_routes)
            return f"409 conflict with details.routes {want_routes}", f"{st} {err.get('code')} details.routes {routes}", ok

        self.out.check(r, "removal of the only covering certificate is refused", refused)

        def still():
            fps = [handshake(IPS[m], HOST["uncovered"])["fp"] for m in INGRESS]
            ids = [c["id"] for c in self.cl.cert_list()]
            ok = all(f == u["fp"] for f in fps) and u["id"] in ids
            return "the certificate is still stored and served by both ingress machines", f"served {[(f or '-')[:12] for f in fps]}; stored {u['id'] in ids}", ok

        self.out.check(r, "refused removal leaves the certificate served", still)
        rc3, _, se3 = self.cl.nca("cert", "remove", u["id"])
        self.out.obs(r, "refused removal through the CLI", "a nonzero exit naming the conflict", f"rc {rc3}, {se3.strip()[:160]}",
                     "info")
        st, ans = self.cl.api("DELETE", f"/v3/certificates/{u['id']}?force=true")
        self.out.check(r, "forced removal", lambda: ('200 {"removed": true}', f"{st} {ans}", st == 200 and ans == {"removed": True}))
        st, ans = self.cl.api("DELETE", f"/v3/certificates/{u['id']}")
        self.out.check(r, "second removal", lambda: ('200 {"removed": false}', f"{st} {ans}", st == 200 and ans == {"removed": False}))


# ── bootstrap-only: everything but the nca cert calls ─────────────────────────────────────────────

def bootstrap_checks(ck):
    r = "BOOTSTRAP"
    out, cl = ck.out, ck.cl

    def pki():
        ids = {l: c["id"] for l, c in ck.pki.leaves.items()}
        sel = select(HOST["covered"], [ck.certs[k] for k in ("w", "e", "q", "p")])
        ok = len(set(ids.values())) == len(ids) == 4 and sel["label"] == "later" and select(HOST["twolabel"], list(ck.certs.values())) is None \
            and select(HOST["exact"], list(ck.certs.values()))["label"] == "exact"
        return "four distinct leaves; the model selects later for app, exact for exact, none for the two-label name", f"{ids}", ok

    out.check(r, "PKI and selection model", pki)
    base = ck.probe()
    for m in INGRESS:
        for k in TLS_KEYS:
            x = base[(m, k)]
            out.obs(r, f"handshake {HOST[k]} at {m} (no stored certificate yet)", "any answer; recorded",
                    f"{(x['fp'] or '-')[:16]} ({x['err'] or ck.label(x['fp'])})", "info")
        st, body = http_get(IPS[m], HOST["plain"])
        out.obs(r, f"plain HTTP {HOST['plain']} at {m}", "200 and the workload's body", f"{st} {body[:30]!r}", "pass" if st == 200 and body.startswith(BODY_PREFIX) else "fail")
    s1 = cl.snapshot()
    s2 = cl.snapshot()
    out.obs(r, "pod snapshot repeatable", "two snapshots equal, 2 pods", f"equal {s1 == s2}, pods {len(s1['pods'])}", "pass" if s1 == s2 and len(s1["pods"]) == 2 else "fail")
    out.check(r, "event head readable", lambda: ("an event ID", str(cl.event_head()), True))
    out.check(r, "control: the checker reports a wrong expected fingerprint",
              lambda: ("one mismatch", str(Check.compare({("m1", "exact"): "aa"}, {("m1", "exact"): "bb"}, set())), len(Check.compare({("m1", "exact"): "aa"}, {("m1", "exact"): "bb"}, set())) == 1))
    # the load generator, through the internal-CA route (a leaf the proxy makes itself)
    load = Load([IPS[m] for m in INGRESS], HOST["internal"])
    load.start()
    time.sleep(15)
    load.stop()
    load.write(os.path.join(out.outdir, "bootstrap-requests.log"))
    dur = load.t1 - load.t0
    per = {m: sum(1 for x in load.records if x[2] == IPS[m]) for m in INGRESS}
    ok200 = sum(1 for x in load.records if x[3] == 200)
    out.obs(r, "load generator through both ingress machines", "20 requests per second per ingress machine; answers 200 with a leaf",
            f"{dur:.1f} s, per ingress {per}, {ok200} of {len(load.records)} answered 200, {len({x[4] for x in load.records if x[4]})} distinct leaf(s)",
            "pass" if all(n / dur >= 19 for n in per.values()) and ok200 > 0 else "fail")
    out.obs(r, "failed requests in the window (info)", "counted", str(load.failed(0, 1e12)), "info")


# ── main ──────────────────────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("nca_bin")
    ap.add_argument("outdir")
    ap.add_argument("--bootstrap-only", "--dry-run", dest="boot", action="store_true")
    a = ap.parse_args()
    nca_bin = os.path.abspath(a.nca_bin)
    outdir = os.path.abspath(a.outdir)
    os.makedirs(outdir, exist_ok=True)
    work = tempfile.mkdtemp(prefix="vcert-work-")
    os.chmod(work, 0o700)
    out = Out(outdir, work)
    started = time.time()
    up = None
    code = 0
    try:
        out.say(f"vcert: nca {nca_bin} ({'bootstrap only' if a.boot else 'full'}), prefix {PREFIX}, subnet {SUBNET}.0/24, work {work}")
        pki = Pki(os.path.join(work, "pki"))
        up = subprocess.run(["bash", os.path.join(HERE, "vcert.sh"), "up", nca_bin, work], capture_output=True, text=True)
        out.say(f"vcert.sh up -> rc {up.returncode} after {time.time() - started:.0f} s {up.stdout[-500:]} {up.stderr[-800:]}")
        if up.returncode != 0:
            out.obs("SETUP", "three machines up and enrolled", "m1 setup, m2 worker --ingress, m3 worker", f"vcert.sh up rc {up.returncode}: {up.stderr.strip()[-300:]}", "fail")
            code = 2
            return
        cl = Cluster(out, nca_bin)
        ck = Check(out, cl, pki, a.boot)

        def setup():
            routes = [(d, h) for _, d, h in ROUTE_DEFS]
            rc, _, _ = cl.deploy(app_spec(APP, routes, 2), "web", "240s")
            ready = wait_for(lambda: all(http_get(IPS[m], HOST["plain"])[0] == 200 for m in INGRESS), 120, 2)
            return "the six routes deployed, the plain-HTTP route answering through both ingress machines", f"deploy rc {rc}; plain route answering: {bool(ready)}", rc == 0 and bool(ready)

        out.check("SETUP", "deploy the six routes", setup)
        out.check("SETUP", "ingress machines", lambda: ("m1 and m2 ingress, m3 not", str(
            [(m.get("address"), m.get("role"), m.get("ingress")) for m in (cl.nca_json("machines")[1] or {}).get("items", [])]),
            sorted((m.get("address", "").split(":")[0], bool(m.get("ingress"))) for m in (cl.nca_json("machines")[1] or {}).get("items", []))
            == sorted([(IPS["m1"], True), (IPS["m2"], True), (IPS["m3"], False)])))
        if a.boot:
            ck.certs = {}
            for label, key, names, days in (("w", "wildcard", [f"*.{DOMAIN}", DOMAIN], 365), ("e", "exact", [HOST["exact"]], 200),
                                            ("q", "later", [HOST["covered"], f"q-only.{DOMAIN}"], 330), ("p", "earlier", [HOST["covered"], f"p-only.{DOMAIN}"], 300)):
                ck.certs[label] = pki.leaf(key, names, days)
            bootstrap_checks(ck)
        else:
            ck.vcert002()
            ck.vcert003()
        with open(os.path.join(outdir, "pki.txt"), "w") as f:
            for c in pki.leaves.values():
                f.write(f"{c['label']:16} id {c['id']} sha256 {c['fp']} expires {c['not_after'].isoformat()} names {c['names']}\n")
    except Exception:  # noqa: BLE001
        out.say(traceback.format_exc())
        out.obs("SETUP", "the check runs to its end", "no exception", traceback.format_exc().strip().splitlines()[-1], "fail")
        code = code or 1
    finally:
        down = subprocess.run(["bash", os.path.join(HERE, "vcert.sh"), "down", work], capture_output=True, text=True) \
            if up is None or up.returncode != 2 else None
        out.say(f"vcert.sh down -> rc {down.returncode if down else 'skipped (the prefix was not ours)'}")
        key = ""
        try:
            key = open(os.path.join(work, "api_key")).read().strip()
        except OSError:
            pass
        fails = [o for o in out.results if o["verdict"] == "fail"]
        summary = {"mode": "bootstrap-only" if a.boot else "full", "nca_bin": nca_bin, "seconds": round(time.time() - started, 1),
                   "observations": len(out.results), "failed": len(fails), "passed": sum(1 for o in out.results if o["verdict"] == "pass"),
                   "info": sum(1 for o in out.results if o["verdict"] == "info")}
        out.t.close()
        with open(os.path.join(outdir, "results.json"), "w") as f:
            json.dump({"summary": summary, "observations": out.results}, f, indent=1)
        try:  # the machine-setup log of vcert.sh, without join tokens
            with open(os.path.join(work, "live.log"), errors="replace") as f:
                log = re.sub(r"ncaj_[A-Za-z0-9._~+/=-]+", "[token]", f.read())
            with open(os.path.join(outdir, "machines.log"), "w") as f:
                f.write(log[-200000:])
        except OSError:
            pass
        # nothing secret may be left in the evidence
        for name in os.listdir(outdir):
            path = os.path.join(outdir, name)
            text = open(path, errors="replace").read()
            if "PRIVATE KEY" in text or (key and key in text):
                os.remove(path)
                print(f"vcert: removed {name}: it held a secret", file=sys.stderr)
                code = code or 1
        shutil.rmtree(work, ignore_errors=True)
        print(json.dumps(summary))
        for o in fails:
            print(f"FAIL {o['record']} {o['name']}: expected {o['expected']} | observed {o['observed']}")
        sys.exit(code or (1 if fails else 0))


if __name__ == "__main__":
    main()
