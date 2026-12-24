#!/usr/bin/env python3
"""SEC-003: a revoked join token rejects retries (live fleet, host side).

    check.py OUT_DIR [--seeds 1-20] [--phases main,control,second]

after ``up.sh`` and ``enroll.py`` (five controllers m1..m5: 3 voters, 2 standbys; m6 and m7 idle, the joiners). The expectations are in
``expectations.md`` and were written before the counted run; this file implements them and changes none.
Standard library plus ``cryptography`` (for nothing but the relay); the SDK is the one of this clone (``sdk/python/src``).

Phases, each over the seeds (``random.Random("SEC-003/<seed>")``):
  main     m6 is the joiner. The first reply of ``POST /v3/join`` is read in full by a relay of this check and not delivered; the
           invite's token is revoked with ``tokens.revoke()`` through a drawn controller; the joiner retries through another
           controller (drawn among the 4 others, standbys included); its own ``nca join`` is the retry (see ``flavor``).
  control  the same sequence with no revocation: the retry enrols.
  second   m7 is the joiner, no relay: it joins and makes its first peer call; then its token is revoked; it stays active.
"main" and "second" run at the same time (two threads); "control" follows "main".

Nothing secret is printed or written under OUT_DIR: join tokens, the admin key and the keys of the disposable cluster stay in memory or in
``$LIVE_WORK/sec003-private`` (mode 0700, removed at the end).
"""
import concurrent.futures
import http.client
import json
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.path.join(REPO, "sdk", "python", "src"))
import restore_lib as R  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402

P, SUBNET, WORK = R.P, R.SUBNET, R.WORK
OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]
os.makedirs(OUT, exist_ok=True)
STORE = os.path.join(WORK, "sec003-private")
CAP = os.path.join(STORE, "cap")
LOG = open(os.path.join(OUT, "run.log"), "a", buffering=1)
ROWS = open(os.path.join(OUT, "seeds.jsonl"), "a", buffering=1)
CTRL = ["m1", "m2", "m3", "m4", "m5"]
JM, JS = "m6", "m7"
GW = f"{SUBNET}.1"
RESULTS = []  # (phase, seed, id, ok, text)
T0 = time.time()
LOCK = threading.Lock()
STATE = {}
FORBIDDEN_KEYS = {"machine_id", "cert.pem", "ca.pem", "worker_ca.pem", "ca.key", "worker_ca.key", "data_key", "cluster_id", "block",
                  "voters", "admin_sans", "advertise"}
SECRET_RE = re.compile(r"(ncaj_[A-Za-z0-9_=-]+|nca_[a-z0-9]+_[A-Za-z0-9_.=-]{12,}|-----BEGIN [A-Z ]+-----)")


def arg_value(name, default):
    return ARGS[ARGS.index(name) + 1] if name in ARGS else default


def seeds_arg():
    out = []
    for part in arg_value("--seeds", "1-20").split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


PHASES = arg_value("--phases", "main,control,second").split(",")


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(*a):
    line = f"[+{time.time() - T0:7.1f}s load {R.load()}] " + " ".join(str(x) for x in a)
    with LOCK:
        print(line, flush=True)
        LOG.write(line + "\n")


def check(phase, seed, cid, name, ok, detail=""):
    RESULTS.append((phase, seed, cid, bool(ok), name))
    say(("PASS " if ok else "FAIL ") + f"[{phase} {cid}] seed {seed}: " + name + (": " + str(detail) if detail != "" else ""))
    return bool(ok)


def scrub(text):
    return SECRET_RE.sub("<redacted>", text)


def iso(t=None):
    return time.strftime("%H:%M:%S", time.gmtime(t or time.time())) + f".{int(((t or time.time()) % 1) * 1000):03d}"


def mid(m):
    return f"{int(m[1:]):016d}"


# ---- the cluster ------------------------------------------------------------------------------------------------

def api_of(m):
    return R.Api(R.ip(m), STATE["key"])


def sdk_of(m):
    return Cluster(f"https://{R.ip(m)}:7400", api_key=STATE["key"])


def sh(m, script, timeout=120):
    rc, out, err = R.mx(m, "bash", "-c", script, timeout=timeout)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


def sql(m, q, db="state.db"):
    rc, out, err = R.mx(m, "sqlite3", "-readonly", f"/var/lib/nca/{db}", q, timeout=60)
    if rc:
        raise RuntimeError(f"sqlite3 on {m}: {err.decode(errors='replace')[:200]}")
    return out.decode().strip()


def topology():
    api = api_of("m1")
    st = api.get("/v3/cluster/status")
    ms = api.items("/v3/machines")
    return {"voters": sorted(st["voter_ids"]), "leader": st["leader_id"], "quorum": st["quorum_available"],
            "learners": sorted(x["id"] for x in ms if x.get("raft_role") == "learner"),
            "active": sorted(x["id"] for x in ms if x["state"] == "active" and x["id"] in {mid(m) for m in CTRL}), "count": len(ms)}


