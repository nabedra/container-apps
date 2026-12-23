#!/usr/bin/env python3
"""EDGE-201 on a live fleet (host side): join tokens default to 15 minutes and one use and are never unlimited.

    check.py OUT_DIR [--control] [--seed 201] [--phases setup,cal,D,T,live]

Run it after ``fleet.sh up`` with FLEET_SIZE=6 (``run.sh`` does that; FLEET_SIZE=3 and ``--control`` for the negative control).
``expectations.md`` is the text of the expectations, fixed before the first run. The record names an in-process cluster on the
real clock; it runs on the live cluster of 3 controllers (m1 m2 m3) with the idle machines m4 m5 m6 for the real ``nca join``
(INPROCESS.md). The clock is never changed.

Parts: setup, cal (the delay between the start of ``nca join`` and its request), D (default token, test joiner), T (2 s tokens
at 1.0 s and 2.5 s), then at one moment T0 the tokens of the live part (15 and 10 minutes) are issued, the matrix M, M+, L and S
run during the first minutes of the wait, and the five timed events of the live part run at their moments.

No token value, key or secret is printed or stored: values live in Python variables, ``nca join`` reads its token on stdin, every
stored text passes ``scrub``, and the raw log of requests has token ids, scopes, expiries and use counts only.
"""
import base64
import gzip
import http.client
import json
import os
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import restore_lib as R  # noqa: E402
import pcapx  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]
CONTROL = "--control" in ARGS
IDLE_ONLY = "--idle-only" in ARGS       # the quiet cluster alone: the Raft applied index and the tables sampled for 5 minutes, no request
MATRIX_ONLY = "--matrix-only" in ARGS   # set-up, quiet read, M, M+, L, S on the three controllers alone (no test-joiner machine records)
REUSE = "--reuse" in ARGS      # harness test only: the cluster of an earlier set-up (tag e) is used as it is
SCALE = 1.0                    # harness test only: every wait and every expiry of the live part times SCALE (1.0 in the counted run)
SEED = 201
PHASES = {"setup", "cal", "D", "T", "live", "R"}
for i, a in enumerate(ARGS):
    if a == "--seed":
        SEED = int(ARGS[i + 1])
    if a == "--phases":
        PHASES = set(ARGS[i + 1].split(","))
    if a == "--smoke-scale":
        SCALE = float(ARGS[i + 1])
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
RAW = open(os.path.join(OUT, "requests.jsonl"), "a", buffering=1)
RESULTS = []
T0_RUN = time.time()
CONTROLLERS = ["m1", "m2", "m3"]
JOINERS = ["m4", "m5", "m6"]
DB = "/var/lib/nca/state.db"
SCRUB = re.compile(r"(ncaj_[A-Za-z0-9_-]+|nca_tok_[A-Za-z0-9_-]{8,}|nca_v1\.[A-Za-z0-9._-]+)")
JOIN = {"join-as-worker": "worker", "join-as-controller": "controller"}
SCOPES = ["join-as-worker", "join-as-controller", "admin", "read", "infrastructure"]
OMIT = "__omit__"
EXP = [("omitted", OMIT), ("900000", 900000), ("3600000", 3600000), ("0", 0), ("-300000", -300000), ('"abc"', "abc"), ('"15m"', "15m")]
MU = [("omitted", OMIT), ("1", 1), ("3", 3), ("0", 0), ("-1", -1), ("True", True), ("1.5", 1.5)]
E_OK = {"omitted", "900000", "3600000"}
M_OK_JOIN = {"omitted", "1", "3"}
KEY = None
CTX = None
VERSION = None
STATE = {"fake_ip": 100, "volatile": set(), "leader": None}
ENV = {}


def scrub(s):
    return SCRUB.sub("[token]", str(s))


def loadavg():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def say(msg):
    LOG.write(f"[{time.time() - T0_RUN:8.1f}s load {loadavg()}] {scrub(msg)}\n")


def check(part, name, ok, detail=""):
    RESULTS.append({"part": part, "name": name, "ok": bool(ok), "detail": scrub(detail)[:400]})
    say(f"{'PASS' if ok else 'FAIL'} {part} {name}: {scrub(detail)[:400]}")
    return bool(ok)


def rawlog(rec):
    def strip(o):
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if k not in ("value", "bootstrap", "authorization")}
        if isinstance(o, list):
            return [strip(x) for x in o]
        return o
    RAW.write(scrub(json.dumps(strip(rec), default=str)) + "\n")


def ms(t):
    return int(round(t * 1000))


# ---------------------------------------------------------------------------------------------------- wire calls

def new_ctx(key):
    return ssl.create_default_context(cadata=R.ca_pem(key))


def headers_for(key, extra=None):
    h = {"Authorization": f"Bearer {key}", "X-NCA-API-Version": "3", "Accept": "application/json"}
    h.update(extra or {})
    return h


def open_conn(machine):
    c = http.client.HTTPSConnection(R.ip(machine), 7400, context=CTX, timeout=60)
    c.connect()
    return c


def send(conn, method, path, body=None, headers=None):
    """One request on an open connection. Returns (status, parsed body, t_send, t_answer, load at send)."""
    data = None if body is None else json.dumps(body).encode()
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = "application/json"
    load = loadavg()
    t_send = time.time()
    conn.request(method, path, body=data, headers=h)
    r = conn.getresponse()
    raw = r.read()
    t_ans = time.time()
    try:
        parsed = json.loads(raw) if raw else None
    except ValueError:
        parsed = raw.decode(errors="replace")[:300]
    return r.status, parsed, t_send, t_ans, load


def call(machine, method, path, body=None, key=None, extra=None, label=""):
    key = key or KEY
    c = open_conn(machine)
    try:
        h = headers_for(key, extra)
        st, parsed, t_send, t_ans, load = send(c, method, path, body, h)
    finally:
        c.close()
    code = parsed.get("error", {}).get("code") if isinstance(parsed, dict) else None
    epath = parsed.get("error", {}).get("path") if isinstance(parsed, dict) else None
    emsg = parsed.get("error", {}).get("message") if isinstance(parsed, dict) else None
    rawlog({"label": label, "machine": machine, "method": method, "path": path, "body": body, "status": st, "code": code, "error_path": epath,
            "message": emsg, "t_send": round(t_send, 3), "t_answer": round(t_ans, 3), "load": load, "answer": parsed if st < 300 else None})
    return {"status": st, "body": parsed, "code": code, "epath": epath, "message": emsg, "t_send": t_send, "t_answer": t_ans}


def issue(machine, scope, e=OMIT, m=OMIT, labels=None, confirm=True, label="", extra_body=None):
    """Issue a token on the wire: ``machines:invite`` for the join scopes, ``tokens`` for the others, then confirm.
    ``e`` and ``m`` are OMIT or a JSON value. The value of the token stays in the returned dict (never logged)."""
    if scope in JOIN:
        path, body = "/v3/machines:invite", {"role": JOIN[scope]}
    else:
        path, body = "/v3/tokens", {"scope": scope}
    if e is not OMIT:
        body["expires_in"] = e
    if m is not OMIT:
        body["max_uses"] = m
    if labels is not None:
        body["labels"] = labels
    body.update(extra_body or {})
    t_before = time.time()
    r = call(machine, "POST", path, body, extra={"Idempotency-Key": str(uuid.uuid4())}, label=label)
    t_after = r["t_answer"]
    r.update(t_before=t_before, t_after=t_after, request_body=body, confirm_status=None)
    b = r["body"] if isinstance(r["body"], dict) else {}
    if r["status"] == 201:
        r.update(id=b.get("id"), scope=b.get("scope"), value=b.get("value"), has_bootstrap=b.get("bootstrap") is not None,
                 expires_at=b.get("expires_at"), uses_left=b.get("uses_left"))
        if confirm:
            c = call(machine, "POST", f"/v3/tokens/{b['id']}:confirm", {}, extra={"Idempotency-Key": str(uuid.uuid4())}, label=label + " confirm")
            r["confirm_status"] = c["status"]
            r["confirm_body"] = c["body"]
            r["t_confirmed"] = c["t_answer"]
    return r


def bearer_of(value):
    body = value[len("ncaj_"):]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["bearer"]


# ---------------------------------------------------------------------------------------------------- the test joiner

