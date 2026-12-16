#!/usr/bin/env python3
"""SEC-048 on a live cluster (the host side). Run on the WSL host after up.sh: check.py OUT_DIR

Fixture (up.sh): m1 and m2 controllers and m3 worker form the source cluster C1; m4 and m5 are installed and
never enrolled. Every expectation below is fixed before the run; nothing is loosened afterwards.

1.2.2 has no operation that replaces the cluster CA, none that revokes one machine identity apart from the
other, and none that changes a tunnel key (see the evidence note). The cutover uses the nearest supported
means: `nca machine remove` (revokes the machine's certificate and retires its WireGuard key), and the only
thing that replaces the CA, `nca init --restore`, which makes a new CA.

Steps
  setup    C1: secret, app `web` with 3 pods on m1, m2, m3, a read key; worker identity and tunnel key of m3 saved
  backup   B0 (older backup) and A0 (restore authority at that time)
  cutover  worker m5 joins (new tunnel key K4, after B0) and is removed; worker m3 is drained and removed;
           A1 (current restore authority) and B1 (backup after the cutover); cluster X on m3 for its authority AX
  refuse   `nca init --restore` on m4 without the current record: missing, stale file with the current pin,
           stale file with its own pin and a newer backup, stale file with its own pin and the older backup
           (recorded, no expectation), authority of another cluster, current file with a stale pin
  restore  B0 + A1 + sha256(A1) on m4 (R); m3 joins R again as worker, wiped; web is scaled from 3 to 6
  retired  old admin key and read key, old control and worker chains, the revoked worker certificate, the old
           WireGuard keys (scratch interface in m2: handshake and traffic), a retired tunnel key at join
  restart  the restored daemon is restarted; the current-identity and retired checks run again
No key, token or secret value is printed or written to OUT_DIR; they live in $LIVE_WORK/keep (0700) and in memory.
"""
import base64
import hashlib
import http.client
import json
import os
import re
import secrets as pysecrets
import sqlite3
import ssl
import subprocess
import sys
import time

P = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{P}"))
KEEP = os.path.join(WORK, "keep")
OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
os.makedirs(KEEP, mode=0o700, exist_ok=True)
os.chmod(KEEP, 0o700)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
RESULTS = []
OBS = []
CNAME = f"{P}-restored"
VERSION = "1.2.2"
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"


def ip(m):
    return f"{SUBNET}.1{m[1:]}"


def ctr(m):
    return f"{P}-{m}"


def say(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")


def load():
    return open("/proc/loadavg").read().split()[0]


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail) if detail != "" else ""))
    return ok


def observe(name, detail):
    OBS.append((name, detail))
    say("OBSERVED " + name + ": " + str(detail))


def phase(name):
    say(f"== {name} (load {load()})")


def sha(b):
    return hashlib.sha256(b).hexdigest()


def run(cmd, input=None, timeout=300):
    r = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def dx(m, *cmd, input=None, timeout=300):
    """docker exec in a machine container: (rc, stdout text, stderr text)."""
    rc, o, e = run(["docker", "exec", "-i", ctr(m), *cmd], input=input, timeout=timeout)
    return rc, o.decode(errors="replace"), e.decode(errors="replace")


def js(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def nca(m, *args, input=None, timeout=300):
    """`nca --json ARGS` on a machine through its socket: (rc, parsed body or text, stderr)."""
    rc, o, e = dx(m, "nca", "--json", *args, input=input.encode() if isinstance(input, str) else input, timeout=timeout)
    return rc, (js(o) if js(o) is not None else o), e


def wait_until(desc, fn, timeout=120, every=3):
    end = time.monotonic() + timeout
    while True:
        try:
            if fn():
                return True
        except Exception:
            pass
        if time.monotonic() >= end:
            say(f"  (not true after {timeout} s: {desc})")
            return False
        time.sleep(every)


def key_file(name, data=None):
    path = os.path.join(KEEP, name)
    if data is not None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data if isinstance(data, bytes) else data.encode())
    return path


def pull(m, src, name):
    """Copy a file out of a container into KEEP (0600)."""
    rc, o, _ = run(["docker", "exec", ctr(m), "cat", src])
    assert rc == 0, f"cannot read {src} on {m}"
    key_file(name, o)
    return os.path.join(KEEP, name)


def push(m, path, dest):
    with open(path, "rb") as f:
        rc, _, e = dx(m, "sh", "-c", f"umask 077; cat > {dest}", input=f.read())
    assert rc == 0, e


def identity(m, tag):
    """Machine certificate, key, CA files and tunnel key of a machine, into KEEP/<tag>.*"""
    got = {}
    for suffix, k in (("crt", "cert.pem"), ("key", "key.pem"), ("ca", "ca.pem"), ("wca", "worker_ca.pem")):
        rc, o, _ = dx(m, "sqlite3", "/var/lib/nca/local.db", f"select cast(value as text) from identity where key='{k}'")
        if rc == 0 and o.strip():
            got[suffix] = key_file(f"{tag}.{suffix}", o)
    got["wg"] = pull(m, "/var/lib/nca/overlay.key", f"{tag}.wg")
    rc, o, _ = dx(m, "wg", "show", "nca-wg", "public-key")
    got["wgpub"] = o.strip()
    return got


def pem_fp(path):
    pem = open(path).read()
    der = ssl.PEM_cert_to_DER_cert(pem.strip() + "\n")
    return sha(der)