def machine_of(mid_):
    return {mid(m): m for m in CTRL}.get(mid_, mid_)


def view(m, iid, tid):
    """What controller ``m``'s state.db holds about the joiner's record and its token."""
    sel = f"(SELECT id FROM machine WHERE install_id='{iid}')"
    q = (f"SELECT 'row', id, joined, state, reachable, block, ifnull(token, '') FROM machine WHERE install_id='{iid}';"
         f"SELECT 'alloc', count(*) FROM allocation WHERE machine={sel};"
         f"SELECT 'ident', count(*) FROM machine_identity WHERE machine={sel};"
         f"SELECT 'joined_events', count(*) FROM event WHERE type='machine.joined' AND data LIKE '%'||{sel}||'%';"
         f"SELECT 'removed', count(*) FROM removed_machine WHERE install_id='{iid}';"
         f"SELECT 'token', count(*) FROM token WHERE id='{tid}';")
    out = {"rows": []}
    for line in sql(m, q).splitlines():
        f = line.split("|")
        if f[0] == "row":
            out["rows"].append({"id": f[1], "joined": int(f[2]), "state": f[3], "reachable": int(f[4]), "block": f[5], "token": f[6]})
        else:
            out[f[0]] = int(f[1])
    return out


def views(iid, tid):
    with concurrent.futures.ThreadPoolExecutor(5) as ex:
        return dict(zip(CTRL, ex.map(lambda m: view(m, iid, tid), CTRL)))


def api_views(record_id):
    """GET /v3/machines/{id} through every controller: (state, raft_role, allocated cpu, last_seen) or the status."""
    def one(m):
        try:
            st, b = api_of(m).call("GET", f"/v3/machines/{record_id}")
        except Exception as e:  # noqa: BLE001
            return {"error": repr(e)[:80]}
        if st != 200:
            return {"status": st}
        return {"state": b.get("state"), "raft_role": b.get("raft_role"), "allocated_cpu": b["resources"]["allocated"]["cpu"], "last_seen": b.get("last_seen")}
    with concurrent.futures.ThreadPoolExecutor(5) as ex:
        return dict(zip(CTRL, ex.map(one, CTRL)))


def token_ids_everywhere(tid):
    with concurrent.futures.ThreadPoolExecutor(5) as ex:
        return dict(zip(CTRL, ex.map(lambda m: int(sql(m, f"SELECT count(*) FROM token WHERE id='{tid}'")), CTRL)))


def invite(role, via):
    with sdk_of(via) as c:
        t = c.machines.invite(role=role, expires_in="1h", max_uses=1)
        return t.id, t.value


# ---- the joiner machine -------------------------------------------------------------------------------------------

def identity_keys(j):
    rc, out, _ = sh(j, "sqlite3 -readonly /var/lib/nca/local.db 'select key from identity order by key' 2>/dev/null")
    return sorted(out.split()) if rc == 0 else None


def disk_of(j):
    """What the joiner's disk holds: identity keys of local.db, the files of /var/lib/nca, files holding a PEM certificate."""
    files = sh(j, "find /var/lib/nca -type f | sort")[1].split()
    certs = sh(j, "grep -rla 'BEGIN CERTIFICATE' /var/lib/nca /etc/nca 2>/dev/null | sort")[1].split()
    rc, st = R.nca(j, "status")
    return {"identity_keys": identity_keys(j), "files": files, "files_with_certificate": certs,
            "initialised": st["local"].get("initialised") if rc == 0 and isinstance(st, dict) else None,
            "machine_id": st["local"].get("machine") if rc == 0 and isinstance(st, dict) else None}


def reset_joiner(j):
    sh(j, "iptables -F OUTPUT; systemctl is-active nca")
    sh(j, "nca uninstall --purge", 180)
    sh(j, "nca install", 180)
    if not R.wait_until(f"{j} socket", lambda: sh(j, "test -S /run/nca/nca.sock")[0] == 0, 90, every=1):
        raise RuntimeError(f"{j} has no socket after install")
    return disk_of(j)


def block_controllers(j):
    for m in CTRL:
        sh(j, f"iptables -A OUTPUT -d {R.ip(m)} -p tcp --dport 7400 -j REJECT --reject-with tcp-reset")


def counters(j):
    rc, out, _ = sh(j, "iptables -L OUTPUT -n -v -x")
    res = {}
    for line in out.splitlines():
        f = line.split()
        if len(f) >= 9 and f[2] in ("ACCEPT", "REJECT"):
            res.setdefault(f[8], {})[f[2]] = int(f[0])
    return res