def make_csr():
    k = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).sign(k, hashes.SHA256())
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def join_request(install_id):
    STATE["fake_ip"] += 1
    ip = f"{R.SUBNET}.{STATE['fake_ip']}"
    q = {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 10 << 30, "gpu": 0}
    return {"install_id": install_id,
            "info": {"hostname": f"edge201-{install_id[:8]}", "addresses": [ip], "advertise": f"{ip}:7400", "architecture": "x86_64",
                     "operating_system": "linux", "daemon_version": VERSION, "capacity": q, "allocatable": q, "labels": {}, "cell": None,
                     "ingress": False},
            "csr_pem": make_csr()}


def join_headers(value):
    return {"Authorization": f"Bearer {bearer_of(value)}", "Content-Type": "application/json", "X-NCA-API-Version": "3",
            "x-nca-daemon-version": VERSION, "Accept": "application/json"}


def test_join(machine, value, label="", conn=None, at=None):
    """``POST /v3/join`` with a fresh install id. ``conn`` (open) and ``at`` (absolute time) send it at a moment. Returns the answer
    reduced to what the checks need (no certificate, no key)."""
    install_id = str(uuid.uuid4())
    body = join_request(install_id)
    c = conn or open_conn(machine)
    try:
        if at is not None:
            sleep_until(at)
        st, parsed, t_send, t_ans, load = send(c, "POST", "/v3/join", body, join_headers(value))
    finally:
        c.close()
    ok = st == 200 and isinstance(parsed, dict)
    out = {"status": st, "code": parsed.get("error", {}).get("code") if isinstance(parsed, dict) else None,
           "message": re.sub(r"\s*\(request req_[0-9a-f]+\)", "", parsed.get("error", {}).get("message", "") if isinstance(parsed, dict) and "error" in parsed else ""),
           "machine": parsed.get("machine") if ok else None, "block": parsed.get("block") if ok else None, "install_id": install_id,
           "t_send": t_send, "t_answer": t_ans, "load": load, "load_end": loadavg(), "via": machine,
           "keys": sorted(parsed) if isinstance(parsed, dict) else []}
    rawlog({"label": label, "machine": machine, "method": "POST", "path": "/v3/join", "status": st, "code": out["code"], "message": out["message"],
            "machine_id": out["machine"], "block": out["block"], "install_id": install_id, "t_send": round(t_send, 3), "t_answer": round(t_ans, 3), "load": load})
    return out


def sleep_until(t_abs):
    while True:
        d = t_abs - time.time()
        if d <= 0:
            return
        time.sleep(d - 0.02 if d > 0.04 else 0.0005)


# ---------------------------------------------------------------------------------------------------- reading the state

def sql(c, query):
    rc, out, err = R.mx(c, "sqlite3", "-cmd", ".timeout 5000", "-readonly", "-separator", "|", DB, query, timeout=60)
    return [line.split("|") for line in out.decode(errors="replace").splitlines() if line]


def stored_token(c, tid):
    rows = sql(c, f"select id,role,scope,state,expires_at,uses_left,pending_until from token where id='{tid}'")
    if not rows:
        return None
    r = rows[0]
    num = lambda x: None if x == "" else int(x)  # noqa: E731
    return {"id": r[0], "role": r[1], "scope": r[2], "state": r[3], "expires_at": num(r[4]), "uses_left": num(r[5]), "pending_until": num(r[6])}


TABLE_SCRIPT = r"""
for t in $(sqlite3 -readonly /var/lib/nca/state.db "select name from sqlite_master where type='table' order by 1"); do
  printf '%s ' "$t"; sqlite3 -cmd '.timeout 5000' -readonly /var/lib/nca/state.db "select * from \"$t\"" | sha256sum | cut -c1-16
done
"""


def fp_one(c):
    rc, out, err = R.mx(c, "sh", input=TABLE_SCRIPT.encode(), timeout=120)
    d = {}
    for line in out.decode(errors="replace").splitlines():
        k, _, v = line.partition(" ")
        d[k] = v
    if rc or not d:
        d["__error__"] = f"rc {rc}"
    return d


def api_read(path, params=None):
    return R.Api(R.ip("m1"), KEY).items(path, params)


def snapshot():
    api = R.Api(R.ip("m1"), KEY)
    toks = sorted((t["id"], t["scope"], t.get("expires_at"), t.get("uses_left")) for t in api.items("/v3/tokens"))
    ev = api.items("/v3/events")
    ms_ = sorted((m["id"], m["state"], m["role"], m["address"]) for m in api.items("/v3/machines"))
    st = api.get("/v3/cluster/status")
    with ThreadPoolExecutor(3) as ex:
        fps = dict(zip(CONTROLLERS, ex.map(fp_one, CONTROLLERS)))
    return {"tokens": toks, "events": (len(ev), ev[-1]["id"] if ev else None), "machines": ms_,
            "status": (st.get("machine_count"), st.get("revision")), "fp": fps}


def compare(base, after):
    """List of (name, ok, detail) of the 'unchanged' family of reading 7."""
    out = [("tokens.list unchanged", after["tokens"] == base["tokens"], f"{len(after['tokens'])} tokens, was {len(base['tokens'])}"),
           ("events unchanged (count, last id)", after["events"] == base["events"], f"{after['events']} was {base['events']}"),
           ("machines unchanged", after["machines"] == base["machines"], f"{len(after['machines'])} machines, was {len(base['machines'])}"),
           ("cluster status unchanged (machine_count, revision)", after["status"] == base["status"], f"{after['status']} was {base['status']}")]
    for c in CONTROLLERS:
        a, b = after["fp"][c], base["fp"][c]
        diff = sorted(t for t in set(a) | set(b) if a.get(t) != b.get(t) and t not in STATE["volatile"])
        out.append((f"stored state of {c} unchanged ({len(a)} tables)", not diff, "changed tables: " + ",".join(diff[:8]) if diff else ""))
    return out


def stable_snapshot(tries=12):
    prev = snapshot()
    for n in range(tries):
        time.sleep(1.0)
        cur = snapshot()
        if all(ok for _, ok, _ in compare(prev, cur)):
            return cur
        prev = cur
    return prev


def leader():
    api = R.Api(R.ip("m1"), KEY)
    for mm in api.items("/v3/machines"):
        if mm.get("raft_role") == "leader":
            return "m" + str(int(mm["id"], 16))
    return None


# ---------------------------------------------------------------------------------------------------- gates, the fleet, the capture

def wait_quiet(tag, thresh=8.0, every=30, limit=1800):
    t0 = time.time()
    while True:
        l1 = float(open("/proc/loadavg").read().split()[0])
        if l1 < thresh:
            rec = {"tag": tag, "load1": l1, "waited_s": round(time.time() - t0, 1), "ran_anyway": False, "uptime": loadavg()}
            break
        if time.time() - t0 >= limit:
            rec = {"tag": tag, "load1": l1, "waited_s": round(time.time() - t0, 1), "ran_anyway": True, "uptime": loadavg()}
            break
        time.sleep(every)
    ENV.setdefault("gates", []).append(rec)
    say(f"load gate {rec}")
    return rec


def reset_one(m):
    rc, _, e = R.mx(m, "nca", "uninstall", "--purge", timeout=240)
    rc2, _, e2 = R.mx(m, "nca", "install", timeout=240)
    ok = R.wait_until(f"socket {m}", lambda: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 90, 1)
    return m, rc, rc2, bool(ok)


def reset_all(machines):
    with ThreadPoolExecutor(len(machines)) as ex:
        res = list(ex.map(reset_one, machines))
    return all(r[1] == 0 and r[2] == 0 and r[3] for r in res)


def bridge():
    out = subprocess.run(["docker", "network", "inspect", f"{R.P}-net", "--format", "{{.Id}}"], capture_output=True, text=True).stdout.strip()
    return "br-" + out[:12]


class Capture:
    """tcpdump (headers only, 200 bytes) of the cluster's bridge for the TCP port 7400 traffic of the given hosts."""

    def __init__(self, name, hosts):
        self.path = os.path.join(R.WORK, f"{name}.pcap")
        subprocess.run(["sudo", "rm", "-f", self.path])
        flt = "tcp port 7400 and (" + " or ".join(f"host {h}" for h in hosts) + ")"
        self.br = bridge()
        self.err = open(os.path.join(R.WORK, f"{name}.err"), "w")
        self.p = subprocess.Popen(["sudo", "tcpdump", "-i", self.br, "-nn", "-U", "-s", "200", "-w", self.path, flt], stderr=self.err)
        t = time.time()
        while time.time() - t < 10:
            if "listening" in open(self.err.name).read():
                break
            time.sleep(0.2)
        time.sleep(0.5)

    def stop(self):
        time.sleep(1.0)
        subprocess.run(["sudo", "pkill", "-INT", "-f", f"tcpdump -i {self.br}.*{self.path}"])
        self.p.wait(timeout=30)
        subprocess.run(["sudo", "chmod", "644", self.path])
        return pcapx.connections(self.path)