def anchor_file(key, name):
    meta = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if not ca.startswith("-----BEGIN"):
        ca = "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(base64.b64decode(ca)).decode() + "-----END CERTIFICATE-----"
    return key_file(name, ca + "\n")


def api(host, key, method, path, body=None, cafile=None, timeout=20):
    """One call to the admin API: ("http", status, parsed body) or ("error", class, message)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    if cafile:
        ctx.load_verify_locations(cafile)
        ctx.verify_mode = ssl.CERT_REQUIRED
    else:
        ctx.verify_mode = ssl.CERT_NONE
    try:
        conn = http.client.HTTPSConnection(host, 7400, context=ctx, timeout=timeout)
        headers = {"X-NCA-API-Version": "3"}
        if key:
            headers["Authorization"] = "Bearer " + key
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=headers)
        r = conn.getresponse()
        raw = r.read()
        conn.close()
        return "http", r.status, (js(raw.decode(errors="replace")) if raw else None)
    except (ssl.SSLError, OSError, http.client.HTTPException) as e:
        return "error", type(e).__name__, str(e)[:200]


def peer(host, cafile, crt=None, keyf=None, path="/peer/v1/ping", timeout=10):
    """A call on the peer port with a client certificate: ("http", status, text) or ("error", class, message)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.load_verify_locations(cafile)
    ctx.verify_mode = ssl.CERT_REQUIRED
    if crt:
        ctx.load_cert_chain(crt, keyf)
    try:
        conn = http.client.HTTPSConnection(host, 7400, context=ctx, timeout=timeout)
        conn.request("GET", path, headers={"X-NCA-Daemon-Version": VERSION})
        r = conn.getresponse()
        raw = r.read(300).decode(errors="replace")
        conn.close()
        return "http", r.status, raw[:120]
    except (ssl.SSLError, OSError, http.client.HTTPException) as e:
        return "error", type(e).__name__, str(e)[:200]


def refused(res):
    """True when a peer or API call did not succeed: an error at the TLS layer or a 4xx answer."""
    return res[0] == "error" or (res[0] == "http" and res[1] in (401, 403, 410))


def short(res):
    return f"{res[0]} {res[1]} {str(res[2])[:90]}"


def invite_token(leader, role):
    rc, d, e = nca(leader, "machine", "invite", "--role", role)
    assert rc == 0 and isinstance(d, dict), f"invite failed on {leader}"
    return d["value"]


def join(m, leader, role):
    """m joins the cluster of `leader` with a fresh token (never stored). Returns the machine ID."""
    token = invite_token(leader, role)
    rc, d, e = nca(m, "join", "--peer", f"{ip(leader)}:7400", "--token-stdin", "--advertise", f"{ip(m)}:7400", input=token + "\n")
    token = None
    return (d.get("machine") if isinstance(d, dict) else None), rc, e


def machines(leader):
    rc, d, _ = nca(leader, "machines")
    return {x["id"]: x for x in d["items"]} if rc == 0 and isinstance(d, dict) else {}


def active(leader, mid):
    return machines(leader).get(mid, {}).get("state") == "active"


def remove_machine(leader, mid):
    nca(leader, "machine", "drain", mid, "--timeout", "60s", timeout=120)
    rc, o, e = dx(leader, "nca", "machine", "remove", mid)
    return rc


def wipe(m):
    dx(m, "nca", "uninstall", "--purge")
    dx(m, "nca", "install")
    return wait_until(f"socket on {m}", lambda: dx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, 2)


def status_text(m):
    return dx(m, "nca", "status")[1]


def enrolled(m):
    return bool(re.search(r"^machine\s+0000", status_text(m), re.M)) and "no longer a member" not in status_text(m)


def pods(leader, app="web"):
    rc, d, _ = nca(leader, "app", "pods", app)
    return d["items"] if rc == 0 and isinstance(d, dict) else []


def ready_pods(leader, app="web"):
    return [p for p in pods(leader, app) if p.get("state") == "ready"]


def sql(m, db, query):
    rc, o, e = dx(m, "sqlite3", f"/var/lib/nca/{db}", query)
    return o.strip() if rc == 0 else None


def meta_epoch_of_backup(path):
    """authorization_epoch inside a backup file (64-byte trailer removed, copy opened read-only)."""
    data = open(path, "rb").read()[:-64]
    tmp = os.path.join(KEEP, "epoch-probe.db")
    key_file("epoch-probe.db", data)
    c = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
    try:
        r = c.execute("select value from state_meta where key='authorization_epoch'").fetchone()
        overlay = [x[0] for x in c.execute("select public_key from machine_overlay")]
    finally:
        c.close()
        os.remove(tmp)
    return (r[0] if r else 0), overlay


def authority_claim(path):
    return json.load(open(path))["claim"]


# ------------------------------------------------------------------------------------------------ steps
ENV = {}