class Join:
    """``nca --json join`` in the joiner machine, in a thread; the token is written to its stdin and forgotten."""

    def __init__(self, j, peer, token):
        self.j, self.rc, self.out, self.t_end = j, None, "", None
        self.t0 = time.time()
        cmd = f"nca --json join --peer {peer}:7400 --token-stdin --advertise {R.ip(j)}:7400"
        self.p = subprocess.Popen(["docker", "exec", "-i", R.ctr(j), "bash", "-c", cmd], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.p.stdin.write((token + "\n").encode())
        self.p.stdin.close()
        self.th = threading.Thread(target=self._wait, daemon=True)
        self.th.start()

    def _wait(self):
        out, err = self.p.communicate()
        self.rc, self.t_end = self.p.returncode, time.time()
        self.out = scrub((out + err).decode(errors="replace"))

    def wait(self, timeout):
        self.th.join(timeout)
        return self.rc is not None

    def kill(self):
        try:
            self.p.kill()
        except Exception:  # noqa: BLE001
            pass


def start_daemon(j):
    sh(j, "systemctl start nca")
    return R.wait_until(f"{j} socket", lambda: sh(j, "test -S /run/nca/nca.sock")[0] == 0, 90, every=1)


def stop_daemon(j):
    sh(j, "systemctl stop nca; pkill -KILL -x nca; sleep 0.5")


# ---- the relay ------------------------------------------------------------------------------------------------------

def identity_row(m, name):
    rc, out, _ = sh(m, f"sqlite3 /var/lib/nca/local.db \"select hex(value) from identity where key='{name}'\"")
    out = out.strip()
    return bytes.fromhex(out) if rc == 0 and out else None


def private_file(name, data):
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(STORE, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, data)
    os.close(fd)


def start_relay():
    os.makedirs(CAP, mode=0o700, exist_ok=True)
    private_file("ca.pem", identity_row("m1", "ca.pem"))
    private_file("ca.key.pem", identity_row("m1", "ca.key"))
    ready = os.path.join(STORE, "proxy.ready")
    if os.path.exists(ready):
        os.unlink(ready)
    out = open(os.path.join(STORE, "proxy.out"), "ab")
    STATE["proxy"] = subprocess.Popen([sys.executable, os.path.join(HERE, "proxy.py"), STORE, GW, R.ip("m1")], stdout=out, stderr=out, start_new_session=True)
    if not R.wait_until("relay", lambda: os.path.exists(ready), 30, every=0.3):
        raise RuntimeError("relay did not start")


def arm_relay(j, upstream):
    jip = R.ip(j)
    for name in (f"hold-{jip}", f"cut-done-{jip}", f"arm-cut-{jip}"):
        try:
            os.unlink(os.path.join(STORE, name))
        except OSError:
            pass
    for f in os.listdir(CAP):
        if f.endswith(f"-{jip}.json"):
            os.unlink(os.path.join(CAP, f))
    with open(os.path.join(STORE, f"upstream-{jip}"), "w") as f:
        f.write(R.ip(upstream))
    open(os.path.join(STORE, f"arm-cut-{jip}"), "w").close()


def disarm_relay(j):
    jip = R.ip(j)
    for name in (f"hold-{jip}", f"cut-done-{jip}", f"arm-cut-{jip}", f"upstream-{jip}"):
        try:
            os.unlink(os.path.join(STORE, name))
        except OSError:
            pass


def captured(j):
    """The recorded join exchange of joiner j: (request bytes, response bytes, cut flag, upstream) of the first /v3/join."""
    jip = R.ip(j)
    for f in sorted(os.listdir(CAP)):
        if f.endswith(f"-{jip}.json"):
            rec = json.load(open(os.path.join(CAP, f)))
            import base64
            for m in rec["messages"]:
                if " /v3/join " in m["request_line"]:
                    return base64.b64decode(m["request"]), base64.b64decode(m["response"]), rec["cut"], rec.get("upstream"), m
    return None


def replay(ctrl, raw_req):
    """The same join request, byte for byte (token included), to controller ``ctrl``: (status, parsed body or text, seconds)."""
    head, _, body = raw_req.partition(b"\r\n\r\n")
    headers = {}
    for line in head.split(b"\r\n")[1:]:
        k, _, v = line.partition(b":")
        if k.strip().lower() in (b"host", b"content-length", b"connection"):
            continue
        headers[k.strip().decode()] = v.strip().decode()
    ctx = ssl.create_default_context(cadata=R.ca_pem(STATE["key"]))
    c = http.client.HTTPSConnection(R.ip(ctrl), 7400, context=ctx, timeout=60)
    t = time.time()
    try:
        c.request("POST", "/v3/join", body=body, headers=headers)
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw), time.time() - t
        except ValueError:
            return r.status, raw.decode(errors="replace")[:200], time.time() - t
    finally:
        c.close()


def body_of(raw):
    return raw.partition(b"\r\n\r\n")[2]