def join_cli(m, peer, value, label=""):
    """The real ``nca join`` on machine ``m`` through ``peer`` (token on stdin only). Returns rc, code, message, host moments."""
    t0 = time.time()
    load = loadavg()
    p = subprocess.run(["docker", "exec", "-i", R.ctr(m), "nca", "--json", "join", "--peer", f"{R.ip(peer)}:7400", "--token-stdin", "--advertise",
                        f"{R.ip(m)}:7400"], input=(value + "\n").encode(), capture_output=True, timeout=300)
    t1 = time.time()
    text = (p.stdout + p.stderr).decode(errors="replace").replace(value, "[token]")
    code = msg = machine = None
    try:
        body = json.loads(p.stderr.decode() or p.stdout.decode())
        if "error" in body:
            code, msg = body["error"].get("code"), body["error"].get("message")
        else:
            machine = body.get("machine")
            msg = json.dumps({k: v for k, v in body.items() if k in ("machine", "role")})
    except ValueError:
        msg = text.strip()
        m2 = re.match(r"error: ([a-z_]+):", msg)
        code = m2.group(1) if m2 else None
    msg = re.sub(r"\s*\(request req_[0-9a-f]+\)", "", scrub(msg or "")).strip()
    rec = {"machine": m, "peer": peer, "rc": p.returncode, "code": code, "message": msg[:300], "joined_machine": machine, "t0": t0, "t1": t1,
           "seconds": round(t1 - t0, 3), "load_start": load, "load_end": loadavg(), "label": label}
    rawlog({"label": "nca join " + label, **{k: v for k, v in rec.items() if k != "label"}})
    return rec


def match_conn(conns, m, t0, t1):
    """The connection of ``m`` to a controller (port 7400) that started inside [t0 - 0.2, t1]."""
    ip = R.ip(m)
    cand = [c for c in conns if c["client"].startswith(ip + ":") and c["t_syn"] is not None and t0 - 0.2 <= c["t_syn"] <= t1]
    cand = [c for c in cand if max((p[2] for p in c["packets"] if p[1] == "c2s"), default=0) >= 900]   # the join request is over 1 KB
    cand.sort(key=lambda c: c["t_syn"])
    return pcapx.summarize(cand[0]) if cand else None


# ---------------------------------------------------------------------------------------------------- setup