def step_setup():
    phase("setup")
    ENV["old_key"] = open(os.path.join(WORK, "api_key")).read().strip()
    ENV["old_anchor"] = anchor_file(ENV["old_key"], "c1-anchor.pem")
    ms = machines("m1")
    check("C1 has three active machines (m1, m2 controllers, m3 worker)",
          len(ms) == 3 and all(m["state"] == "active" for m in ms.values()),
          {k: (v["role"], v["state"]) for k, v in ms.items()})
    rc, o, _ = dx("m1", "nca", "--json", "cluster", "status")
    ENV["cluster_id"] = js(o)["id"]
    ENV["secret"] = pysecrets.token_hex(16)
    rc, d, _ = nca("m1", "secret", "set", "sec-a", "--value-stdin", input=ENV["secret"])
    check("secret set on C1", rc == 0)
    spec = lambda scale: {"resources": [{"kind": "app", "spec": {
        "id": "web", "image": IMAGE, "port": 8080, "scale": scale, "reserved_cpu": 0.1, "reserved_memory": "32Mi",
        "stop_timeout": "1s", "health": "/",
        "command": ["sh", "-c", "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"],
        "env": {"S1": {"secret": "sec-a"}, "MARK": "web"}}}]}
    ENV["spec"] = spec
    key_file("dep3.json", json.dumps(spec(3)))
    push("m1", os.path.join(KEEP, "dep3.json"), "/root/dep3.json")
    rc, d, e = nca("m1", "deploy", "-f", "/root/dep3.json", "--wait", "240s", timeout=300)
    ok = wait_until("3 web pods ready on C1", lambda: len(ready_pods("m1")) == 3, 120)
    pm = sorted({p["machine_id"] for p in ready_pods("m1")})
    check("C1: web has 3 ready pods", ok and len(ready_pods("m1")) == 3, f"on machines {[x[-2:] for x in pm]}")
    # a read key of C1 (an ordinary credential that must be refused after the restore)
    rc, d, _ = nca("m1", "token", "create", "--scope", "read")
    rk = (d.get("value") or d.get("key") or d.get("api_key")) if isinstance(d, dict) else None
    ENV["old_read"] = rk
    check("C1: a read key was created", bool(rk))
    r0 = api(ip("m1"), rk, "GET", "/v3/apps", cafile=ENV["old_anchor"])
    check("control: the C1 read key is accepted by C1", r0[:2] == ("http", 200), short(r0)[:60])
    # identities of m1 (control) and m3 (worker), saved as scratch files
    ENV["id_m1"] = identity("m1", "m1")
    ENV["id_m2"] = identity("m2", "m2")
    ENV["id_m3"] = identity("m3", "m3old")
    ENV["ca1"] = ENV["id_m1"]["ca"]
    ENV["wca1"] = ENV["id_m3"]["wca"]
    ENV["fp_ca1"] = pem_fp(ENV["ca1"])
    ENV["fp_wca1"] = pem_fp(ENV["wca1"])
    # positive controls of the probes on C1
    r1 = peer(ip("m1"), ENV["ca1"], ENV["id_m3"]["crt"], ENV["id_m3"]["key"])
    check("control: the worker certificate of m3 is accepted on the peer port of C1 (/peer/v1/ping)", r1[:2] == ("http", 200), short(r1))
    r2 = api(ip("m1"), ENV["old_key"], "GET", "/v3/machines", cafile=ENV["old_anchor"])
    check("control: the C1 admin key is accepted by C1 with TLS verified against its own anchor", r2[:2] == ("http", 200), short(r2)[:60])
    rc, o, _ = dx("m1", "sh", "-c", "docker ps --format '{{.ID}} {{.Image}}' | grep busybox | head -1 | cut -d' ' -f1")
    cid = o.strip()
    rc, o, _ = dx("m1", "docker", "exec", cid, "sh", "-c", 'printf %s "$S1" | sha256sum')
    check("C1: the secret reaches a pod container with its exact value", o.split()[0] == sha(ENV["secret"].encode()), f"sha256 {o.split()[0][:12]}")
    ENV["k1pub"] = ENV["id_m1"]["wgpub"]
    ENV["k2pub"] = ENV["id_m2"]["wgpub"]
    ENV["k3pub"] = ENV["id_m3"]["wgpub"]


def step_backup():
    phase("backup")
    rc, o, e = dx("m1", "nca", "cluster", "backup", "--out", "/root/b0.db")
    check("B0 written by `nca cluster backup`", rc == 0, o.strip()[:60])
    rc, d, e = nca("m1", "cluster", "restore-authority", "--out", "/root/a0.json")
    check("A0 written by `nca cluster restore-authority`", rc == 0 and isinstance(d, dict), None)
    ENV["b0"] = pull("m1", "/root/b0.db", "b0.db")
    ENV["a0"] = pull("m1", "/root/a0.json", "a0.json")
    ENV["pin0"] = sha(open(ENV["a0"], "rb").read())
    check("A0's SHA-256 equals the one the command printed", d.get("sha256") == ENV["pin0"], ENV["pin0"][:12])
    e0, ov0 = meta_epoch_of_backup(ENV["b0"])
    c0 = authority_claim(ENV["a0"])
    ENV["epoch_b0"], ENV["epoch_a0"], ENV["ov_b0"], ENV["ov_a0"] = e0, c0["authorization_epoch"], ov0, c0["overlay_keys"]
    observe("epochs at the backup", f"B0 authorization_epoch {e0}, A0 authorization_epoch {c0['authorization_epoch']}, machine_high_water {c0['machine_high_water']}")
    check("B0 holds the tunnel key of m3 (K3) as a member key", ENV["k3pub"] in ov0, f"{len(ov0)} keys")