def keys_of(o, path=""):
    out = set()
    if isinstance(o, dict):
        for k, v in o.items():
            out.add(k)
            out |= keys_of(v)
    elif isinstance(o, list):
        for v in o:
            out |= keys_of(v)
    return out


LEAK_KEYS = {"cert_pem", "ca_pem", "worker_ca_pem", "block", "machine", "control_plane", "ca_key_pem", "worker_ca_key_pem", "data_key",
             "voters", "seeds", "cluster_id"}


# ---- one seed of the main and the control phase -----------------------------------------------------------------

def plan(seed):
    rng = random.Random(f"SEC-003/{seed}")
    role = ["controller", "worker"][seed % 2]
    a = rng.choice(CTRL)
    b = rng.choice([m for m in CTRL if m != a])
    x = rng.choice(CTRL)
    return {"seed": seed, "role": role, "first_via": a, "retry_via": b, "revoke_via": x,
            "delay_before_revoke": round(rng.uniform(0, 1.5), 2), "delay_before_retry": round(rng.uniform(0, 2.0), 2),
            "remove_via": rng.choice(CTRL), "second_join_via": rng.choice(CTRL), "second_revoke_via": rng.choice(CTRL)}


def poll_not_joined(phase, seed, iid, tid, rid, rowsum, base_topo, period=10, total=60, t_start=None):
    """Looks at the record on every controller at 0, 10, ..., 60 s after t_start."""
    t_start = t_start or time.time()
    polls = []
    ok_rows = ok_api = ok_topo = ok_ev = ok_alloc = True
    for k in range(total // period + 1):
        wait = t_start + k * period - time.time()
        if wait > 0:
            time.sleep(wait)
        v = views(iid, tid)
        a = api_views(rid)
        topo = topology()
        for m in CTRL:
            r = v[m]["rows"]
            ok_rows &= len(r) == 1 and r[0]["joined"] == 0 and r[0]["id"] == rid
            ok_ev &= v[m].get("joined_events") == 0
            ok_alloc &= v[m].get("alloc") == 0
            ok_api &= a[m].get("state") == "joining" and a[m].get("allocated_cpu") == 0 and a[m].get("raft_role") in (None, "none", "")
        ok_topo &= topo["voters"] == base_topo["voters"] and topo["learners"] == base_topo["learners"]
        polls.append({"at": round(time.time() - t_start, 1), "joined": {m: v[m]["rows"][0]["joined"] if v[m]["rows"] else None for m in CTRL},
                      "api_state": {m: a[m].get("state") for m in CTRL}, "api_raft_role": {m: a[m].get("raft_role") for m in CTRL},
                      "alloc": {m: v[m].get("alloc") for m in CTRL}, "reachable": {m: v[m]["rows"][0]["reachable"] if v[m]["rows"] else None for m in CTRL}, "joined_events": {m: v[m].get("joined_events") for m in CTRL},
                      "voters": topo["voters"], "learners": topo["learners"]})
    return polls, {"rows": ok_rows, "api": ok_api, "topo": ok_topo, "events": ok_ev, "alloc": ok_alloc}


def run_main_or_control(phase, seed):
    pl = plan(seed)
    j, jip = JM, R.ip(JM)
    revoke = phase == "main"
    rec = {"phase": phase, "seed": seed, "plan": pl, "uptime_start": uptime()}
    say(f"--- {phase} seed {seed}: role {pl['role']}, first reply via {pl['first_via']}, retry via {pl['retry_via']}, revoke via {pl['revoke_via']}, "
        f"delays {pl['delay_before_revoke']} / {pl['delay_before_retry']} s")
    topo0 = topology()
    check(phase, seed, "S0", "5 controllers: 3 voters (m1-m3), 2 learners (m4, m5), all 5 active, quorum", topo0["voters"] == [mid(m) for m in CTRL[:3]]
          and topo0["learners"] == [mid(m) for m in CTRL[3:]] and len(topo0["active"]) == 5 and topo0["quorum"],
          {"leader": machine_of(topo0["leader"]), "machine_records": topo0["count"]})
    rec["leader_start"] = machine_of(topo0["leader"])
    disk0 = reset_joiner(j)
    rec["disk_fresh"] = disk0
    tid, token = invite(pl["role"], "m1")
    rec["token_id"] = tid
    block_controllers(j)
    arm_relay(j, pl["first_via"])
    flavor = "auto" if pl["retry_via"] in CTRL[:3] else "rerun"
    rec["flavor"] = flavor
    # ---- the first request, its reply dropped
    p1 = Join(j, GW, token)
    cut = R.wait_until("reply dropped", lambda: os.path.exists(os.path.join(STORE, f"cut-done-{jip}")), 90, every=0.1)
    t_cut = time.time()
    if not cut:
        check(phase, seed, "M1", "the first reply was read by the relay and not delivered", False, "no cut within 90 s")
        p1.kill()
        disarm_relay(j)
        ROWS.write(json.dumps(rec) + "\n")
        return
    cap = R.wait_until("capture", lambda: captured(j), 10, every=0.2)
    raw_req, raw_resp, was_cut, up, m0 = cap
    req = json.loads(body_of(raw_req))
    iid = req["install_id"]
    first = json.loads(body_of(raw_resp))
    rid, block = first["machine"], first["block"]
    has_keys = first.get("control_plane") is not None
    check(phase, seed, "M1", f"the first reply (200, {len(raw_resp)} bytes, {'with' if has_keys else 'without'} cluster keys) was read in full from {up} "
          f"and 0 bytes of it were delivered", was_cut and m0["delivered"] is False and m0["status_line"].split()[1] == "200" and up == R.ip(pl["first_via"])
          and has_keys == (pl["role"] == "controller"), {"upstream": up, "record": rid, "block": block})
    rec.update({"install_id": iid, "record": rid, "block": block, "cut_at": iso(t_cut), "first_status": m0["status_line"]})
    disk1 = disk_of(j)
    rec["disk_after_cut"] = disk1
    check(phase, seed, "M1", "right after the cut the joiner holds no certificate (no identity key of the join, no PEM certificate on disk)",
          not (set(disk1["identity_keys"] or []) & FORBIDDEN_KEYS) and not disk1["files_with_certificate"], {"identity_keys": disk1["identity_keys"]})
    if flavor == "rerun":
        stop_daemon(j)
        p1.wait(20)
        rec["first_join_exit"] = p1.rc
    time.sleep(pl["delay_before_revoke"])
    v1 = R.wait_until("record on every controller", lambda: (lambda v: v if all(len(v[m]["rows"]) == 1 for m in CTRL) else None)(views(iid, tid)), 20, every=0.3)
    check(phase, seed, "M2", "the registration is on all 5 controllers with joined = 0 and the block of the dropped reply, the token was charged (token row on all 5)",
          bool(v1) and all(v1[m]["rows"][0]["joined"] == 0 and v1[m]["rows"][0]["id"] == rid and v1[m]["rows"][0]["block"] == block and v1[m]["token"] == 1
                           and v1[m]["rows"][0]["token"] == tid for m in CTRL), {m: (v1[m]["rows"][0]["state"], v1[m]["rows"][0]["joined"]) for m in CTRL} if v1 else None)
    before = json.dumps(v1, sort_keys=True) if v1 else ""
    # ---- the revocation
    if revoke:
        t_rev0 = time.time()
        err = None
        try:
            with sdk_of(pl["revoke_via"]) as c:
                r = c.tokens.revoke(tid)
        except Exception as e:  # noqa: BLE001
            err, r = f"{type(e).__name__}: {scrub(str(e))[:160]}", "error"
        t_rev1 = time.time()
        gone = R.wait_until("token gone", lambda: (lambda t: t if not any(t.values()) else None)(token_ids_everywhere(tid)), 20, every=0.2)
        t_gone = time.time()
        with sdk_of(CTRL[(CTRL.index(pl["revoke_via"]) + 1) % 5]) as c:
            listed = tid in [t.id for t in c.tokens.list()]
        check(phase, seed, "M3", f"tokens.revoke(token_id) through {pl['revoke_via']} returned None in {t_rev1 - t_rev0:.2f} s; the token row is gone from the "
              f"state of all 5 controllers {t_gone - t_rev1:.2f} s later and absent from tokens.list()", err is None and r is None and bool(gone) and not listed,
              err or {"listed": listed})
        rec.update({"revoke_at": iso(t_rev1), "token_gone_everywhere_s": round(t_gone - t_rev1, 2)})
    else:
        t = token_ids_everywhere(tid)
        check(phase, seed, "C0", "no revocation: the token row is on all 5 controllers", all(t.values()), t)
    time.sleep(pl["delay_before_retry"])
    # ---- the retry through another controller
    t_rel = time.time()
    sh(j, f"iptables -I OUTPUT 1 -d {R.ip(pl['retry_via'])} -p tcp --dport 7400 -j ACCEPT")
    if flavor == "auto":
        done = p1.wait(90)
        retry = p1
    else:
        start_daemon(j)
        retry = Join(j, R.ip(pl["retry_via"]), token)
        done = retry.wait(90)
    t_end = retry.t_end or time.time()
    cnt = counters(j)
    out = retry.out
    rec.update({"retry_released_at": iso(t_rel), "retry_flavor": flavor, "retry_exit": retry.rc, "retry_seconds": round(t_end - t_rel, 2),
                "retry_output": out[:400], "iptables_counters": cnt, "relay_log_tail": open(os.path.join(STORE, "proxy.log")).read().splitlines()[-4:]})
    del token
    if retry.rc == 0:
        sh(j, "iptables -F OUTPUT")  # an enrolled daemon makes its first peer call to the voters
    reached_b = cnt.get(R.ip(pl["retry_via"]), {}).get("ACCEPT", 0) > 0
    if revoke:
        check(phase, seed, "M4", f"the joiner's retry ({'its own retry loop' if flavor == 'auto' else 'a new `nca join --peer`'}) reached {pl['retry_via']} "
              f"(packets let through to it: {cnt.get(R.ip(pl['retry_via']), {}).get('ACCEPT')}) and ended in {t_end - t_rel:.1f} s with a non-zero exit and `unauthenticated`",
              done and retry.rc not in (0, None) and "unauthenticated" in out.lower() and reached_b, {"rc": retry.rc, "out": out[:200]})
    else:
        check(phase, seed, "C1", f"the joiner's retry ({'its own retry loop' if flavor == 'auto' else 'a new `nca join --peer`'}) reached {pl['retry_via']} "
              f"(packets let through to it: {cnt.get(R.ip(pl['retry_via']), {}).get('ACCEPT')}) and ended in {t_end - t_rel:.1f} s with exit 0", done and retry.rc == 0 and reached_b, {"rc": retry.rc, "out": out[:200]})
    disk2 = disk_of(j)
    rec["disk_after_retry"] = disk2
    if revoke:
        check(phase, seed, "M5", "after the retry the joiner holds no certificate: no identity key of the join, no file with a PEM certificate, not initialised, no machine id",
              not (set(disk2["identity_keys"] or []) & FORBIDDEN_KEYS) and not disk2["files_with_certificate"] and disk2["initialised"] is False and not disk2["machine_id"],
              {"identity_keys": disk2["identity_keys"], "files": disk2["files"], "initialised": disk2["initialised"]})
        # the same request, byte for byte, to each controller at once
        with concurrent.futures.ThreadPoolExecutor(5) as ex:
            res = dict(zip(CTRL, ex.map(lambda m: replay(m, raw_req), CTRL)))
        bad = {}
        for m, (st, body, took) in res.items():
            leak = sorted(keys_of(body) & LEAK_KEYS) if isinstance(body, dict) else ["not json"]
            code = body.get("error", {}).get("code") if isinstance(body, dict) else None
            if st != 401 or code != "unauthenticated" or leak:
                bad[m] = (st, code, leak)
        rec["replays"] = {m: {"status": st, "code": (b.get("error", {}).get("code") if isinstance(b, dict) else None), "seconds": round(t, 3),
                              "keys": sorted(keys_of(b)) if isinstance(b, dict) else None} for m, (st, b, t) in res.items()}
        check(phase, seed, "M6", "the same request (same token, install_id and certificate request), sent at once to each of the 5 controllers, is `401 unauthenticated` from every one, "
              "with an error body and none of cert_pem, ca_pem, worker_ca_pem, block, machine, control_plane, voters, seeds, cluster_id",
              not bad, bad or {m: res[m][0] for m in CTRL})
        polls, ok = poll_not_joined(phase, seed, iid, tid, rid, None, topo0, t_start=t_end)
        rec["polls"] = polls
        after = views(iid, tid)
        check(phase, seed, "M7", "for 60 s after the refusal (7 looks, every 10 s) the record is on every controller with joined = 0, `joining` in the API, 0 allocations, no raft role, "
              "0 `machine.joined` events; voters and learners unchanged", all(ok.values()), ok)
        fields = ("id", "joined", "state", "block", "token")
        diff = {m: {k: (v1[m]["rows"][0][k], after[m]["rows"][0][k]) for k in fields if v1[m]["rows"][0][k] != after[m]["rows"][0][k]}
                for m in CTRL if v1 and after[m]["rows"] and any(v1[m]["rows"][0][k] != after[m]["rows"][0][k] for k in fields)}
        rec["reachable_before_after"] = {m: (v1[m]["rows"][0]["reachable"], after[m]["rows"][0]["reachable"]) for m in CTRL} if v1 else None
        check(phase, seed, "M8", "the stored record (id, joined, state, block, token) is the same on all 5 controllers before the retry and 60 s after it "
              f"(`reachable`, the leader's liveness view, is recorded apart: {rec['reachable_before_after']})",
              bool(v1) and not diff, diff)
        # clean up the record
        with sdk_of(pl["remove_via"]) as c:
            try:
                c.machines.remove(rid, force=True)
                rec["removed"] = True
            except Exception as e:  # noqa: BLE001
                rec["removed"] = f"{type(e).__name__}: {scrub(str(e))[:100]}"
    else:
        check(phase, seed, "C2", "after the retry the joiner holds the identity of the first registration: machine_id, cert.pem, ca.pem, worker_ca.pem on disk; "
              f"{'the cluster CA key too' if pl['role'] == 'controller' else 'no cluster CA key'}; the machine id and block equal those of the dropped reply",
              disk2["initialised"] is True and disk2["machine_id"] == rid and {"machine_id", "cert.pem", "ca.pem", "worker_ca.pem"} <= set(disk2["identity_keys"] or [])
              and (("ca.key" in disk2["identity_keys"]) == (pl["role"] == "controller")) and sh(j, "sqlite3 -readonly /var/lib/nca/local.db \"select value from identity where key='block'\"")[1].strip() == block,
              {"machine_id": disk2["machine_id"], "identity_keys": disk2["identity_keys"]})

        def enrolled():
            v = views(iid, tid)
            return v if all(len(v[m]["rows"]) == 1 and v[m]["rows"][0]["joined"] == 1 and v[m]["rows"][0]["state"] == "active" for m in CTRL) else None
        t_j0 = t_end
        vj = R.wait_until("record joined on every controller", enrolled, 60, every=1)
        t_j = time.time() - t_j0
        check(phase, seed, "C3", f"the record is joined and active on all 5 controllers {t_j:.1f} s after the retry ended, with the id of the first registration and exactly one row for the install id",
              bool(vj) and all(vj[m]["rows"][0]["id"] == rid for m in CTRL), {"seconds": round(t_j, 1)})
        rec["joined_after_s"] = round(t_j, 1)
        with sdk_of(pl["remove_via"]) as c:
            try:
                c.machines.remove(rid, force=True)
                rec["removed"] = True
            except Exception as e:  # noqa: BLE001
                rec["removed"] = f"{type(e).__name__}: {scrub(str(e))[:100]}"
        time.sleep(3)
    sh(j, "iptables -F OUTPUT")
    disarm_relay(j)
    rec["uptime_end"] = uptime()
    rec["leader_end"] = machine_of(topology()["leader"])
    ROWS.write(json.dumps(rec) + "\n")


# ---- the second control ------------------------------------------------------------------------------------------

def run_second(seed):
    phase = "second"
    pl = plan(seed)
    j = JS
    rec = {"phase": phase, "seed": seed, "plan": pl, "uptime_start": uptime()}
    say(f"--- second seed {seed}: role {pl['role']}, joins through {pl['second_join_via']}, revoked through {pl['second_revoke_via']}")
    topo0 = topology()
    rec["disk_fresh"] = reset_joiner(j)
    tid, token = invite(pl["role"], "m1")
    t0 = time.time()
    rc, body = R.nca(j, "join", "--peer", f"{R.ip(pl['second_join_via'])}:7400", "--token-stdin", "--advertise", f"{R.ip(j)}:7400", input=(token + "\n").encode(), timeout=200)
    del token
    rid = body.get("machine") if isinstance(body, dict) else None
    iid = sh(j, "sqlite3 -readonly /var/lib/nca/local.db \"select value from identity where key='install_id'\"")[1].strip()
    rec.update({"join_exit": rc, "join_seconds": round(time.time() - t0, 1), "record": rid, "install_id": iid})

    def enrolled():
        v = views(iid, tid)
        return v if all(len(v[m]["rows"]) == 1 and v[m]["rows"][0]["joined"] == 1 and v[m]["rows"][0]["state"] == "active" for m in CTRL) else None
    vj = R.wait_until("second: joined on every controller", enrolled, 60, every=1)
    check(phase, seed, "K1", f"the host joined (`nca join` exit {rc} in {rec['join_seconds']} s), made its first peer call: the record is joined = 1 and active on all 5 controllers",
          rc == 0 and bool(vj), "")
    if not vj:
        ROWS.write(json.dumps(rec) + "\n")
        return
    a0 = api_views(rid)
    ident0 = identity_keys(j)
    with sdk_of(pl["second_revoke_via"]) as c:
        t_r0 = time.time()
        try:
            r = c.tokens.revoke(tid)
            err = None
        except Exception as e:  # noqa: BLE001
            r, err = "error", f"{type(e).__name__}: {scrub(str(e))[:120]}"
        t_r1 = time.time()
    gone = R.wait_until("token gone", lambda: (lambda t: t if not any(t.values()) else None)(token_ids_everywhere(tid)), 20, every=0.2)
    check(phase, seed, "K2", f"tokens.revoke(token_id) through {pl['second_revoke_via']} returned None in {t_r1 - t_r0:.2f} s and the token row is gone from all 5 controllers",
          err is None and r is None and bool(gone), err or "")
    polls = []
    ok_rows = ok_api = ok_topo = True
    for k in range(7):
        wait = t_r1 + k * 10 - time.time()
        if wait > 0:
            time.sleep(wait)
        v = views(iid, tid)
        a = api_views(rid)
        topo = topology()
        for m in CTRL:
            r_ = v[m]["rows"]
            ok_rows &= len(r_) == 1 and r_[0]["joined"] == 1 and r_[0]["state"] == "active" and r_[0]["reachable"] == 1 and r_[0]["id"] == rid and v[m]["removed"] == 0
            ok_api &= a[m].get("state") == "active"
        ok_topo &= topo["voters"] == topo0["voters"] and topo["learners"] == topo0["learners"]
        polls.append({"at": round(time.time() - t_r1, 1), "state": {m: a[m].get("state") for m in CTRL}, "reachable": {m: v[m]["rows"][0]["reachable"] if v[m]["rows"] else None for m in CTRL},
                      "last_seen": a["m1"].get("last_seen")})
    check(phase, seed, "K3", "for 60 s after the revocation (7 looks, every 10 s) the record is joined = 1, `active` and reachable on every controller and in the API, never in removed_machine; voters and learners unchanged",
          ok_rows and ok_api and ok_topo, {"rows": ok_rows, "api": ok_api, "topo": ok_topo})
    seen = [p_["last_seen"] for p_ in polls if p_["last_seen"] is not None]
    ls0, ls1 = (seen[0] if seen else None), (seen[-1] if seen else None)
    check(phase, seed, "K4", f"the host is still heard from: last_seen of its record {ls0} at the first look that has one -> {ls1} at the last look (larger, and the last look is 60 s after the revocation), "
          "its own `nca status` says initialised with its machine id, none of its identity keys was removed (the daemon adds some with time)",
          ls0 is not None and ls1 is not None and ls1 > ls0 and polls[-1]["last_seen"] == ls1 and disk_of(j)["initialised"] is True and disk_of(j)["machine_id"] == rid
          and set(ident0 or []) <= set(identity_keys(j) or []) and {"machine_id", "cert.pem", "ca.pem"} <= set(identity_keys(j) or []),
          {"identity_before": ident0, "identity_after": identity_keys(j)})
    rec["polls"] = polls
    with sdk_of(pl["remove_via"]) as c:
        try:
            c.machines.remove(rid, force=True)
            rec["removed"] = True
        except Exception as e:  # noqa: BLE001
            rec["removed"] = f"{type(e).__name__}: {scrub(str(e))[:100]}"
    rec["uptime_end"] = uptime()
    ROWS.write(json.dumps(rec) + "\n")


# ---- the run ---------------------------------------------------------------------------------------------------------

def main():
    seeds = seeds_arg()
    key = R.read_key("admin")
    STATE["key"] = key
    say("commit", subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, cwd=REPO).stdout.strip(), "phases", PHASES, "seeds", seeds)
    say("uptime", uptime())
    topo = topology()
    say("topology", {"voters": topo["voters"], "learners": topo["learners"], "leader": machine_of(topo["leader"]), "count": topo["count"]})
    if "main" in PHASES or "control" in PHASES:
        start_relay()
    threads = []
    errors = []

    def guard(fn, *a):
        try:
            fn(*a)
        except Exception as e:  # noqa: BLE001
            import traceback
            errors.append(repr(e))
            say("EXCEPTION", fn.__name__, a, traceback.format_exc()[-1500:])

    def first_thread():
        for ph in ("main", "control"):
            if ph in PHASES:
                for s in seeds:
                    guard(run_main_or_control, ph, s)

    def second_thread():
        for s in seeds:
            guard(run_second, s)

    if "main" in PHASES or "control" in PHASES:
        threads.append(threading.Thread(target=first_thread))
    if "second" in PHASES:
        threads.append(threading.Thread(target=second_thread))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    final = topology()
    say("final topology", {"voters": final["voters"], "learners": final["learners"], "count": final["count"]})
    check("-", "-", "Z0", "at the end the cluster is the 5 controllers again: 3 voters, 2 learners, 5 machines", final["voters"] == topo["voters"] and final["learners"] == topo["learners"] and final["count"] == 5, "")
    try:
        STATE["proxy"].terminate()
    except Exception:  # noqa: BLE001
        pass
    shutil.rmtree(STORE, ignore_errors=True)
    say("uptime", uptime())
    summary()
    return 1 if errors or any(not r[3] for r in RESULTS) else 0


def summary():
    by = {}
    for phase, seed, cid, ok, name in RESULTS:
        d = by.setdefault((phase, cid), [0, 0])
        d[0 if ok else 1] += 1
    say("SUMMARY (phase, id: held, failed)")
    for k in sorted(by):
        say(f"  {k[0]:8s} {k[1]:3s} {by[k][0]:4d} {by[k][1]:4d}")
    n_fail = sum(1 for r in RESULTS if not r[3])
    say(("SOME EXPECTATIONS FAILED: " if n_fail else "ALL EXPECTATIONS HOLD: ") + f"{len(RESULTS) - n_fail} of {len(RESULTS)} hold, {n_fail} fail")


if __name__ == "__main__":
    sys.exit(main())