def setup():
    global KEY, CTX, VERSION
    rc, out, err = R.mx("m1", "nca", "--version")
    VERSION = out.decode().split()[-1]
    ENV["version"] = VERSION
    ENV["uptime_start"] = loadavg()
    KEY = R.read_key("e") if REUSE else R.init_cluster("m1", "edge201", "e")
    CTX = new_ctx(KEY)
    R.wait_until("socket", lambda: R.mx("m1", "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, 1)
    api = R.Api(R.ip("m1"), KEY)
    if not REUSE:
        for m in ("m2", "m3"):
            rc, body, sec = R.join(m, "m1", role="controller")
            check("setup", f"{m} joins as controller (exit 0)", rc == 0, f"rc {rc} {sec:.1f} s")
        ok = R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3 and R.machines_active(api, 3), 180, 2)
        check("setup", "3 voters and 3 active machines", bool(ok), "")
    time.sleep(3)
    STATE["leader"] = leader()
    ENV["leader_start"] = STATE["leader"]
    say(f"cluster up: leader {STATE['leader']}, version {VERSION}")


def log_idx(c):
    rows = sql(c, "select log_idx from applied")
    return int(rows[0][0]) if rows else None


def quiet_check():
    """Four reads of all tables of the 3 controllers, 10 s apart (30 s), on the idle cluster (reading 7); the Raft applied index of
    each controller is read with them."""
    reads, idx = [], []
    t_q = time.time()
    for i in range(4):
        reads.append(snapshot()["fp"])
        idx.append({c: log_idx(c) for c in CONTROLLERS})
        if i < 3:
            time.sleep(10)
    a, b = reads[0], reads[-1]
    vol = set()
    for x, y in zip(reads, reads[1:]):
        for c in CONTROLLERS:
            vol |= {t for t in set(x[c]) | set(y[c]) if x[c].get(t) != y[c].get(t)}
    ENV["idle_applied_index"] = {"seconds": round(time.time() - t_q, 1), "first": idx[0], "last": idx[-1]}
    STATE["volatile"] = vol
    ENV["volatile_tables"] = sorted(vol)
    ENV["n_tables"] = {c: len(a[c]) for c in CONTROLLERS}
    equal = all(a[CONTROLLERS[0]].get(t) == a[c].get(t) for c in CONTROLLERS for t in a[c] if t not in vol)
    check("setup", "the stored state of the idle cluster does not change in 30 s (all tables, 3 controllers)", not vol, f"volatile tables: {sorted(vol)}")
    ENV["controllers_equal"] = equal
    say(f"quiet check: tables {ENV['n_tables']}, volatile {sorted(vol)}, controllers equal {equal}")


# ---------------------------------------------------------------------------------------------------- the documented token

def expect_for(scope, e_name, m_name):
    if scope in JOIN:
        return e_name in E_OK and m_name in M_OK_JOIN
    return e_name in E_OK and m_name == "omitted"


def bad_fields(scope, e_name, m_name):
    f = []
    if e_name not in E_OK:
        f.append("expires_in")
    if not ((m_name in M_OK_JOIN) if scope in JOIN else (m_name == "omitted")):
        f.append("max_uses")
    return f


def documented(part, name, scope, e, m, r):
    """Reading 5 for an accepted call. e/m are wire values (OMIT or number)."""
    ok = True
    e_ms = 900000 if (scope in JOIN and e is OMIT) else (None if e is OMIT else e)
    if not check(part, f"{name}: HTTP 201, then confirm 200 and active", r["status"] == 201 and r["confirm_status"] == 200 and (r.get("confirm_body") or {}).get("active") is True,
                 f"status {r['status']} confirm {r['confirm_status']}"):
        return False
    ok &= check(part, f"{name}: scope", r["scope"] == scope, f"{r['scope']}")
    ok &= check(part, f"{name}: value present, bootstrap {'present' if scope in JOIN else 'not required'}", bool(r["value"]) and (r["has_bootstrap"] if scope in JOIN else True), "")
    want_uses = (1 if m is OMIT else m) if scope in JOIN else None
    ok &= check(part, f"{name}: uses_left", r["uses_left"] == want_uses, f"{r['uses_left']} want {want_uses}")
    if e_ms is None:
        ok &= check(part, f"{name}: no expiry", r["expires_at"] is None, f"{r['expires_at']}")
    else:
        issued = None if r["expires_at"] is None else r["expires_at"] - e_ms
        inside = issued is not None and ms(r["t_before"]) - 1 <= issued <= ms(r["t_after"]) + 1
        ok &= check(part, f"{name}: expires_at = issue time + {e_ms} ms (inside the host-clock bracket)", inside,
                    f"issue {issued}, bracket [{ms(r['t_before'])}, {ms(r['t_after'])}]")
    return ok


def listed_like(part, name, scope, r, listing):
    row = {t["id"]: t for t in listing}.get(r["id"])
    ok = row is not None and row["scope"] == scope and row.get("expires_at") == r["expires_at"] and row.get("uses_left") == r["uses_left"]
    return check(part, f"{name}: listed with the same scope, expires_at, uses_left", ok, f"{row}")


# ---------------------------------------------------------------------------------------------------- D: defaults

def part_D(rng):
    part = "D"
    tokens_for_cleanup = []
    L = STATE["leader"]
    # D1 default worker token
    via = rng.choice(CONTROLLERS)
    r = issue(via, "join-as-worker", label="D1 default worker", confirm=False)
    st = stored_token(L, r["id"]) if r["status"] == 201 else None
    c = call(via, "POST", f"/v3/tokens/{r['id']}:confirm", {}, extra={"Idempotency-Key": str(uuid.uuid4())}, label="D1 confirm")
    r["confirm_status"], r["confirm_body"] = c["status"], c["body"]
    documented(part, "D1 default worker invite (expires_in, max_uses omitted)", "join-as-worker", OMIT, OMIT, r)
    check(part, "D1: expires_at is 900000 ms after the issue moment, uses_left 1", r["uses_left"] == 1 and r["expires_at"] is not None, f"expires_at {r['expires_at']}")
    if st:
        created = st["pending_until"] - 300000
        d = (st["expires_at"] - 900000) - created
        check(part, "D1: stored row before the confirm: state inactive, expires_at and uses_left as answered",
              st["state"] == "inactive" and st["expires_at"] == r["expires_at"] and st["uses_left"] == 1, f"{st['state']} {st['expires_at']} {st['uses_left']}")
        check(part, "D1: expires_at - 900000 equals created_at (pending_until - 300000) within 50 ms", abs(d) <= 50, f"difference {d} ms (created_at {created}, expires_at {st['expires_at']})")
        ENV["D1_created_at_ms"] = created
        ENV["D1_expires_minus_created_ms"] = st["expires_at"] - created
    else:
        check(part, "D1: stored row read", False, "no row")
    api = R.Api(R.ip("m1"), KEY)
    listed_like(part, "D1", "join-as-worker", r, api.items("/v3/tokens"))
    tokens_for_cleanup.append(r["id"])
    # D1 default controller token (issue only)
    rc_ = issue(rng.choice(CONTROLLERS), "join-as-controller", label="D1 default controller")
    documented(part, "D1 default controller invite (expires_in, max_uses omitted)", "join-as-controller", OMIT, OMIT, rc_)
    tokens_for_cleanup.append(rc_["id"])
    # D2 first join, then the second one
    base = stable_snapshot()
    j1 = test_join(rng.choice(CONTROLLERS), r["value"], "D2 first join")
    check(part, "D2: first join with the default token answers 200 with a machine id and a block", j1["status"] == 200 and j1["machine"] and j1["block"], f"{j1['status']} machine {j1['machine']} block {j1['block']}")
    time.sleep(1.0)
    st2 = stored_token(L, r["id"])
    check(part, "D2: after the first join uses_left is 0 (stored row) and expires_at unchanged", st2 and st2["uses_left"] == 0 and st2["expires_at"] == r["expires_at"], f"{st2}")
    lst = {t["id"]: t for t in api.items("/v3/tokens")}
    check(part, "D2: after the first join uses_left is 0 (API list)", r["id"] in lst and lst[r["id"]].get("uses_left") == 0, f"{lst.get(r['id'])}")
    after1 = stable_snapshot()
    check(part, "D2: the first join added exactly one machine record", len(after1["machines"]) == len(base["machines"]) + 1, f"{len(base['machines'])} -> {len(after1['machines'])}")
    j2 = test_join(rng.choice(CONTROLLERS), r["value"], "D2 second join")
    check(part, "D2: a second join with the same token is refused (401 unauthenticated)", j2["status"] == 401 and j2["code"] == "unauthenticated", f"{j2['status']} {j2['code']}: {j2['message']}")
    check(part, "D2: the refusal says the token has no uses left", "no uses left" in j2["message"], j2["message"])
    check(part, "D2: the refusal carries no machine, block or certificate", not ({"machine", "block", "cert_pem"} & set(j2["keys"])), f"{j2['keys']}")
    time.sleep(1.0)
    after2 = snapshot()
    for n, ok, d in compare(after1, after2):
        check(part, f"D2 second join: {n}", ok, d)
    st3 = stored_token(L, r["id"])
    check(part, "D2: uses_left is still 0 after the refusal", st3 and st3["uses_left"] == 0, f"{st3}")
    # D3 max_uses=3
    r3 = issue(rng.choice(CONTROLLERS), "join-as-worker", m=3, label="D3 max_uses 3")
    documented(part, "D3 worker invite with max_uses 3", "join-as-worker", OMIT, 3, r3)
    tokens_for_cleanup.append(r3["id"])
    base3 = stable_snapshot()
    got = []
    for n in range(3):
        j = test_join(rng.choice(CONTROLLERS), r3["value"], f"D3 join {n + 1}")
        got.append(j)
        time.sleep(0.5)
        s = stored_token(L, r3["id"])
        check(part, f"D3: join {n + 1} answers 200 with a machine id and a block", j["status"] == 200 and j["machine"] and j["block"], f"{j['status']} {j['machine']} {j['block']}")
        check(part, f"D3: uses_left is {2 - n} after join {n + 1}", s and s["uses_left"] == 2 - n, f"{s and s['uses_left']}")
    check(part, "D3: the 3 joins got 3 distinct machine ids and 3 distinct blocks", len({j["machine"] for j in got}) == 3 and len({j["block"] for j in got}) == 3, f"{[j['machine'] for j in got]}")
    after3 = stable_snapshot()
    check(part, "D3: 3 machine records were added", len(after3["machines"]) == len(base3["machines"]) + 3, f"{len(base3['machines'])} -> {len(after3['machines'])}")
    j4 = test_join(rng.choice(CONTROLLERS), r3["value"], "D3 join 4")
    check(part, "D3: the 4th join is refused (401 unauthenticated, no uses left)", j4["status"] == 401 and j4["code"] == "unauthenticated" and "no uses left" in j4["message"], f"{j4['status']} {j4['code']}: {j4['message']}")
    time.sleep(1.0)
    after4 = snapshot()
    for n, ok, d in compare(after3, after4):
        check(part, f"D3 4th join: {n}", ok, d)
    ENV["D_tokens"] = tokens_for_cleanup
    for tid in tokens_for_cleanup:
        call(rng.choice(CONTROLLERS), "DELETE", f"/v3/tokens/{tid}", label="D cleanup")
    # SDK default invite
    code = ("import time as _t\nout = {}\n"
            "for role in ('worker', 'controller'):\n"
            "    t0 = _t.time(); t = cluster.machines.invite(role=role); t1 = _t.time()\n"
            "    out[role] = {'id': t.id, 'scope': t.scope, 'expires_ms': round(t.expires_at.timestamp() * 1000), 'uses_left': t.uses_left, 't0': t0, 't1': t1}\n"
            "    cluster.tokens.revoke(t.id)\n"
            "print(json.dumps(out))\n")
    rc, o, e = R.sdk(R.ip(rng.choice(CONTROLLERS)), KEY, code)
    try:
        sdk = json.loads(o.strip().splitlines()[-1])
    except (ValueError, IndexError):
        sdk = {}
    for role, scope in (("worker", "join-as-worker"), ("controller", "join-as-controller")):
        s = sdk.get(role)
        ok = bool(s) and s["scope"] == scope and s["uses_left"] == 1 and ms(s["t0"]) - 1 <= s["expires_ms"] - 900000 <= ms(s["t1"]) + 1
        check(part, f"D4 SDK machines.invite(role={role!r}) with no other argument: scope, uses_left 1, expires_at = issue + 15 min", ok, f"{s} stderr {scrub(e)[-100:]}")


# ---------------------------------------------------------------------------------------------------- T: 2 s tokens

def part_T(rng):
    part = "T"
    wait_quiet("T")
    ENV["T_uptime_start"] = loadavg()
    L = STATE["leader"]
    base = stable_snapshot()
    via = {k: rng.choice(CONTROLLERS) for k in ("worker", "admin", "read")}
    toks = {}
    toks["worker"] = issue(via["worker"], "join-as-worker", e=2000, m=2, label="T worker 2000")
    toks["admin"] = issue(via["admin"], "admin", e=2000, label="T admin 2000")
    toks["read"] = issue(via["read"], "read", e=2000, label="T read 2000")
    conns = {}
    for k in toks:
        for when in ("a", "b"):
            conns[(k, when)] = open_conn(via[k])
    res = {}
    threads = []

    def run(k, when, offset):
        r = toks[k]
        issue_s = (r["expires_at"] - 2000) / 1000.0
        at = issue_s + offset
        if k == "worker":
            out = test_join(via[k], r["value"], f"T worker +{offset}", conn=conns[(k, when)], at=at)
        else:
            sleep_until(at)
            st, body, t_send, t_ans, load = send(conns[(k, when)], "GET", "/v3/cluster/status", None, headers_for(r["value"]))
            conns[(k, when)].close()
            out = {"status": st, "code": body.get("error", {}).get("code") if isinstance(body, dict) else None, "t_send": t_send, "t_answer": t_ans, "load": load, "load_end": loadavg()}
            rawlog({"label": f"T {k} +{offset}", "machine": via[k], "method": "GET", "path": "/v3/cluster/status", "status": st, "code": out["code"], "t_send": round(t_send, 3), "t_answer": round(t_ans, 3), "load": load})
        out["issue_s"] = issue_s
        out["after_issue_send_ms"] = round((out["t_send"] - issue_s) * 1000, 1)
        out["after_issue_answer_ms"] = round((out["t_answer"] - issue_s) * 1000, 1)
        out["target_ms"] = int(offset * 1000)
        res[(k, when)] = out

    for k in toks:
        for when, off in (("a", 1.0), ("b", 2.5)):
            th = threading.Thread(target=run, args=(k, when, off))
            th.start()
            threads.append(th)
    for th in threads:
        th.join()
    ENV["T_timing"] = {f"{k}_{w}": {kk: vv for kk, vv in v.items() if kk in ("status", "code", "after_issue_send_ms", "after_issue_answer_ms", "target_ms", "load", "load_end")} for (k, w), v in res.items()}
    for k, label in (("worker", "worker token with expires_in 2000 (max_uses 2)"), ("admin", "admin key with expires_in 2000"), ("read", "read key with expires_in 2000")):
        a, b = res[(k, "a")], res[(k, "b")]
        check(part, f"T {label}: accepted at +1.0 s (sent at {a['after_issue_send_ms']} ms, answered at {a['after_issue_answer_ms']} ms after issue; load {a['load']})", a["status"] == 200, f"status {a['status']} {a['code']}")
        check(part, f"T {label}: refused at +2.5 s (sent at {b['after_issue_send_ms']} ms, answered at {b['after_issue_answer_ms']} ms after issue; load {b['load']})", b["status"] == 401 and b["code"] == "unauthenticated", f"status {b['status']} {b['code']}: {b.get('message')}")
        check(part, f"T {label}: both requests were sent within 150 ms of their target", abs(a["after_issue_send_ms"] - 1000) <= 150 and abs(b["after_issue_send_ms"] - 2500) <= 150, f"{a['after_issue_send_ms']} and {b['after_issue_send_ms']}")
    check(part, "T worker token: the refusal at +2.5 s says the token expired", "expired" in res[("worker", "b")]["message"], res[("worker", "b")]["message"])
    time.sleep(1.0)
    st = stored_token(L, toks["worker"]["id"])
    check(part, "T worker token: stored uses_left is 1 after the accepted join and the refusal (the refusal is the expiry)", st and st["uses_left"] == 1, f"{st}")
    after = stable_snapshot()
    check(part, "T worker token: exactly one machine record was added (by the join at +1.0 s)", len(after["machines"]) == len(base["machines"]) + 1, f"{len(base['machines'])} -> {len(after['machines'])}")
    ENV["T_uptime_end"] = loadavg()


# ---------------------------------------------------------------------------------------------------- M, M+, L, S

def part_M(rng):
    part = "M"
    combos = [(s, en, ev, mn, mv) for s in SCOPES for en, ev in EXP for mn, mv in MU]
    rng.shuffle(combos)
    rejected = [c for c in combos if not expect_for(c[0], c[1], c[3])]
    accepted = [c for c in combos if expect_for(c[0], c[1], c[3])]
    check(part, "matrix has 245 combinations (5 scopes x 7 x 7), at least 100", len(combos) == 245, f"{len(combos)}: {len(accepted)} documented, {len(rejected)} rejected predicted")
    check(part, "predicted counts: 27 documented, 218 rejected", len(accepted) == 27 and len(rejected) == 218, f"{len(accepted)} / {len(rejected)}")
    ids = []
    prev = stable_snapshot()
    blk0, idx0 = time.time(), {c: log_idx(c) for c in CONTROLLERS}
    n_ok = 0
    for i, (scope, en, ev, mn, mv) in enumerate(rejected):
        via = rng.choice(CONTROLLERS)
        name = f"{scope} expires_in={en} max_uses={mn}"
        r = issue(via, scope, e=ev, m=mv, label=f"M rejected via {via}")
        bad = bad_fields(scope, en, mn)
        ok = r["status"] == 400 and r["code"] == "invalid" and r["epath"] in bad
        n_ok += ok
        check(part, f"{name}: rejected as invalid (400, path {bad})", ok, f"{r['status']} {r['code']} path {r['epath']}: {r['message']} via {via}")
        after = snapshot()
        for n, okc, d in compare(prev, after):
            check(part, f"{name}: {n}", okc, d)
        prev = after
    ENV["M_rejected_ok"] = n_ok
    ENV["M_rejected_block"] = {"calls": len(rejected), "seconds": round(time.time() - blk0, 1), "applied_index_before": idx0, "applied_index_after": {c: log_idx(c) for c in CONTROLLERS}}
    for i, (scope, en, ev, mn, mv) in enumerate(accepted):
        via = rng.choice(CONTROLLERS)
        name = f"{scope} expires_in={en} max_uses={mn}"
        r = issue(via, scope, e=ev, m=mv, label=f"M documented via {via}")
        if documented(part, name, scope, ev, mv, r):
            listed_like(part, name, scope, r, api_read("/v3/tokens"))
        if r.get("id"):
            ids.append(r["id"])
    # M+ explicit null
    for scope in SCOPES:
        via = rng.choice(CONTROLLERS)
        r = issue(via, scope, e=None, m=None, label="M+ null")
        r2 = {**r, "request_body": r["request_body"]}
        documented("M+", f"{scope} expires_in=null max_uses=null", scope, OMIT, OMIT, r2)
        if r.get("id"):
            ids.append(r["id"])
    # L: labels
    prev = stable_snapshot()
    cases = [("join-as-worker", {"k": "v"}, True), ("join-as-worker", {}, True), ("join-as-controller", {}, True), ("admin", {}, True), ("read", {}, True),
             ("infrastructure", {}, True), ("join-as-controller", {"k": "v"}, False), ("admin", {"k": "v"}, False), ("read", {"k": "v"}, False),
             ("infrastructure", {"k": "v"}, False)]
    for scope, labels, accept in cases:
        via = rng.choice(CONTROLLERS)
        name = f"labels {labels} on {scope}"
        if not accept:
            r = issue(via, scope, labels=labels, label="L labels")
            check("L", f"{name}: rejected as invalid at labels", r["status"] == 400 and r["code"] == "invalid" and r["epath"] == "labels", f"{r['status']} {r['code']} {r['epath']}: {r['message']}")
            after = snapshot()
            for n, okc, d in compare(prev, after):
                check("L", f"{name}: {n}", okc, d)
            prev = after
    for scope, labels, accept in cases:
        if accept:
            via = rng.choice(CONTROLLERS)
            r = issue(via, scope, labels=labels, label="L labels")
            check("L", f"labels {labels} on {scope}: accepted (201, confirm 200)", r["status"] == 201 and r["confirm_status"] == 200, f"{r['status']} {r['code']} {r['epath']}: {r['message']}")
            if r.get("id"):
                ids.append(r["id"])
    for scope in ("join-as-worker", "join-as-controller"):
        prev = stable_snapshot()
        r = call(rng.choice(CONTROLLERS), "POST", "/v3/tokens", {"scope": scope}, extra={"Idempotency-Key": str(uuid.uuid4())}, label="L join scope on tokens")
        check("L", f"a {scope} token requested on POST /v3/tokens is refused invalid at scope", r["status"] == 400 and r["code"] == "invalid" and r["epath"] == "scope", f"{r['status']} {r['code']} {r['epath']}: {r['message']}")
        after = snapshot()
        for n, okc, d in compare(prev, after):
            check("L", f"{scope} on tokens: {n}", okc, d)
    ENV["M_token_ids"] = ids
    return ids


def part_S(rng):
    part = "S"
    prev = stable_snapshot()
    rej, acc = [], []
    # SDK joins: 2 roles x 7 x 7
    sdk_e_ok = {"omitted", "900000", "3600000", '"15m"'}
    sdk_e_ms = {"omitted": 900000, "900000": 900000 * 1000, "3600000": 3600000 * 1000, '"15m"': 900000}
    for role in ("worker", "controller"):
        for en, ev in EXP:
            for mn, mv in MU:
                good = en in sdk_e_ok and mn in M_OK_JOIN
                (acc if good else rej).append(("invite", role, en, ev, mn, mv))
    for scope in ("admin", "read", "infrastructure"):
        for en, ev in EXP:
            good = en in sdk_e_ok
            (acc if good else rej).append(("create", scope, en, ev, "omitted", OMIT))
    rng.shuffle(rej)
    rng.shuffle(acc)

    def snippet(cases, revoke):
        body = "cases = " + repr([(k, who, en, ev, mn, mv) for k, who, en, ev, mn, mv in cases]) + "\n"
        body += ("made = []\nfor kind, who, en, ev, mn, mv in cases:\n"
                 "    kw = {}\n"
                 "    if ev != '__omit__': kw['expires_in'] = ev\n"
                 "    if mv != '__omit__': kw['max_uses'] = mv\n"
                 "    t0 = time.time()\n"
                 "    try:\n"
                 "        t = cluster.machines.invite(role=who, **kw) if kind == 'invite' else cluster.tokens.create(scope=who, **kw)\n"
                 "        res = {'ok': True, 'id': t.id, 'scope': t.scope, 'expires_ms': None if t.expires_at is None else round(t.expires_at.timestamp() * 1000), 'uses_left': t.uses_left, 'has_value': bool(t.value)}\n"
                 "        made.append(t.id)\n"
                 "    except Exception as ex:\n"
                 "        res = {'ok': False, 'error': type(ex).__name__, 'code': getattr(ex, 'code', None)}\n"
                 "    res.update(kind=kind, who=who, en=en, mn=mn, t0=t0, t1=time.time())\n"
                 "    print(json.dumps(res))\n")
        if revoke:
            body += "for tid in made:\n    cluster.tokens.revoke(tid)\nprint(json.dumps({'revoked': len(made)}))\n"
        return body

    def run_sdk(cases, revoke):
        via = rng.choice(CONTROLLERS)
        rc, o, e = R.sdk(R.ip(via), KEY, snippet(cases, revoke))
        rows = []
        for line in o.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        return rows, rc, e

    rows, rc, e = run_sdk(rej, False)
    results = [r for r in rows if "kind" in r]
    check(part, f"SDK: {len(rej)} calls predicted refused ran", len(results) == len(rej), f"{len(results)} results, rc {rc} {scrub(e)[-120:]}")
    bad_ok = 0
    for r in results:
        nm = f"SDK {r['kind']}({r['who']}) expires_in={r['en']} max_uses={r['mn']}"
        okr = r["ok"] is False and r["error"] == "ValidationError" and r["code"] == "invalid"
        bad_ok += okr
        if not okr:
            check(part, f"{nm}: refused with ValidationError invalid", False, f"{r}")
    check(part, f"SDK: every one of the {len(rej)} refused calls raised ValidationError with code invalid", bad_ok == len(rej) and len(results) == len(rej), f"{bad_ok} of {len(rej)}")
    after = snapshot()
    for n, okc, d in compare(prev, after):
        check(part, f"SDK refused block: {n}", okc, d)
    rows, rc, e = run_sdk(acc, True)
    results = [r for r in rows if "kind" in r]
    check(part, f"SDK: {len(acc)} calls predicted documented ran", len(results) == len(acc), f"{len(results)} results, rc {rc} {scrub(e)[-120:]}")
    good = 0
    for r in results:
        want_scope = {"worker": "join-as-worker", "controller": "join-as-controller"}.get(r["who"], r["who"])
        if r["kind"] == "invite":
            want_ms = sdk_e_ms[r["en"]]
            want_uses = 1 if r["mn"] == "omitted" else int(r["mn"])
            okr = r["ok"] and r["scope"] == want_scope and r["uses_left"] == want_uses and ms(r["t0"]) - 1 <= r["expires_ms"] - want_ms <= ms(r["t1"]) + 1
        else:
            want_ms = None if r["en"] == "omitted" else sdk_e_ms[r["en"]]
            okr = r["ok"] and r["scope"] == want_scope and r["uses_left"] is None and ((r["expires_ms"] is None) if want_ms is None else ms(r["t0"]) - 1 <= r["expires_ms"] - want_ms <= ms(r["t1"]) + 1)
        good += bool(okr)
        if not okr:
            check(part, f"SDK {r['kind']}({r['who']}) expires_in={r['en']} max_uses={r['mn']}: documented token", False, f"{r}")
    check(part, f"SDK: every one of the {len(acc)} documented calls returned the documented token (scope, uses_left, expires_at)", good == len(acc) and len(results) == len(acc), f"{good} of {len(acc)}")
    # the SDK has no max_uses or labels on tokens.create, and refuses a join scope
    code = ("import inspect\nout = {}\n"
            "out['params'] = list(inspect.signature(cluster.tokens.create).parameters)\n"
            "for name, kw in (('join', {'scope': 'join-as-worker'}), ('max_uses', {'scope': 'admin', 'max_uses': 1}), ('labels', {'scope': 'admin', 'labels': {'a': 'b'}})):\n"
            "    try:\n        cluster.tokens.create(**kw); out[name] = 'accepted'\n"
            "    except Exception as ex:\n        out[name] = type(ex).__name__\n"
            "print(json.dumps(out))\n")
    rc, o, e = R.sdk(R.ip(rng.choice(CONTROLLERS)), KEY, code)
    try:
        info = json.loads(o.strip().splitlines()[-1])
    except (ValueError, IndexError):
        info = {}
    check(part, "SDK tokens.create has no max_uses and no labels parameter; a join scope is refused", info.get("join") == "ValidationError" and info.get("max_uses") == "TypeError" and info.get("labels") == "TypeError", f"{info}")
    ENV["S_counts"] = {"refused": len(rej), "documented": len(acc)}


# ---------------------------------------------------------------------------------------------------- cal

def part_cal(rng):
    part = "cal"
    cap = Capture("cal", [R.ip(m) for m in JOINERS])
    tok = issue(rng.choice(CONTROLLERS), "join-as-worker", label="cal token")
    call(rng.choice(CONTROLLERS), "DELETE", f"/v3/tokens/{tok['id']}", label="cal revoke")
    time.sleep(1.0)
    attempts = []
    for rnd in range(2):
        for m in JOINERS:
            peer = rng.choice(CONTROLLERS)
            attempts.append(join_cli(m, peer, tok["value"], label=f"cal {m} #{rnd + 1}"))
            time.sleep(0.5)
    conns = cap.stop()
    leads = {}
    for a in attempts:
        s = match_conn(conns, a["machine"], a["t0"], a["t1"])
        a["capture"] = s
        if s and s["t_request"]:
            leads.setdefault(a["machine"], []).append(s["t_request"] - a["t0"])
        check(part, f"calibration join on {a['machine']} (revoked token) refused as expected and seen in the capture", a["rc"] != 0 and a["code"] == "unauthenticated" and s is not None, f"rc {a['rc']} {a['code']} lead {None if not s else round(s['t_request'] - a['t0'], 3)} s")
    ENV["lead"] = {m: round(sum(v) / len(v), 3) for m, v in leads.items()}
    ENV["lead_all"] = {m: [round(x, 3) for x in v] for m, v in leads.items()}
    ENV["cal_attempts"] = [{k: v for k, v in a.items() if k != "label"} for a in attempts]
    say(f"lead (nca join start to request at the controller): {ENV['lead']}")
    ok = reset_all(JOINERS)
    check(part, "m4, m5, m6 are reset to a fresh install after the calibration", ok, "")


# ---------------------------------------------------------------------------------------------------- live

def live_issue(rng):
    """Issue A, B (default worker tokens) and C (admin key, 600000 ms) one after the other. Returns the records."""
    ea = OMIT if SCALE == 1.0 else int(900000 * SCALE)
    A = issue(rng.choice(CONTROLLERS), "join-as-worker", e=ea, label="live A default worker")
    B = issue(rng.choice(CONTROLLERS), "join-as-worker", e=ea, label="live B default worker")
    C = issue(rng.choice(CONTROLLERS), "admin", e=int(600000 * SCALE), label="live C admin 600000")
    for nm, r, sc in (("A", A, "join-as-worker"), ("B", B, "join-as-worker")):
        documented("live", f"token {nm} (default worker, no expires_in, no max_uses)", sc, ea, OMIT, r)
    documented("live", "key C (admin, expires_in 600000)", "admin", int(600000 * SCALE), OMIT, C)
    return A, B, C


def live_events(rng, A, B, C, cap):
    """Schedules the five timed events; returns a dict of results (filled by threads)."""
    part = "live"
    res = {}
    issue_s = {k: (v["expires_at"] - int(e * SCALE)) / 1000.0 for k, v, e in (("A", A, 900000), ("B", B, 900000), ("C", C, 600000))}
    peers = {k: rng.choice(CONTROLLERS) for k in ("J1", "J2", "J3")}
    via_c = rng.choice(CONTROLLERS)
    lead = ENV["lead"]
    plan = [(n, t, o * SCALE) for n, t, o in (("K1", "C", 599.0), ("K2", "C", 601.0), ("J1", "A", 899.0), ("J2", "A", 899.5), ("J3", "B", 901.0))]
    ENV["live_plan"] = {"issue_ms": {k: int(v * 1000) for k, v in issue_s.items()}, "peers": peers, "via_C": via_c, "lead": lead,
                        "events": [{"name": n, "token": t, "target_s_after_issue": o} for n, t, o in plan]}
    machine = {"J1": "m4", "J2": "m5", "J3": "m6"}

    def key_event(name, tokname, offset):
        at = issue_s[tokname] + offset
        sleep_until(at - 3.0)
        conn = open_conn(via_c)
        st_load = loadavg()
        sleep_until(at)
        st, body, t_send, t_ans, load = send(conn, "GET", "/v3/tokens", None, headers_for(C["value"]))
        conn.close()
        res[name] = {"kind": "key", "status": st, "code": body.get("error", {}).get("code") if isinstance(body, dict) else None, "t_send": t_send, "t_answer": t_ans,
                     "after_issue_send_s": round(t_send - issue_s[tokname], 3), "after_issue_answer_s": round(t_ans - issue_s[tokname], 3), "target_s": offset,
                     "load_send": load, "load_answer": loadavg(), "via": via_c}
        rawlog({"label": f"live {name}", "machine": via_c, "method": "GET", "path": "/v3/tokens", "status": st, "code": res[name]["code"], "t_send": round(t_send, 3), "t_answer": round(t_ans, 3), "load": load})

    def join_event(name, tokname, offset, tok):
        m = machine[name]
        start = issue_s[tokname] + offset - lead[m]
        sleep_until(start)
        r = join_cli(m, peers[name], tok["value"], label=name)
        r.update(kind="join", token=tokname, target_s=offset, start_after_issue_s=round(r["t0"] - issue_s[tokname], 3), end_after_issue_s=round(r["t1"] - issue_s[tokname], 3))
        res[name] = r

    threads = []
    for name, tokname, offset in plan:
        if name.startswith("K"):
            th = threading.Thread(target=key_event, args=(name, tokname, offset))
        else:
            th = threading.Thread(target=join_event, args=(name, tokname, offset, {"A": A, "B": B}[tokname]))
        th.start()
        threads.append(th)
    return res, threads, issue_s


def live_finish(res, issue_s, A, B, C, cap, base_machines):
    part = "live"
    conns = cap.stop()
    L = STATE["leader"]
    for name in ("J1", "J2", "J3"):
        r = res[name]
        tokname = r["token"]
        s = match_conn(conns, r["machine"], r["t0"], r["t1"])
        r["capture"] = None if not s else {
            "t_syn_after_issue_s": round(s["t_syn"] - issue_s[tokname], 3), "t_request_after_issue_s": round(s["t_request"] - issue_s[tokname], 3),
            "t_answer_after_issue_s": round(s["t_answer"] - issue_s[tokname], 3), "request_bytes": s["request_bytes"], "server": s["server"], "n_packets": s["n_packets"],
            "packets_after_issue_s": [(round(t - issue_s[tokname], 3), d, n) for t, d, n in s["packets"]]}
    ENV["live_results"] = {k: {kk: vv for kk, vv in v.items() if kk != "label"} for k, v in res.items()}
    k1, k2 = res["K1"], res["K2"]
    check(part, f"C (admin key, expires_in 600000): request sent {k1['after_issue_send_s']} s and answered {k1['after_issue_answer_s']} s after issue (target 599.0 s; load {k1['load_send']}) is accepted", k1["status"] == 200, f"status {k1['status']} {k1['code']}")
    check(part, f"C (admin key, expires_in 600000): request sent {k2['after_issue_send_s']} s and answered {k2['after_issue_answer_s']} s after issue (target 601.0 s; load {k2['load_send']}) is refused (401 unauthenticated)", k2["status"] == 401 and k2["code"] == "unauthenticated", f"status {k2['status']} {k2['code']}")
    check(part, "C: both requests left within 500 ms of their targets (599.0 s and 601.0 s)", abs(k1["after_issue_send_s"] - 599.0) <= 0.5 and abs(k2["after_issue_send_s"] - 601.0) <= 0.5, f"{k1['after_issue_send_s']} and {k2['after_issue_send_s']}")
    j1, j2, j3 = res["J1"], res["J2"], res["J3"]

    def at(r, key="t_request_after_issue_s"):
        return None if not r.get("capture") else r["capture"][key]
    check(part, f"A (default worker token): nca join on m4 reached the controller {at(j1)} s after issue (target 899.0 s) and answered at {at(j1, 't_answer_after_issue_s')} s (load {j1['load_start']}) exits 0", j1["rc"] == 0 and bool(j1["joined_machine"]), f"rc {j1['rc']} {j1['code']}: {j1['message']}")
    check(part, "A: the join request was seen in the capture", j1.get("capture") is not None, "")
    check(part, "A: the request of the accepted join reached the controller before 900.0 s after issue and within 500 ms of 899.0 s", at(j1) is not None and 898.5 <= at(j1) <= 899.5 and at(j1) < 900.0, f"{at(j1)}")
    check(part, f"A (default worker token): the second nca join with the same token, on m5, reached the controller {at(j2)} s after issue (target 899.5 s; load {j2['load_start']}) is refused", j2["rc"] != 0 and j2["code"] == "unauthenticated", f"rc {j2['rc']} {j2['code']}: {j2['message']}")
    check(part, "A: the second join's refusal is the use count (its request reached the controller before 900.0 s and the message says no uses left)", at(j2) is not None and at(j2) < 900.0 and "no uses left" in j2["message"], f"{at(j2)} {j2['message']}")
    check(part, f"B (fresh default worker token): nca join on m6 reached the controller {at(j3)} s after issue (target 901.0 s; load {j3['load_start']}) is refused (unauthenticated, expired)", j3["rc"] != 0 and j3["code"] == "unauthenticated" and "expired" in j3["message"], f"rc {j3['rc']} {j3['code']}: {j3['message']}")
    check(part, "B: the refused request reached the controller after 900.0 s and within 500 ms of 901.0 s", at(j3) is not None and 900.0 < at(j3) and abs(at(j3) - 901.0) <= 0.5, f"{at(j3)}")
    # state after
    time.sleep(2)
    sa = stored_token(L, A["id"])
    sb = stored_token(L, B["id"])
    check(part, "A: stored uses_left is 0 after the join at the end of the 15 minutes", sa and sa["uses_left"] == 0, f"{sa}")
    check(part, "B: stored uses_left is still 1 (the refusal is the expiry)", sb and sb["uses_left"] == 1, f"{sb}")
    api = R.Api(R.ip("m1"), KEY)
    R.wait_until("m4 listed active", lambda: len(api.items("/v3/machines")) >= base_machines + 1, 90, 2)
    now_m = api.items("/v3/machines")
    check(part, "exactly one machine was added by the three joins (m4)", len(now_m) == base_machines + 1, f"{base_machines} -> {len(now_m)}")
    st4 = R.nca("m4", "status")[1]
    st5 = R.nca("m5", "status")[1]
    st6 = R.nca("m6", "status")[1]
    init = lambda s: s.get("local", {}).get("initialised") if isinstance(s, dict) else None  # noqa: E731
    check(part, "m4 is initialised (enrolled) after the accepted join", init(st4) is True, f"{init(st4)}")
    check(part, "m5 and m6 are not initialised after their refusals", init(st5) is False and init(st6) is False, f"{init(st5)} {init(st6)}")
    ENV["live_machines_after"] = len(now_m)
    # audit lines on the controllers (timestamps of the accepted join)
    for c in CONTROLLERS:
        rc, o, e = R.mx(c, "sh", "-c", "journalctl -u nca --no-pager -o short-precise | grep 'audit action=\"machine.joined\"' | tail -3")
        for line in o.decode(errors="replace").splitlines():
            ENV.setdefault("audit_lines", []).append(f"{c}: " + scrub(line)[:260])
    ENV["leader_end"] = leader()
    ENV["uptime_end"] = loadavg()
    return conns


def part_live(rng):
    wait_quiet("live-start")
    cap = Capture("live", [R.ip(m) for m in JOINERS])
    base_machines = len(R.Api(R.ip("m1"), KEY).items("/v3/machines"))
    A, B, C = live_issue(rng)
    ENV["live_issue_uptime"] = loadavg()
    t_issue = time.time()
    res, threads, issue_s = live_events(rng, A, B, C, cap)
    ENV["live_T0_epoch"] = round(t_issue, 3)
    say(f"live part issued at {t_issue:.1f}; events at {ENV['live_plan']}")
    ids = []
    try:
        stable_ok = quiet_check_after_live_issue()
        ids += part_M(rng)
        part_S(rng)
        for tid in ids:
            call(rng.choice(CONTROLLERS), "DELETE", f"/v3/tokens/{tid}", label="M cleanup revoke")
        ENV["M_cleanup_revoked"] = len(ids)
    finally:
        ENV["matrix_done_after_issue_s"] = round(time.time() - t_issue, 1)
        say(f"matrix and SDK part done {ENV['matrix_done_after_issue_s']} s after the issue")
    for th in threads:
        th.join()
    live_finish(res, issue_s, A, B, C, cap, base_machines)


def quiet_check_after_live_issue():
    time.sleep(3)
    quiet_check()
    return True


def part_idle(seconds=300, every=2.0):
    """Harness characterisation: no request is sent. The applied index of the 3 controllers every 2 s, all tables every 20 s."""
    t_end = time.time() + seconds
    series, last_tables, changes = [], None, []
    n = 0
    while time.time() < t_end:
        t = time.time()
        idx = {c: log_idx(c) for c in CONTROLLERS}
        series.append((round(t, 2), idx))
        if n % 10 == 0:
            fps = snapshot()["fp"]["m1"]
            if last_tables is not None:
                changes.append((round(t, 2), sorted(k for k in fps if fps[k] != last_tables.get(k))))
            last_tables = fps
        n += 1
        time.sleep(max(0.0, every - (time.time() - t)))
    steps = [(a[0], a[1]["m1"], b[1]["m1"]) for a, b in zip(series, series[1:]) if a[1]["m1"] != b[1]["m1"]]
    ENV["idle"] = {"seconds": seconds, "samples": len(series), "index_first": series[0][1], "index_last": series[-1][1], "steps_m1": steps, "tables_changed_per_20s": changes}
    say(f"idle: applied index {series[0][1]} -> {series[-1][1]} in {seconds} s; steps of m1 {steps}")


# ---------------------------------------------------------------------------------------------------- R: real joins, default token

def part_R(rng):
    """Added after the first run (the second join of the live part reached the controller after the expiry): a default worker
    token, a real ``nca join`` on m5 that succeeds, then a real ``nca join`` on m6 with the same token that is refused, both within
    seconds of the issue, so that the refusal is the use count and not the expiry."""
    part = "R"
    wait_quiet("R")
    L = leader()
    api = R.Api(R.ip("m1"), KEY)
    base_n = len(api.items("/v3/machines"))
    r = issue(rng.choice(CONTROLLERS), "join-as-worker", label="R default worker token")
    documented(part, "R default worker token (no expires_in, no max_uses)", "join-as-worker", OMIT, OMIT, r)
    issue_s = (r["expires_at"] - 900000) / 1000.0
    peer1, peer2 = rng.choice(CONTROLLERS), rng.choice(CONTROLLERS)
    j1 = join_cli("m5", peer1, r["value"], "R first")
    j2 = join_cli("m6", peer2, r["value"], "R second")
    for nm, j in (("first", j1), ("second", j2)):
        j["start_after_issue_s"] = round(j["t0"] - issue_s, 3)
        j["end_after_issue_s"] = round(j["t1"] - issue_s, 3)
    ENV["R"] = {"first": {k: v for k, v in j1.items() if k != "label"}, "second": {k: v for k, v in j2.items() if k != "label"}, "peers": [peer1, peer2]}
    check(part, f"first real nca join (m5, via {peer1}, {j1['start_after_issue_s']} to {j1['end_after_issue_s']} s after issue, load {j1['load_start']}) exits 0 and enrols m5", j1["rc"] == 0 and bool(j1["joined_machine"]), f"rc {j1['rc']} {j1['code']}: {j1['message']}")
    check(part, f"second real nca join (m6, via {peer2}, {j2['start_after_issue_s']} to {j2['end_after_issue_s']} s after issue, load {j2['load_start']}) with the same token is refused (unauthenticated, no uses left)", j2["rc"] != 0 and j2["code"] == "unauthenticated" and "no uses left" in j2["message"], f"rc {j2['rc']} {j2['code']}: {j2['message']}")
    check(part, "both ran within 60 s of the issue (far from the expiry)", j2["end_after_issue_s"] < 60, f"{j2['end_after_issue_s']}")
    time.sleep(2)
    st = stored_token(L, r["id"])
    check(part, "uses_left of the token is 0 (stored row) and expires_at unchanged", st and st["uses_left"] == 0 and st["expires_at"] == r["expires_at"], f"{st}")
    lst = {t["id"]: t for t in api.items("/v3/tokens")}
    check(part, "uses_left of the token is 0 (API list)", r["id"] in lst and lst[r["id"]].get("uses_left") == 0, f"{lst.get(r['id'])}")
    R.wait_until("m5 listed", lambda: len(api.items("/v3/machines")) >= base_n + 1, 90, 2)
    n_after = len(api.items("/v3/machines"))
    check(part, "exactly one machine was added by the two joins", n_after == base_n + 1, f"{base_n} -> {n_after}")
    s5, s6 = R.nca("m5", "status")[1], R.nca("m6", "status")[1]
    ini = lambda s: s.get("local", {}).get("initialised") if isinstance(s, dict) else None  # noqa: E731
    check(part, "m5 is initialised and m6 is not", ini(s5) is True and ini(s6) is False, f"{ini(s5)} {ini(s6)}")
    call(rng.choice(CONTROLLERS), "DELETE", f"/v3/tokens/{r['id']}", label="R cleanup")


# ---------------------------------------------------------------------------------------------------- main

def main():
    rng = random.Random(SEED)
    ENV["seed"] = SEED
    ENV["control"] = CONTROL
    say(f"start: seed {SEED}, control {CONTROL}, phases {sorted(PHASES)}")
    setup()
    if IDLE_ONLY:
        part_idle()
        json.dump(RESULTS, open(os.path.join(OUT, "results.json"), "w"), indent=1)
        json.dump({k: (sorted(v) if isinstance(v, set) else v) for k, v in ENV.items()}, open(os.path.join(OUT, "env.json"), "w"), indent=1, default=str)
        return 0
    if "cal" in PHASES and not (CONTROL or MATRIX_ONLY):
        part_cal(rng)
    if "D" in PHASES and not (CONTROL or MATRIX_ONLY):
        part_D(rng)
    if "T" in PHASES and not (CONTROL or MATRIX_ONLY):
        part_T(rng)
    if CONTROL or MATRIX_ONLY:
        # The test joiner's machine records change by themselves for about a minute after they are made (reachable 1 -> 0, one
        # commit each), so the matrix runs first on the three controllers alone and D after it.
        quiet_check()
        ids = part_M(rng)
        part_S(rng)
        for tid in ids:
            call(rng.choice(CONTROLLERS), "DELETE", f"/v3/tokens/{tid}", label="M cleanup revoke")
        ENV["M_cleanup_revoked"] = len(ids)
        if CONTROL:
            part_D(rng)
    elif "live" in PHASES:
        part_live(rng)
    if "R" in PHASES and not (CONTROL or MATRIX_ONLY):
        part_R(rng)
    ENV["leader_end"] = ENV.get("leader_end") or leader()
    ENV["uptime_end"] = loadavg()
    json.dump(RESULTS, open(os.path.join(OUT, "results.json"), "w"), indent=1)
    json.dump({k: (sorted(v) if isinstance(v, set) else v) for k, v in ENV.items()}, open(os.path.join(OUT, "env.json"), "w"), indent=1, default=str)
    fails = [r for r in RESULTS if not r["ok"]]
    say(f"TOTAL {len(RESULTS)} checks, {len(fails)} fail")
    print(f"TOTAL {len(RESULTS)} checks, {len(fails)} fail")
    return 1 if fails else 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # noqa: BLE001
        import traceback
        say("EXCEPTION " + traceback.format_exc()[-1500:])
        json.dump(RESULTS, open(os.path.join(OUT, "results.json"), "w"), indent=1)
        json.dump({k: (sorted(v) if isinstance(v, set) else v) for k, v in ENV.items()}, open(os.path.join(OUT, "env.json"), "w"), indent=1, default=str)
        raise
    sys.exit(rc)