def step_cutover():
    phase("cutover")
    # a worker that joins after B0 and is removed again: its tunnel key K4 is unknown to B0 and A0
    mid4, rc, e = join("m5", "m1", "worker")
    ok = wait_until("m5 active", lambda: active("m1", mid4), 90)
    check("cutover: worker m5 joined C1 after B0 and is active", ok and bool(mid4), mid4)
    ok = wait_until("C1 registers the tunnel key of m5", lambda: sql("m1", "state.db", f"select count(*) from machine_overlay where machine='{mid4}'") == "1", 120, 3)
    check("cutover: C1 has registered the tunnel key K4 of m5 before it is removed", ok)
    ENV["id_m5"] = identity("m5", "w4")
    ENV["k4pub"] = ENV["id_m5"]["wgpub"]
    ENV["mid4"] = mid4
    check("K4 (m5's tunnel key) is not in B0", ENV["k4pub"] not in ENV["ov_b0"])
    # the worker identity and tunnel key of m3 are revoked: the nearest supported means is removal of the machine
    rc = remove_machine("m1", "0000000000000003")
    check("cutover: `nca machine drain` and `nca machine remove` of m3 succeed", rc == 0, rc)
    rc = remove_machine("m1", mid4)
    check("cutover: m5 is drained and removed again", rc == 0, rc)
    time.sleep(8)
    r = peer(ip("m1"), ENV["ca1"], ENV["id_m3"]["crt"], ENV["id_m3"]["key"])
    check("the revoked certificate of m3 is refused on the peer port of C1", refused(r), short(r))
    r = peer(ip("m2"), ENV["ca1"], ENV["id_m5"]["crt"], ENV["id_m5"]["key"])
    check("the revoked certificate of m5 is refused on the peer port of C1", refused(r), short(r))
    ret = sql("m1", "state.db", "select public_key from retired_overlay_key") or ""
    check("C1 lists K3 and K4 as retired tunnel keys", ENV["k3pub"] in ret.split() and ENV["k4pub"] in ret.split(), f"{len(ret.split())} retired keys")
    r = api(ip("m1"), ENV["old_key"], "GET", "/v3/machines", cafile=ENV["old_anchor"])
    check("the C1 admin key still works on C1 after the cutover", r[:2] == ("http", 200), short(r)[:60])
    # current records
    rc, o, _ = dx("m1", "nca", "cluster", "backup", "--out", "/root/b1.db")
    check("B1 (backup after the cutover) written", rc == 0)
    rc, d, _ = nca("m1", "cluster", "restore-authority", "--out", "/root/a1.json")
    ENV["b1"] = pull("m1", "/root/b1.db", "b1.db")
    ENV["a1"] = pull("m1", "/root/a1.json", "a1.json")
    ENV["pin1"] = sha(open(ENV["a1"], "rb").read())
    c1 = authority_claim(ENV["a1"])
    e1, _ = meta_epoch_of_backup(ENV["b1"])
    ENV["epoch_b1"], ENV["epoch_a1"] = e1, c1["authorization_epoch"]
    observe("epochs after the cutover", f"B1 {e1}, A1 {c1['authorization_epoch']}, A0 {ENV['epoch_a0']}, B0 {ENV['epoch_b0']}")
    check("the cutover moved the authorization epoch: A1 > A0 and B1 > A0", c1["authorization_epoch"] > ENV["epoch_a0"] and e1 > ENV["epoch_a0"],
          f"A0 {ENV['epoch_a0']}, B1 {e1}, A1 {c1['authorization_epoch']}")
    check("A1 lists K3 and K4 and A0 does not list K4", ENV["k3pub"] in c1["overlay_keys"] and ENV["k4pub"] in c1["overlay_keys"] and ENV["k4pub"] not in ENV["ov_a0"],
          f"A1 {len(c1['overlay_keys'])} keys, A0 {len(ENV['ov_a0'])} keys")
    # the authority of another cluster: m3 (wiped) becomes cluster X for a moment
    check("m3 wiped", wipe("m3"))
    rc, d, _ = nca("m3", "init", "--name", f"{P}-other", "--advertise", f"{ip('m3')}:7400")
    check("cluster X started on m3", rc == 0)
    d = None
    rc, d, _ = nca("m3", "cluster", "restore-authority", "--out", "/root/ax.json")
    ENV["ax"] = pull("m3", "/root/ax.json", "ax.json")
    ENV["pinx"] = sha(open(ENV["ax"], "rb").read())
    check("authority of cluster X exported", rc == 0 and authority_claim(ENV["ax"])["cluster"] != ENV["cluster_id"])
    check("m3 wiped again", wipe("m3"))


def surface(label):
    """What the machine m4 answers when it is not enrolled."""
    st = status_text("m4")
    r_api = api(ip("m4"), None, "GET", "/v3/info")
    r_peer = peer_nocert(ip("m4"))
    rc, o, _ = dx("m4", "sh", "-c", "ls -A /var/lib/nca | tr '\\n' ' '")
    files = o.strip()
    rc, o, _ = dx("m4", "sh", "-c", "ss -ltn 2>/dev/null | grep -c ':7400 ' || true")
    listeners = o.strip()
    return {"status": st, "api": r_api, "peer": r_peer, "files": files, "listeners": listeners}


def peer_nocert(host):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        conn = http.client.HTTPSConnection(host, 7400, context=ctx, timeout=6)
        conn.request("GET", "/peer/v1/ping", headers={"X-NCA-Daemon-Version": VERSION})
        r = conn.getresponse()
        return "http", r.status, r.read(100).decode(errors="replace")
    except (ssl.SSLError, OSError, http.client.HTTPException) as e:
        return "error", type(e).__name__, str(e)[:120]


