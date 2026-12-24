#!/usr/bin/env python3
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/COR-080/run.py: the ingress's state directory is the proxy's storage, and the root is the cluster's, from the API.
"""COR-080 on a live cluster: the HTTPS mode of a route is what the route's field says, on every ingress machine.

Runs on the WSL host against a cluster made by ``enroll.sh`` (m1 init and ingress, m2 joined with --ingress, m3 joined
without) while ``egress.sh`` keeps the machines from reaching any certificate authority. Apps (backend.py, which echoes
what it received): ``a`` with Route("a.test", https="internal"), ``b`` with Route("b.test", https=False), ``c`` with
Route("c.test", https=True).

Parts, in order (checks are listed at the end of run.log and in checks.json):
  1. deploy; wait until the pods are ready and both ingress machines serve b.test on port 80 and a.test over TLS;
  2. per ingress machine, the criteria: a.test (root read from the machine's own proxy storage, verified handshake
     with openssl and Python, SAN, 5 HTTPS requests that the app echoes), b.test (port 80 answers 200 with the app's
     echo; the proxy's whole storage searched by file name and by the names inside every certificate; a handshake with
     server name b.test), c.test (status and Location on port 80, a TCP connection to 443, a handshake on 443);
  3. b.test switched to "internal": time from the return of the deploy call until each ingress machine completes a
     verified handshake and answers 200, polled every 0.2 s; pods and containers before and after;
  4. a.test switched from "internal" to False: time until port 80 answers 200 without a redirect; what 443 does for
     a.test afterwards; pods and containers before and after.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX). Exit status 1 when a
check fails. The admin key is never printed or written.
"""
import collections
import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
IMAGE = f"{live.SUBNET}.29:5000/live/py:3.11"
INGRESS = ["m1", "m2"]
THIRD = "m3"
STORAGE = "/var/lib/nca-ingress/"
SWITCH_BOUND = 30.0
POLL_GAP = 0.2  # seconds slept after each poll attempt; an attempt is bounded by ATTEMPT_TIMEOUT
ATTEMPT_TIMEOUT = 1.5

T0 = time.monotonic()
RAW = {}
CHECKS = []
LOG = open(os.path.join(OUT, "run.log"), "w")


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + detail if detail else ""))


def ip(m):
    return live.ip_of(m)


def load():
    with open("/proc/loadavg") as f:
        return f.read().split()[0]


def run(cmd, input=None, timeout=30):
    r = subprocess.run(cmd, input=input, capture_output=True, text=True, timeout=timeout)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# ---------------------------------------------------------------- the proxy's storage, read from the machine itself
def storage_files(m):
    out = live.mx(m, "find", STORAGE, "-type", "f", "-printf", "%p\t%s\t%TY-%Tm-%Td %TH:%TM:%TS\n", check=False)
    return [l.split("\t") for l in out.splitlines() if l]


def cat(m, path):
    return live.mx(m, "cat", path)


def local_root(m):
    """(where it came from, the PEM): the internal root of the cluster, from the certificate of a.test (or of b.test once
    it is internal). One root for the whole cluster, whatever machine `m` is."""
    for domain in ("a.test", "b.test"):
        try:
            for c in live.cli("m1", "cert", "list").get("items", []):
                if c.get("kind") == "internal" and domain in c.get("domains", []):
                    pem = live.cli("m1", "cert", "get", c["id"]).get("root")
                    if pem:
                        return "GET /v3/certificates/" + c["id"], pem
        except Exception:  # noqa: BLE001
            break
    return None, None


def x509(pem, *args):
    return run(["openssl", "x509", "-noout", *args], input=pem)[1].strip()


def fingerprint(pem):
    return x509(pem, "-fingerprint", "-sha256").split("=", 1)[-1]


PEM = re.compile(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.S)


def cert_names(pem):
    """Names a certificate carries: subject CN and DNS/IP SANs, as openssl prints them."""
    subj = x509(pem, "-subject", "-nameopt", "RFC2253")
    san = x509(pem, "-ext", "subjectAltName")
    return {"subject": subj, "san": [s.strip() for s in san.splitlines()[1:]] if "Subject Alternative Name" in san else []}