def attempt(case, backup, authority, pin):
    """`nca init --restore` on m4 with the given inputs. Returns a dict; the key of a success stays in it."""
    args = ["init", "--name", CNAME, "--advertise", f"{ip('m4')}:7400", "--restore", f"/root/{backup}"]
    if authority:
        args += ["--restore-authority", f"/root/{authority}", "--restore-authority-sha256", pin]
    t0 = time.monotonic()
    rc, d, e = nca("m4", *args, timeout=200)
    dt = time.monotonic() - t0
    key = d.get("api_key") if isinstance(d, dict) else None
    msg = (e.strip().splitlines() or [""])[-1][:240] if rc != 0 else ""
    if rc != 0 and not msg and isinstance(d, str):
        msg = d.strip()[:240]
    return {"case": case, "rc": rc, "key": key, "msg": msg, "seconds": round(dt, 1), "init": d if rc == 0 and isinstance(d, dict) else None}


def refusal(case, label, backup, authority, pin):
    a = attempt(case, backup, authority, pin)
    s = surface(case)
    unenrolled = "machine" not in re.findall(r"^(\w+)\s", s["status"], re.M) and not enrolled("m4")
    refused_ok = a["rc"] != 0
    say(f"  {case}: exit {a['rc']} in {a['seconds']} s, message: {a['msg']!r}")
    say(f"  {case}: surface: api {short(s['api'])}; peer {short(s['peer'])}; files [{s['files']}]; listeners on 7400 {s['listeners']}")
    check(f"{label}: `nca init --restore` is refused (exit not 0)", refused_ok, f"exit {a['rc']}: {a['msg']}")
    if refused_ok:
        check(f"{label}: afterwards the machine is not enrolled and its API port answers nothing",
              unenrolled and s["api"][0] == "error" and s["peer"][0] == "error" and s["listeners"] == "0", f"api {short(s['api'])}; peer {short(s['peer'])}; listeners {s['listeners']}")
        check(f"{label}: nothing of a cluster is left in the data directory",
              not re.search(r"state\.db|raft\.db|\.restore-|snapshot\.db", s["files"]), s["files"])
    else:
        observe(f"{label}: ACTIVATED", f"api {short(s['api'])}; peer {short(s['peer'])}; status {s['status'].splitlines()[:6]}")
    a["surface"] = s
    if not refused_ok:
        a["key"] = None
        check(f"{label}: machine reset after an activation", wipe("m4"))
    return a


def step_refuse():
    phase("refuse")
    for f, n in ((ENV["b0"], "b0.db"), (ENV["b1"], "b1.db"), (ENV["a0"], "a0.json"), (ENV["a1"], "a1.json"), (ENV["ax"], "ax.json")):
        push("m4", f, f"/root/{n}")
    check("m4 is not enrolled before the attempts", not enrolled("m4"))
    refusal("missing", "no current record (--restore-authority absent)", "b0.db", None, None)
    refusal("stale-pin", "stale file A0 with the current pin of A1", "b0.db", "a0.json", ENV["pin1"])
    refusal("stale-newer", "stale file A0 with its own pin, backup B1 taken after the cutover", "b1.db", "a0.json", ENV["pin0"])
    refusal("other-cluster", "authority of another cluster, with its own pin", "b0.db", "ax.json", ENV["pinx"])
    refusal("pin-stale", "current file A1 with the pin of A0", "b0.db", "a1.json", ENV["pin0"])
    # a refused attempt must not leave the machine unable to restore with the right inputs: tested by the restore step
    # the stale-with-own-pin case on the older backup: recorded, no expectation
    a = attempt("stale-own-older", "b0.db", "a0.json", ENV["pin0"])
    s = surface("stale-own-older")
    observe("stale file A0 with its own pin and the older backup B0 (no expectation)",
            f"exit {a['rc']} in {a['seconds']} s; {a['msg'] or 'activated'}; api {short(s['api'])}; enrolled {enrolled('m4')}")
    ENV["stale_own_activated"] = a["rc"] == 0
    if a["rc"] == 0:
        ENV["stale_own_key"] = a["key"]
        a["key"] = None
        # does the stale-restored cluster refuse K4, which only A1 lists?
        ENV["stale_k4"] = k4_join("m4", "stale-own")
        observe("stale-own restore: a machine presenting K4 (retired after B0, known only to A1)", ENV["stale_k4"])
        wipe("m4")
        wipe("m5")


def k4_join(leader, label):
    """m5 (wiped) presents the retired key K4 at join: returns what the cluster did with its overlay identity."""
    wipe("m5")
    with open(ENV["id_m5"]["wg"], "rb") as f:
        dx("m5", "sh", "-c", "umask 077; cat > /var/lib/nca/overlay.key", input=f.read())
    mid, rc, e = join("m5", leader, "worker")
    time.sleep(25)
    rows = sql(leader, "state.db", f"select machine from machine_overlay where public_key='{ENV['k4pub']}'")
    rc2, o, _ = dx("m5", "wg", "show", "nca-wg", "public-key")
    same = o.strip() == ENV["k4pub"]
    peers = dx(leader, "wg", "show", "nca-wg", "peers")[1].split()
    return {"joined_as": mid, "state": machines(leader).get(mid, {}).get("state"), "m5_uses_K4": same,
            "overlay_rows_with_K4": rows, "K4_in_wg_peers": ENV["k4pub"] in peers, "join_exit": rc}


def step_restore():
    phase("restore")
    a = attempt("main", "b0.db", "a1.json", ENV["pin1"])
    check("restore: `nca init --restore` with B0, A1 and the SHA-256 of A1 exits 0 and prints an admin key", a["rc"] == 0 and bool(a["key"]), f"exit {a['rc']} in {a['seconds']} s {a['msg']}")
    if not a["key"]:
        raise SystemExit("restore failed")
    ENV["rkey"] = a["key"]
    ENV["r_ca_fp"] = a["init"].get("ca_fingerprint")
    ENV["r_mid"] = a["init"]["machine"]
    ENV["r_anchor"] = anchor_file(ENV["rkey"], "r-anchor.pem")
    ENV["fp_ca3"] = pem_fp(ENV["r_anchor"])
    ENV["r_idm4"] = None
    a["init"] = None
    r = api(ip("m4"), ENV["rkey"], "GET", "/v3/info", cafile=ENV["r_anchor"])
    check("restore: the restored cluster has the cluster ID of C1", r[:2] == ("http", 200) and (r[2] or {}).get("cluster_id") == ENV["cluster_id"], short(r)[:80])
    check("restore: the CA is a new one (neither the control CA nor the worker CA of C1)",
          ENV["fp_ca3"] not in (ENV["fp_ca1"], ENV["fp_wca1"]), f"C1 control {ENV['fp_ca1'][:12]}, C1 worker {ENV['fp_wca1'][:12]}, restored {ENV['fp_ca3'][:12]}")
    ok = wait_until("web ready on R", lambda: len(ready_pods("m4")) == 3, 120, 2)
    check("restore: the 3 pods of web are ready on the restored machine", ok, [p["machine_id"] for p in ready_pods("m4")])
    r = api(ip("m4"), ENV["rkey"], "GET", "/v3/machines", cafile=ENV["r_anchor"])
    ids = [m["id"] for m in (r[2] or {}).get("items", [])] if r[0] == "http" else []
    check("restore: only the restored machine is listed (none of the 4 machines of C1)", ids == [ENV["r_mid"]], ids)
    ENV["id_r4"] = identity("m4", "r4")
    ENV["r_ca"] = ENV["id_r4"]["ca"]
    # the restored cluster serves a worker: m3 (wiped) joins with a new token
    mid, rc, e = join("m3", "m4", "worker")
    ok = wait_until("m3 active in R", lambda: active("m4", mid), 90)
    check("restore: m3 (wiped) joins the restored cluster with a new token and is active", ok, mid)
    ENV["r_w"] = mid
    ENV["id_rw"] = identity("m3", "rw")
    # a retired tunnel key at join
    ENV["k4_main"] = k4_join("m4", "main")
    k = ENV["k4_main"]
    observe("main restore: a machine presenting K4 at join", k)
    check("retired tunnel key K4 (retired after B0, known only to A1) is not registered by the restored cluster: no overlay row, not a WireGuard peer",
          k["m5_uses_K4"] and not k["overlay_rows_with_K4"] and not k["K4_in_wg_peers"], k)
    rets = (sql("m4", "state.db", "select public_key from retired_overlay_key") or "").split()
    check("the restored cluster lists K1, K2, K3 and K4 as retired tunnel keys", all(x in rets for x in (ENV["k1pub"], ENV["k2pub"], ENV["k3pub"], ENV["k4pub"])), f"{len(rets)} retired keys")
    # remove the machine that presented K4 so that the next checks are unchanged
    mid5 = k["joined_as"]
    remove_machine("m4", mid5)
    time.sleep(5)


def current_checks(tag):
    phase(f"current identities ({tag})")
    r = api(ip("m4"), ENV["rkey"], "GET", "/v3/machines", cafile=ENV["r_anchor"])
    items = (r[2] or {}).get("items", []) if r[0] == "http" else []
    check(f"{tag}: the current admin key lists the machines (TLS verified against the anchor of the new key)", r[:2] == ("http", 200) and len(items) >= 2, f"{[m['id'][-2:] for m in items]}")
    r = peer(ip("m4"), ENV["r_ca"], ENV["id_rw"]["crt"], ENV["id_rw"]["key"])
    check(f"{tag}: the current worker certificate is accepted on the peer port (/peer/v1/ping)", r[:2] == ("http", 200), short(r))
    r = peer(ip("m4"), ENV["r_ca"], ENV["id_rw"]["crt"], ENV["id_rw"]["key"], path="/peer/v1/admin/v3/backup")
    check(f"{tag}: the current worker certificate is refused on the admin route behind the peer port", r[:2] == ("http", 403), short(r))
    r = api(ip("m4"), ENV["rkey"], "GET", "/v3/backup", cafile=ENV["r_anchor"])
    check(f"{tag}: the current admin key may take a backup", r[:2] == ("http", 200) or r[0] == "http" and r[1] == 200, short(r)[:50])
    pl = ready_pods("m4")
    check(f"{tag}: web has {len(pl)} ready pods (6 expected once scaled)", len(pl) >= 3, len(pl))