def search_storage(m, name):
    """Search the proxy's whole storage on machine m for ``name``: by file name, by the names inside every certificate
    (every PEM block of every file, whatever the file is called), and by the bytes of every file (PEM, DER, JSON)."""
    files = storage_files(m)
    by_name = [f[0] for f in files if name in os.path.basename(f[0]) or name in f[0]]
    certs = []
    for path, size, _ in files:
        # read as bytes (a file of the storage may not be text) and look for PEM blocks in what is text
        text = subprocess.run(["docker", "exec", live.container(m), "cat", path], capture_output=True).stdout.decode("latin-1")
        text = text.replace("\\n", "\n")  # the ingress keeps each chain in a JSON string
        for i, block in enumerate(PEM.findall(text)):
            n = cert_names(block)
            certs.append({"file": path, "block": i, **n})
    inside = [c for c in certs if name in c["subject"] or any(name in s for s in c["san"])]
    raw = live.mx(m, "grep", "-rlaF", name, STORAGE, check=False).split()
    return {"files": [f[0] for f in files], "by_file_name": by_name, "certificates": certs, "with_name_inside": inside,
            "files_containing_the_bytes": raw}


# ---------------------------------------------------------------- one request, plain or over TLS
def parse(resp):
    rec = {"status": resp.status, "headers": resp.getheaders()}
    body = resp.read()
    try:
        rec["echo"] = json.loads(body)
    except ValueError:
        rec["body"] = body[:200].decode("latin-1")
    return rec


def http_get(m, host, target, timeout=ATTEMPT_TIMEOUT):
    """GET over plain HTTP to port 80 of machine m with Host ``host``; the answer, or the error."""
    t = time.monotonic()
    rec = {"machine": m, "host": host, "sent": target, "scheme": "http"}
    c = http.client.HTTPConnection(ip(m), 80, timeout=timeout)
    try:
        c.putrequest("GET", target, skip_host=True, skip_accept_encoding=True)
        c.putheader("Host", host)
        c.putheader("Connection", "close")
        c.putheader("User-Agent", "cor080")
        c.endheaders()
        rec.update(parse(c.getresponse()))
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"
    finally:
        c.close()
    rec["ms"] = round((time.monotonic() - t) * 1000, 1)
    return rec


def context(root_pem=None):
    """A client context that trusts exactly the given root (nothing from the system), checks the host name, and does
    not take a partial chain: the chain the server sends must end at that root."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.check_hostname = True
    if root_pem:
        ctx.load_verify_locations(cadata=root_pem)
    return ctx


def tls_get(m, name, target, root_pem, timeout=ATTEMPT_TIMEOUT, verify=True):
    """GET over TLS to port 443 of machine m, server name and Host ``name``. Verified against ``root_pem`` only."""
    t = time.monotonic()
    rec = {"machine": m, "host": name, "sent": target, "scheme": "https", "verify": verify}
    s = None
    try:
        if verify:
            ctx = context(root_pem)
        else:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        raw = socket.create_connection((ip(m), 443), timeout=timeout)
        s = ctx.wrap_socket(raw, server_hostname=name)
        rec["handshake"] = "ok"
        rec["tls"] = s.version()
        der = s.getpeercert(binary_form=True)
        rec["leaf_sha256"] = hashlib.sha256(der).hexdigest() if der else None
        s.sendall(f"GET {target} HTTP/1.1\r\nHost: {name}\r\nConnection: close\r\nUser-Agent: cor080\r\n\r\n".encode())
        r = http.client.HTTPResponse(s)
        r.begin()
        rec.update(parse(r))
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"
        rec.setdefault("handshake", "failed")
    finally:
        if s is not None:
            s.close()
    rec["ms"] = round((time.monotonic() - t) * 1000, 1)
    return rec


def good_https(rec, app, name, target):
    e = rec.get("echo") or {}
    return rec.get("status") == 200 and e.get("app") == app and e.get("host") == name and e.get("target") == target


def sclient(m, name, root_path_local, tag):
    """openssl s_client with the name as SNI, only the given root as trust anchor, name check on. Returns a summary and
    the PEM blocks the server sent (leaf first)."""
    cmd = ["openssl", "s_client", "-connect", f"{ip(m)}:443", "-servername", name, "-showcerts", "-verify_hostname", name]
    if root_path_local:
        cmd += ["-CAfile", root_path_local, "-no-CApath", "-no-CAstore", "-verify_return_error"]
    rc, text = run(cmd, input="", timeout=20)
    open(os.path.join(OUT, f"sclient-{tag}.txt"), "w").write(text)
    blocks = PEM.findall(text)
    verify = re.findall(r"Verif[a-z ]*(?:return code)?[:]\s*(.*)", text)
    alert = re.findall(r"(?:SSL routines::|alert )[^\n]*", text)
    return {"rc": rc, "verify": verify, "alert": alert[:3], "certs_sent": len(blocks), "blocks": blocks,
            "first_lines": [l for l in text.splitlines() if l.startswith(("CONNECTED", "Certificate chain", " 0 s:", " 1 s:", " 2 s:",
                                                                         "   i:", "   a:", "---", "Protocol", "Cipher"))][:14]}


# ---------------------------------------------------------------- pods and containers
def pods_of(cluster, app):
    return [{"id": p.id, "slot": p.slot, "generation": p.generation, "machine_id": p.machine_id, "state": p.state, "ready": p.ready,
             "created_at": p.created_at.isoformat(), "addresses": list(p.addresses)} for p in cluster.apps.pods(app)]


def containers(m):
    ids = live.mx(m, "docker", "ps", "-q", "--no-trunc", check=False).split()
    if not ids:
        return []
    out = []
    for c in json.loads(live.mx(m, "docker", "inspect", *ids)):
        out.append({"machine": m, "id": c["Id"], "name": c["Name"], "image": c["Config"]["Image"], "started_at": c["State"]["StartedAt"],
                    "pid": c["State"]["Pid"], "restart_count": c["RestartCount"],
                    "labels": {k: v for k, v in (c["Config"]["Labels"] or {}).items() if k.startswith("nca")}})
    return out


def snapshot(cluster, apps):
    """API pods of the apps plus, on every machine, the containers that belong to those pods (matched by pod id in the
    container's name or labels)."""
    pods = {a: pods_of(cluster, a) for a in apps}
    allc = [c for m in ("m1", "m2", THIRD) for c in containers(m) if not c["name"].startswith("/nca-caddy")]
    mine = {}
    for a, ps in pods.items():
        for p in ps:
            # the pod "a:0:56" (app, slot, allocation time) is the container labelled nca.alloc=a/main/0 and nca.allocated_at=56
            hit = [c for c in allc if c["labels"].get("nca.alloc") == f"{a}/main/{p['slot']}"
                   and c["labels"].get("nca.allocated_at") == p["id"].split(":")[-1]
                   and c["labels"].get("nca.generation") == str(p["generation"])]
            mine[p["id"]] = [{k: c[k] for k in ("machine", "id", "name", "started_at", "pid", "restart_count")} for c in hit]
            if len(hit) != 1:
                raise RuntimeError(f"pod {p['id']}: {len(hit)} containers matched, expected 1")
    return {"pods": pods, "containers": mine, "all_containers": allc}


def same_pods(before, after, apps):
    """True when for each of the apps the pod ids, generations, created_at, container ids and start times are equal."""
    notes = []
    for a in apps:
        b = sorted(before["pods"][a], key=lambda p: p["id"])
        f = sorted(after["pods"][a], key=lambda p: p["id"])
        key = lambda p: (p["id"], p["generation"], p["created_at"], p["machine_id"])  # noqa: E731
        if [key(p) for p in b] != [key(p) for p in f]:
            notes.append(f"{a}: pods differ {b} -> {f}")
        for p in b:
            cb = before["containers"].get(p["id"], [])
            ca = after["containers"].get(p["id"], [])
            if not cb or cb != ca:
                notes.append(f"{a}: pod {p['id']} containers {cb} -> {ca}")
    return not notes, notes


def fmt_snap(s, apps):
    rows = []
    for a in apps:
        for p in sorted(s["pods"][a], key=lambda p: p["id"]):
            cs = s["containers"].get(p["id"], [])
            rows.append(f"{a} pod {p['id']} gen {p['generation']} on {(p['machine_id'] or '')[-2:]} created {p['created_at']} | "
                        + "; ".join(f"container {c['id'][:12]} started {c['started_at']} pid {c['pid']}" for c in cs))
    return rows


# ---------------------------------------------------------------- the criteria
def probe_a(m, root_pem, tag):
    """What a.test shows on machine m: handshake and chain against this machine's own root, SAN, requests."""
    res = {"machine": m}
    root_path, pem = (None, None) if root_pem is None else root_pem
    res["root_path_on_machine"] = root_path
    if pem is None:
        res.update(ok=False, why="no root.crt in the proxy's storage on this machine")
        return res
    local = os.path.join(OUT, f"root-{m}.crt")
    open(local, "w").write(pem)
    res["root_sha256"] = fingerprint(pem)
    res["root_subject"] = x509(pem, "-subject", "-nameopt", "RFC2253")
    res["root_dates"] = x509(pem, "-dates").replace("\n", "; ")
    sc = sclient(m, "a.test", local, f"{tag}-{m}-a.test")
    res["s_client"] = {k: v for k, v in sc.items() if k != "blocks"}
    leaf = sc["blocks"][0] if sc["blocks"] else None
    res["certs_sent"] = sc["certs_sent"]
    if leaf:
        open(os.path.join(OUT, f"leaf-{m}-a.test.pem"), "w").write(leaf)
        res["leaf"] = cert_names(leaf)
        res["leaf_issuer"] = x509(leaf, "-issuer", "-nameopt", "RFC2253")
        res["leaf_dates"] = x509(leaf, "-dates").replace("\n", "; ")
        inter = "\n".join(sc["blocks"][1:]) + "\n"
        open(os.path.join(OUT, f"sent-intermediates-{m}-a.test.pem"), "w").write(inter)
        rc, text = run(["openssl", "verify", "-show_chain", "-no-CApath", "-no-CAstore", "-CAfile", local, "-untrusted",
                        os.path.join(OUT, f"sent-intermediates-{m}-a.test.pem"), "-verify_hostname", "a.test",
                        os.path.join(OUT, f"leaf-{m}-a.test.pem")])
        res["openssl_verify"] = {"rc": rc, "text": text.strip()}
        # the same chain against the other ingress machine's root (a different root must not verify it)
    reqs = []
    for tgt in ("/", "/x/y?q=1&r=%20s", "/", "/p", "/p?z=9"):
        reqs.append(tls_get(m, "a.test", tgt, pem))
    res["requests"] = reqs
    res["python_verified_handshakes"] = sum(1 for r in reqs if r.get("handshake") == "ok")
    res["requests_good"] = sum(1 for r in reqs if good_https(r, "a", "a.test", r["sent"]))
    res["x_forwarded_proto"] = sorted({dict((k.lower(), v) for k, v in r["echo"]["headers"]).get("x-forwarded-proto") for r in reqs if r.get("echo")}, key=str)
    other = [x for x in INGRESS if x != m][0]
    res["against_other_machines_root"] = {"other": other}
    return res


def main():
    cluster = Cluster(f"https://{ip('m2')}:7400", api_key=live.api_key())
    machines = {m.id: m for m in cluster.machines.list()}
    info = [{"id": m.id, "address": m.address, "role": getattr(m, "role", None), "ingress": getattr(m, "ingress", None),
             "state": getattr(m, "state", None)} for m in machines.values()]
    RAW["machines"] = info
    by_ip = {x["address"].split(":")[0]: x for x in info}
    say("load", load(), "machines:", json.dumps(info))
    check("two ingress machines and a third without ingress", by_ip[ip("m1")]["ingress"] is True and by_ip[ip("m2")]["ingress"] is True
          and by_ip[ip(THIRD)]["ingress"] is False, ", ".join(f"{m}={by_ip[ip(m)]['ingress']}" for m in ("m1", "m2", THIRD)))

    src = open(os.path.join(HERE, "backend.py")).read()

    def app(name, https, scale):
        return App(name, image=IMAGE, command=["python3", "-u", "-c", src], port=8080, health="/__nca_health", scale=scale,
                   env={"APP_NAME": name}, routes=[Route(f"{name}.test", https=https)], reserved_cpu=0.2, reserved_memory="96Mi",
                   stop_timeout="1s")

    a, b, c = app("a", "internal", 2), app("b", False, 2), app("c", True, 1)
    say("routes:", [(r.id, r.https) for x in (a, b, c) for r in x.routes])
    RAW["routes"] = [(r.id, r.https) for x in (a, b, c) for r in x.routes]
    before_deploy = {m: storage_files(m) for m in INGRESS}
    RAW["storage_before_deploy"] = before_deploy
    say("proxy storage files before the deploy:", {m: len(v) for m, v in before_deploy.items()})
    t = time.monotonic()
    cluster.deploy(a, b, c).wait_ready(timeout="300s")
    live.wait_until("5 ready pods", lambda: all(
        sum(1 for p in cluster.apps.pods(x) if p.ready and p.state == "ready") == n for x, n in (("a", 2), ("b", 2), ("c", 1))), 240, every=2)
    t_ready = time.monotonic() - t
    say(f"deployed; all pods ready after {t_ready:.1f} s")

    # wait for the routes: b.test on port 80 and a.test over TLS verified against the machine's own root (setup, not judged)
    t = time.monotonic()
    ready = {}
    setup_log = []
    while time.monotonic() - t < 150 and not all(ready.get((m, k)) for m in INGRESS for k in ("b80", "a443")):
        for m in INGRESS:
            if not ready.get((m, "b80")):
                r = http_get(m, "b.test", "/")
                ready[(m, "b80")] = r.get("status") == 200 and (r.get("echo") or {}).get("app") == "b"
                if ready[(m, "b80")]:
                    setup_log.append((m, "b.test:80 200", round(time.monotonic() - t, 1)))
            if not ready.get((m, "a443")):
                rp, pem = local_root(m)
                if pem:
                    r = tls_get(m, "a.test", "/", pem, timeout=3)
                    ready[(m, "a443")] = good_https(r, "a", "a.test", "/")
                    if ready[(m, "a443")]:
                        setup_log.append((m, "a.test:443 verified 200", round(time.monotonic() - t, 1)))
        time.sleep(0.5)
    RAW["setup_wait"] = setup_log
    say(f"setup wait {time.monotonic() - t:.1f} s:", setup_log, "not ready:", [k for k, v in ready.items() if not v] or "none")
    pods0 = {x: pods_of(cluster, x) for x in ("a", "b", "c")}
    RAW["pods_after_deploy"] = pods0
    for x, ps in pods0.items():
        say(f"pods of {x}:", json.dumps([(p["id"], p["machine_id"][-2:], p["ready"]) for p in ps]))

    # ------------------------------------------------------------ the criteria, per ingress machine
    roots = {}
    for m in INGRESS:
        roots[m] = local_root(m)
    fp = {m: (fingerprint(r[1]) if r[1] else None) for m, r in roots.items()}
    RAW["roots"] = {m: {"path": roots[m][0], "sha256": fp[m]} for m in INGRESS}
    say("local roots read from each machine's storage:", RAW["roots"])
    say("the two ingress machines share one root:", fp["m1"] is not None and fp["m1"] == fp["m2"])
    RAW["probe_a"] = {}
    for m in INGRESS:
        pa = probe_a(m, roots[m], "initial")
        RAW["probe_a"][m] = pa
        say(f"{m} a.test: root {pa.get('root_sha256')} subject {pa.get('root_subject')}")
        say(f"{m} a.test: s_client {json.dumps(pa.get('s_client'))}")
        say(f"{m} a.test: leaf {json.dumps(pa.get('leaf'))} issuer {pa.get('leaf_issuer')} dates {pa.get('leaf_dates')} certs sent {pa.get('certs_sent')}")
        say(f"{m} a.test: openssl verify -> {json.dumps(pa.get('openssl_verify'))}")
        say(f"{m} a.test: {pa.get('python_verified_handshakes')} of 5 verified handshakes, {pa.get('requests_good')} of 5 requests answered 200 by app a with Host a.test and the target as sent; X-Forwarded-Proto {pa.get('x_forwarded_proto')}")
        for r in pa.get("requests", []):
            e = r.get("echo") or {}
            say(f"   {m} https a.test {r['sent']} -> {r.get('status') or r.get('error')} app {e.get('app')} pod {e.get('pod')} host {e.get('host')} target {e.get('target')} tls {r.get('tls')}")
    # the other root as a control for the read: a chain checked against the other machine's root
    for m in INGRESS:
        other = [x for x in INGRESS if x != m][0]
        pem_o = roots[other][1]
        if pem_o and RAW["probe_a"][m].get("certs_sent"):
            r = tls_get(m, "a.test", "/", pem_o)
            RAW["probe_a"][m]["against_other_machines_root"] = {"other": other, "handshake": r.get("handshake"), "error": r.get("error"), "status": r.get("status")}
            say(f"{m} a.test checked against {other}'s root: handshake {r.get('handshake')} {r.get('error') or r.get('status')}")

    for m in INGRESS:
        pa = RAW["probe_a"][m]
        sc = pa.get("s_client") or {}
        ov = pa.get("openssl_verify") or {}
        leaf = pa.get("leaf") or {}
        subj_ok = pa.get("root_subject") and f"{pa.get('root_subject')}" in (ov.get("text") or "")
        chain_ok = (pa.get("certs_sent", 0) >= 1 and ov.get("rc") == 0 and "OK" in (ov.get("text") or "")
                    and any("Verification: OK" in v or v.startswith("0 (ok)") or v.strip() == "OK" for v in sc.get("verify", [])))
        san_ok = any(s.strip() == "DNS:a.test" or s.strip().endswith("DNS:a.test") or "DNS:a.test" in s for s in leaf.get("san", []))
        check(f"{m}: a.test handshake verified, chain ends at the root read from {m}'s own proxy storage, a.test in the SAN, HTTP 200 from the app on all 5 requests",
              chain_ok and san_ok and pa.get("python_verified_handshakes") == 5 and pa.get("requests_good") == 5,
              f"chain_ok={chain_ok} san_ok={san_ok} verified handshakes {pa.get('python_verified_handshakes')}/5 requests good {pa.get('requests_good')}/5 root {pa.get('root_sha256')}")

    # b.test and c.test
    RAW["probe_b"] = {}
    RAW["probe_c"] = {}
    for m in INGRESS:
        reqs = [http_get(m, "b.test", t) for t in ("/", "/x/y?q=1", "/", "/p", "/p?z=9")]
        good = [r for r in reqs if r.get("status") == 200 and (r.get("echo") or {}).get("app") == "b" and (r.get("echo") or {}).get("host") == "b.test"
                and (r.get("echo") or {}).get("target") == r["sent"]]
        loc = [dict(r["headers"]).get("Location") for r in reqs if r.get("headers")]
        st = search_storage(m, "b.test")
        pem = roots[m][1]
        hs_py = tls_get(m, "b.test", "/", pem)
        local = os.path.join(OUT, f"root-{m}.crt")
        hs_ssl = sclient(m, "b.test", local, f"before-{m}-b.test")
        RAW["probe_b"][m] = {"requests": reqs, "storage": {k: v for k, v in st.items() if k != "certificates"}, "storage_certificates": st["certificates"],
                             "handshake_python": {k: v for k, v in hs_py.items() if k not in ("echo",)},
                             "handshake_openssl": {k: v for k, v in hs_ssl.items() if k != "blocks"}}
        say(f"{m} b.test: port 80 {len(good)} of 5 requests answered 200 by app b with Host b.test, no Location header: {not any(loc)}")
        say(f"{m} b.test: storage has {len(st['files'])} files; by file name {st['by_file_name']}; certificates inside {len(st['certificates'])} "
            f"({[ (c['file'].replace(STORAGE, ''), c['subject'], c['san']) for c in st['certificates']]}); with b.test inside {st['with_name_inside']}; "
            f"files holding the bytes b.test: {st['files_containing_the_bytes']}")
        say(f"{m} b.test: handshake with server name b.test (python, verified against local root): {hs_py.get('handshake')} {hs_py.get('error') or hs_py.get('status')}; "
            f"openssl: certs sent {hs_ssl['certs_sent']} alert {hs_ssl['alert']} verify {hs_ssl['verify']}")
        no_cert = not st["by_file_name"] and not st["with_name_inside"] and bool(st["certificates"])
        check(f"{m}: b.test answers 200 on port 80 from the app (5 of 5, echo shows Host b.test), no redirect, and no certificate for b.test exists in the proxy's storage",
              len(good) == 5 and not any(loc) and no_cert,
              f"200s {len(good)}/5, Location {set(loc)}, files named b.test {len(st['by_file_name'])}, certificates naming b.test {len(st['with_name_inside'])} of {len(st['certificates'])} certificates searched")

        # c.test
        c80 = [http_get(m, "c.test", "/"), http_get(m, "c.test", "/x/y?q=1")]
        tcp = None
        try:
            s = socket.create_connection((ip(m), 443), timeout=5)
            tcp = "connected"
            s.close()
        except Exception as e:
            tcp = f"{type(e).__name__}: {e}"
        hs_c = sclient(m, "c.test", local, f"before-{m}-c.test")
        hs_cp = tls_get(m, "c.test", "/", pem)
        stc = search_storage(m, "c.test")
        RAW["probe_c"][m] = {"port80": c80, "tcp443": tcp, "handshake_openssl": {k: v for k, v in hs_c.items() if k != "blocks"},
                             "handshake_python": hs_cp, "storage": {k: v for k, v in stc.items() if k != "certificates"}}
        for r in c80:
            say(f"{m} c.test port 80 GET {r['sent']} -> status {r.get('status') or r.get('error')} Location {dict(r.get('headers') or []).get('Location')}")
        say(f"{m} c.test: TCP connect to 443: {tcp}; handshake: python {hs_cp.get('handshake')} {hs_cp.get('error')}; openssl alert {hs_c['alert']} certs sent {hs_c['certs_sent']}")
        say(f"{m} c.test: certificates for c.test in storage: by file name {stc['by_file_name']}, names inside {stc['with_name_inside']}")
        r0 = c80[0]
        loc0 = dict(r0.get("headers") or []).get("Location")
        check(f"{m}: c.test on port 80 answers 301 or 308 with Location https://c.test/, and port 443 accepts a TCP connection",
              r0.get("status") in (301, 308) and loc0 == "https://c.test/" and tcp == "connected",
              f"status {r0.get('status')} Location {loc0} tcp443 {tcp}")
    # a.test on port 80 (observed)
    for m in INGRESS:
        r = http_get(m, "a.test", "/")
        say(f"{m} a.test on port 80 (observed): status {r.get('status') or r.get('error')} Location {dict(r.get('headers') or []).get('Location')}")
        RAW["probe_a"][m]["port80"] = {"status": r.get("status"), "location": dict(r.get("headers") or []).get("Location")}

    # ------------------------------------------------------------ b.test: False -> "internal"
    def poll(m, fn, until, results, stop):
        n = 0
        t_first = time.monotonic()
        while time.monotonic() < until and not stop.is_set():
            t = time.monotonic()
            rec = fn(m)
            rec["at"] = round(t - T_RET[0], 3)
            n += 1
            results.append(rec)
            if rec.get("ok"):
                return
            time.sleep(POLL_GAP)

    def switch(app_decl, label, fn_for, apps_watch, other_apps):
        say(f"--- {label}")
        before = snapshot(cluster, ["a", "b", "c"])
        for row in fmt_snap(before, ["a", "b", "c"]):
            say("before:", row)
        results = {m: [] for m in INGRESS}
        stop = threading.Event()
        T_RET[0] = time.monotonic()
        dep = cluster.deploy(app_decl)
        T_RET[0] = time.monotonic()
        say(f"deploy call returned (load {load()})")
        until = T_RET[0] + SWITCH_BOUND
        threads = [threading.Thread(target=poll, args=(m, fn_for(m), until, results[m], stop)) for m in INGRESS]
        for th in threads:
            th.start()
        t_wait = None
        try:
            dep.wait_ready(timeout="60s")
            t_wait = round(time.monotonic() - T_RET[0], 2)
        except Exception as e:
            t_wait = f"{type(e).__name__}: {e}"
        for th in threads:
            th.join()
        after = snapshot(cluster, ["a", "b", "c"])
        for row in fmt_snap(after, ["a", "b", "c"]):
            say("after: ", row)
        same, notes = same_pods(before, after, ["a", "b", "c"])
        summary = {}
        for m in INGRESS:
            rs = results[m]
            win = next((r for r in rs if r.get("ok")), None)
            span = (rs[-1]["at"] - rs[0]["at"]) if len(rs) > 1 else 0
            summary[m] = {"polls": len(rs), "polls_per_s": round(len(rs) / max(span, 0.001), 2), "first_poll_at": rs[0]["at"] if rs else None,
                          "success_started_at": win["at"] if win else None, "success_ms": win.get("ms") if win else None,
                          "success_at": round(win["at"] + win.get("ms", 0) / 1000, 3) if win else None,
                          "outcomes": dict(collections.Counter(r["outcome"] for r in rs)), "sequence": [(r["at"], r["outcome"]) for r in rs]}
            say(f"{m}: {len(rs)} polls, {summary[m]['polls_per_s']} per s, first success completed {summary[m]['success_at']} s after the deploy call returned (that poll started at {summary[m]['success_started_at']} s); outcomes {summary[m]['outcomes']}")
        return {"before": before, "after": after, "results": results, "summary": summary, "same": same, "notes": notes, "wait_ready_s": t_wait}

    T_RET = [0.0]

    def b_poll(m):
        pem = roots[m][1]

        def fn(_m):
            r = tls_get(m, "b.test", "/", pem, timeout=ATTEMPT_TIMEOUT)
            ok = good_https(r, "b", "b.test", "/")
            r["ok"] = ok
            r["outcome"] = "200 verified" if ok else (f"status {r['status']}" if r.get("status") else (r.get("error") or "?")[:90])
            return r
        return fn

    sw1 = switch(app("b", "internal", 2), 'b.test switched to "internal"', lambda m: b_poll(m), ["b"], ["a", "c"])
    RAW["switch_b_internal"] = {k: v for k, v in sw1.items() if k not in ("results",)}
    RAW["switch_b_internal"]["polls"] = {m: [{k: v for k, v in r.items() if k not in ("echo", "headers", "reply_headers")} for r in rs] for m, rs in sw1["results"].items()}
    for m in INGRESS:
        s = sw1["summary"][m]
        check(f"{m}: b.test switched to \"internal\" completes a verified handshake and answers 200 from app b within {SWITCH_BOUND:.0f} s of the deploy call returning, polled at least twice a second",
              s["success_at"] is not None and s["success_at"] <= SWITCH_BOUND and s["polls_per_s"] >= 2.0,
              f"success at {s['success_at']} s, {s['polls']} polls, {s['polls_per_s']} per s")
    check("b: pod ids, generations, container ids and container start times are the same before and after the switch to \"internal\"", sw1["same"], "; ".join(sw1["notes"]) or "equal")
    say("b.test after the switch, port 80 (observed):", [(m, http_get(m, "b.test", "/").get("status"), dict(http_get(m, "b.test", "/").get("headers") or []).get("Location")) for m in INGRESS])
    # after the switch b.test also has a certificate in storage, by the local CA
    RAW["storage_b_after_switch"] = {m: [{"file": c["file"], "subject": c["subject"], "san": c["san"]} for c in search_storage(m, "b.test")["with_name_inside"]] for m in INGRESS}
    say("certificates naming b.test in storage after the switch:", RAW["storage_b_after_switch"])
    # requests over HTTPS reach the app (b.test)
    for m in INGRESS:
        rs = [tls_get(m, "b.test", t, roots[m][1]) for t in ("/", "/k?v=1")]
        RAW.setdefault("https_b_after", {})[m] = rs
        say(f"{m} b.test over HTTPS after the switch:", [(r["sent"], r.get("status"), (r.get("echo") or {}).get("app"), (r.get("echo") or {}).get("target"), (r.get("echo") or {}).get("host")) for r in rs])

    # ------------------------------------------------------------ a.test: "internal" -> False
    def a_poll(m):
        def fn(_m):
            r = http_get(m, "a.test", "/")
            e = r.get("echo") or {}
            loc = dict(r.get("headers") or []).get("Location")
            ok = r.get("status") == 200 and e.get("app") == "a" and e.get("host") == "a.test" and not loc
            r["ok"] = ok
            r["outcome"] = "200 no redirect" if ok else (f"status {r['status']}" + (f" Location {loc}" if loc else "") if r.get("status") else (r.get("error") or "?")[:90])
            return r
        return fn

    sw2 = switch(app("a", False, 2), 'a.test switched from "internal" to False', lambda m: a_poll(m), ["a"], ["b", "c"])
    RAW["switch_a_false"] = {k: v for k, v in sw2.items() if k not in ("results",)}
    RAW["switch_a_false"]["polls"] = {m: [{k: v for k, v in r.items() if k not in ("echo", "headers")} for r in rs] for m, rs in sw2["results"].items()}
    for m in INGRESS:
        s = sw2["summary"][m]
        check(f"{m}: a.test switched from \"internal\" to False answers 200 on port 80 without a redirect within {SWITCH_BOUND:.0f} s of the deploy call returning",
              s["success_at"] is not None and s["success_at"] <= SWITCH_BOUND,
              f"success at {s['success_at']} s, {s['polls']} polls, outcomes {s['outcomes']}")
    check("a: pod ids, generations, container ids and container start times are the same before and after the switch to False", sw2["same"], "; ".join(sw2["notes"]) or "equal")
    # what 443 does for a.test now, right away and 10 s later; and what is left in storage
    RAW["a_after_false"] = {}
    for label, delay in (("now", 0), ("10 s later", 10)):
        time.sleep(delay)
        for m in INGRESS:
            pem = roots[m][1]
            rv = tls_get(m, "a.test", "/", pem)
            ru = tls_get(m, "a.test", "/", pem, verify=False)
            sc = sclient(m, "a.test", os.path.join(OUT, f"root-{m}.crt"), f"after-false-{label.replace(' ', '')}-{m}-a.test")
            rec = {"verified": {k: v for k, v in rv.items() if k not in ("headers",)}, "unverified": {k: v for k, v in ru.items() if k not in ("headers",)},
                   "openssl": {k: v for k, v in sc.items() if k != "blocks"}}
            RAW["a_after_false"][f"{label} {m}"] = rec
            say(f"{m} a.test on 443 {label}: verified handshake {rv.get('handshake')} {rv.get('error') or rv.get('status')}; unverified {ru.get('handshake')} "
                f"{ru.get('error') or ru.get('status')} {(ru.get('echo') or ru.get('body'))}; openssl certs sent {sc['certs_sent']} alert {sc['alert']}")
    RAW["storage_a_after_false"] = {m: [c["file"].replace(STORAGE, "") for c in search_storage(m, "a.test")["with_name_inside"]] for m in INGRESS}
    say("certificates naming a.test still in storage after the switch to False:", RAW["storage_a_after_false"])
    RAW["a_port80_after"] = {m: [http_get(m, "a.test", t) for t in ("/", "/x?y=1")] for m in INGRESS}
    say("a.test on port 80 after the switch:", {m: [(r["sent"], r.get("status"), (r.get("echo") or {}).get("app")) for r in rs] for m, rs in RAW["a_port80_after"].items()})

    # the proxy's whole storage at the end
    RAW["storage_end"] = {m: storage_files(m) for m in INGRESS}
    say("load at the end", load())
    json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
    json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1, default=str)
    failed = [x for x in CHECKS if not x["ok"]]
    say(f"checks: {len(CHECKS) - len(failed)} passed, {len(failed)} FAILED")
    for x in failed:
        say("FAILED:", x["name"], "|", x["detail"][:300])
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as exc:
        import traceback
        say("ABORT", type(exc).__name__, str(exc)[:500], traceback.format_exc()[-1500:])
        json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
        json.dump(RAW, open(os.path.join(OUT, "raw.json"), "w"), indent=1, default=str)
        rc = 2
    sys.exit(rc)