def step_workload():
    phase("workload on the restored cluster")
    key_file("dep6.json", json.dumps(ENV["spec"](6)))
    body = ENV["spec"](6)
    r = api(ip("m4"), ENV["rkey"], "POST", "/v3/deploy", body=body, cafile=ENV["r_anchor"])
    check("restored cluster: the current admin key deploys web with scale 6", r[0] == "http" and r[1] in (200, 201, 202), short(r)[:80])
    ok = wait_until("6 web pods ready", lambda: len(ready_pods("m4")) == 6, 150, 3)
    ps = ready_pods("m4")
    ms = sorted({p["machine_id"] for p in ps})
    check("restored cluster: 6 web pods ready on 2 machines (the restored machine and the rejoined worker)", ok and len(ms) == 2, f"{len(ps)} pods on {[m[-2:] for m in ms]}")
    # secret value inside a pod
    rc, o, _ = dx("m4", "sh", "-c", "docker ps --format '{{.ID}} {{.Image}}' | grep busybox | head -1 | cut -d' ' -f1")
    cid = o.strip()
    rc, o, _ = dx("m4", "docker", "exec", cid, "sh", "-c", 'printf %s "$S1" | sha256sum')
    check("restored cluster: the secret reaches a pod with its exact original value (vault key carried by the backup)", o.split()[0] == sha(ENV["secret"].encode()), f"sha256 {o.split()[0][:12]}")
    # overlay: a pod on the worker reaches a pod on the restored machine
    on_r = [p for p in ps if p["machine_id"] == ENV["r_mid"]]
    on_w = [p for p in ps if p["machine_id"] == ENV["r_w"]]
    if on_r and on_w:
        tgt = on_r[0]["addresses"][0]
        rc, o, _ = dx("m3", "sh", "-c", "docker ps --format '{{.ID}} {{.Image}}' | grep busybox | head -1 | cut -d' ' -f1")
        wcid = o.strip()
        rc, o, e = dx("m3", "docker", "exec", wcid, "wget", "-qO-", "-T", "5", f"http://{tgt}:8080/")
        check("overlay: a pod on the current worker reaches a pod on the restored machine over the tunnel (HTTP answer `ok`)", o.strip() == "ok", f"{tgt}: {o.strip()[:20]!r} {e.strip()[:60]}")
        tgt2 = on_w[0]["addresses"][0]
        rc, o, e = dx("m4", "docker", "exec", cid, "wget", "-qO-", "-T", "5", f"http://{tgt2}:8080/")
        check("overlay: and the other way round", o.strip() == "ok", f"{tgt2}: {o.strip()[:20]!r} {e.strip()[:60]}")
    else:
        check("overlay: pods on both machines", False, f"{len(on_r)} on R, {len(on_w)} on the worker")
    hs = dx("m4", "wg", "show", "nca-wg", "latest-handshakes")[1].split("\n")
    wgp = dx("m4", "wg", "show", "nca-wg", "peers")[1].split()
    hsd = {l.split()[0]: int(l.split()[1]) for l in hs if l.strip()}
    now = int(time.time())
    check("overlay: the restored machine holds a WireGuard peer for the current worker with a handshake in the last 150 s",
          ENV["id_rw"]["wgpub"] in hsd and 0 < now - hsd[ENV["id_rw"]["wgpub"]] < 150, f"peers {len(wgp)}, age {now - hsd.get(ENV['id_rw']['wgpub'], 0)} s")
    ENV["wg_peers_r"] = wgp


def rig(tag, keyname, pubkey):
    """Scratch WireGuard interface in m2's network namespace with a retired private key, towards R."""
    r_pub = ENV["id_r4"]["wgpub"] if False else dx("m4", "wg", "show", "nca-wg", "public-key")[1].strip()
    r_gw = None
    rc, o, _ = dx("m4", "sh", "-c", "ip -4 -o addr show nca0 | awk '{print $4}' | cut -d/ -f1")
    r_gw = o.strip().split()[0]
    with open(ENV[keyname], "rb") as f:
        dx("m2", "sh", "-c", "umask 077; cat > /root/rig.key", input=f.read())
    dx("m4", "sh", "-c", "rm -f /root/cap.txt")
    run(["docker", "exec", "-d", ctr("m4"), "sh", "-c", "timeout 17 tcpdump -nn -l -i eth0 'udp and port 51820' > /root/cap.txt 2>&1"])
    time.sleep(2)
    cmds = [
        "ip link del s48wg 2>/dev/null; true",
        "ip link add s48wg type wireguard",
        f"wg set s48wg private-key /root/rig.key listen-port 51899 peer {r_pub} endpoint {ip('m4')}:51820 allowed-ips {r_gw}/32 persistent-keepalive 1",
        "ip addr add 100.64.250.9/32 dev s48wg",
        "ip link set s48wg up",
        f"ip route add {r_gw}/32 dev s48wg src 100.64.250.9",
    ]
    for c in cmds:
        rc, o, e = dx("m2", "sh", "-c", c)
        if rc != 0:
            return {"error": f"{c}: {e.strip()[:100]}"}
    rc, o, e = dx("m2", "bash", "-c", f"for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo x > /dev/udp/{r_gw}/9; sleep 1; done; echo sent")
    time.sleep(2)
    hs = dx("m2", "wg", "show", "s48wg", "latest-handshakes")[1].split()
    tr = dx("m2", "wg", "show", "s48wg", "transfer")[1].split()
    dx("m2", "sh", "-c", "ip link del s48wg; rm -f /root/rig.key")
    time.sleep(8)
    cap = dx("m4", "cat", "/root/cap.txt")[1]
    out = len(re.findall(rf"{re.escape(ip('m2'))}\.51899 > {re.escape(ip('m4'))}\.51820", cap))
    back = len(re.findall(rf"{re.escape(ip('m4'))}\.51820 > {re.escape(ip('m2'))}\.51899", cap))
    peers = dx("m4", "wg", "show", "nca-wg", "peers")[1].split()
    return {"udp_sent": o.strip(), "handshake_ts": int(hs[1]) if len(hs) > 1 else None,
            "rx_tx_bytes": tr[1:3] if len(tr) > 2 else None, "initiations_at_R": out, "packets_from_R": back,
            "key_is_a_peer_of_R": pubkey in peers, "r_peers": len(peers)}


def retired_checks(tag):
    phase(f"retired credentials ({tag})")
    # the old administrator key
    r = api(ip("m4"), ENV["old_key"], "GET", "/v3/machines", cafile=ENV["old_anchor"])
    check(f"{tag}: the old admin key, with the trust anchor it carries (the old CA), cannot verify the restored cluster's server certificate", r[0] == "error" and "CERTIFICATE_VERIFY_FAILED" in r[2], short(r)[:110])
    r = api(ip("m4"), ENV["old_key"], "GET", "/v3/machines", cafile=None)
    check(f"{tag}: the old admin key is refused (401) even where the server certificate is not verified", r[:2] == ("http", 401), short(r)[:80])
    r = api(ip("m4"), ENV["old_read"], "GET", "/v3/apps", cafile=None)
    check(f"{tag}: the old read key is refused (401)", r[:2] == ("http", 401), short(r)[:80])
    r = peer(ip("m4"), ENV["r_ca"], ENV["id_m1"]["crt"], ENV["id_m1"]["key"])
    check(f"{tag}: the control certificate of m1 (chain of the retired control CA) is refused on the peer port", refused(r), short(r))
    r = peer(ip("m4"), ENV["r_ca"], ENV["id_m2"]["crt"], ENV["id_m2"]["key"])
    check(f"{tag}: the control certificate of m2 (retired control CA) is refused on the peer port", refused(r), short(r))
    r = peer(ip("m4"), ENV["r_ca"], ENV["id_m3"]["crt"], ENV["id_m3"]["key"])
    check(f"{tag}: the revoked worker certificate of m3 (retired worker CA) is refused on the peer port", refused(r), short(r))
    r = peer(ip("m4"), ENV["r_ca"], ENV["id_m5"]["crt"], ENV["id_m5"]["key"])
    check(f"{tag}: the revoked worker certificate of m5 (removed after B0) is refused on the peer port", refused(r), short(r))
    r = peer(ip("m4"), ENV["r_ca"], ENV["id_rw"]["crt"], ENV["id_rw"]["key"])
    check(f"{tag}: control: the current worker certificate is accepted on the same port by the same code", r[:2] == ("http", 200), short(r))
    for name, keyname, pubk in (("K3 (worker m3, in B0, revoked by the cutover)", "wg3", ENV["k3pub"]),
                                ("K4 (worker m5, joined after B0, removed)", "wg4", ENV["k4pub"]),
                                ("K1 (controller m1 of C1)", "wg1", ENV["k1pub"])):
        x = rig(tag, keyname, pubk)
        ok = ("error" not in x and x["initiations_at_R"] > 0 and x["packets_from_R"] == 0 and x["handshake_ts"] == 0
              and x["rx_tx_bytes"] is not None and x["rx_tx_bytes"][0] == "0" and not x["key_is_a_peer_of_R"])
        check(f"{tag}: the retired tunnel key {name}: initiations reach the restored machine, none is answered, no handshake, 0 bytes received", ok, x)


def step_logs():
    phase("logs")
    for m, name in (("m1", "c1"), ("m4", "restored")):
        rc, o, _ = dx(m, "sh", "-c", "journalctl -u nca --no-pager | grep 'audit action=' | sed 's/^.*nca::audit: //'")
        key_file(f"audit-{name}.log", o)
        with open(os.path.join(OUT, f"audit-{name}.log"), "w") as f:
            f.write(o)
    for m, name in (("m4", "restored"),):
        rc, o, _ = dx(m, "sh", "-c", "journalctl -u nca --no-pager | grep -iE 'restor|authority|left the cluster|overlay' | sed 's/^.*nca\\[[0-9]*\\]: //' | cut -c1-260 | tail -40")
        with open(os.path.join(OUT, f"daemon-{name}.log"), "w") as f:
            f.write(o)


def main():
    say(f"SEC-048 check, load {load()}, {time.strftime('%Y-%m-%d %H:%M:%S')}")
    step_setup()
    step_backup()
    step_cutover()
    ENV["wg3"] = ENV["id_m3"]["wg"]
    ENV["wg4"] = ENV["id_m5"]["wg"]
    ENV["wg1"] = ENV["id_m1"]["wg"]
    step_refuse()
    # m4 must be unenrolled for the restore; m5 is wiped by the K4 steps
    if enrolled("m4"):
        wipe("m4")
    step_restore()
    step_workload()
    current_checks("before restart")
    retired_checks("before restart")
    phase("restart of the restored daemon")
    rc, o, e = dx("m4", "systemctl", "restart", "nca")
    t0 = time.monotonic()
    ok = wait_until("R answers after the restart", lambda: api(ip("m4"), ENV["rkey"], "GET", "/v3/machines", cafile=ENV["r_anchor"])[:2] == ("http", 200), 120, 2)
    check("restart: the restored daemon answers the current admin key again", ok, f"{time.monotonic() - t0:.1f} s")
    ok = wait_until("6 pods ready", lambda: len(ready_pods("m4")) == 6, 120, 3)
    check("restart: web has 6 ready pods again", ok, len(ready_pods("m4")))
    ENV["id_rw"] = identity("m3", "rw")
    current_checks("after restart")
    retired_checks("after restart")
    step_logs()
    n = len(RESULTS)
    bad = [r for r in RESULTS if not r[1]]
    say(f"\n{n - len(bad)} of {n} statements hold, {len(bad)} fail; load {load()}")
    json.dump({"results": [{"name": a, "ok": b, "detail": str(c)} for a, b, c in RESULTS],
               "observed": [{"name": a, "detail": str(b)} for a, b in OBS]}, open(os.path.join(OUT, "results.json"), "w"), indent=1)
    for a, b, c in bad:
        say("FAILED: " + a)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
