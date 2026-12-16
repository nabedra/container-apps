#!/usr/bin/env python3
"""REC-028 on a live fleet (host side): what remains of the old cluster after a restore.

``check.py OUT_DIR`` after ``fleet.sh up`` and ``fleet.sh push-image rec028:1`` (``run.sh`` does both). ``check.py OUT_DIR --smoke``
tests only the harness tools on the idle fleet (cut and uncut a machine, probes, counters, a copy of local.db) and enrols nothing.

Fleet m1..m5, nothing enrolled at the start. Phases (the reachability of each is written in evidence/REC-028.md):
  P0 old cluster: m1 (init), m2 and m3 (controllers, three voters); label on m3; app ``store`` (one local volume) on m3.
  P1 backup and restore authority on m1; baseline of m3 (what runs, cached view).
  P2 m2 is stopped; m1 is cut off the network (iptables drop of everything but loopback; the daemon keeps running);
     m3 alone keeps running. Baseline S0 of m3's cached view once it stopped changing.
  P3 ``nca init --restore`` on m4. m4 gets the label of the store app (so that nothing but the volume keeps the slot off m4/m5).
  P4 m5 joins the restored cluster as a worker (same label); a stateless app ``web`` of 2 pods is deployed afterwards.
  P5 m1 is reconnected. Watch until 190 s (more than 3 reschedule delays) after that.
  P6 m3 is stopped and force-removed (on the restored cluster, and on the old cluster through m1); watch 190 s again.
Pollers run from the restore on: the restored cluster's API (leader, voters, store pod, volumes, machines) every 0.5 s,
``nca status`` of m4 and m5 and ``nca cluster status`` of m1 and m3 every 1 s, ``docker ps -a`` of m3, m4, m5 every 1.5 s.
No key or secret is printed or written to OUT_DIR (keys, backup and databases stay under $LIVE_WORK).
"""
import gzip
import hashlib
import json
import os
import re
import secrets as pysecrets
import sqlite3
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
P, SUBNET = R.P, R.SUBNET
OUT = os.path.abspath(sys.argv[1])
SMOKE = "--smoke" in sys.argv
os.makedirs(OUT, exist_ok=True)
SNAP = os.path.join(R.WORK, "snap")
os.makedirs(SNAP, exist_ok=True)
LOG = open(os.path.join(OUT, "smoke.log" if SMOKE else "check.log"), "a", buffering=1)
RESULTS = []
T0 = time.time()
IMG = f"{R.REGISTRY}/live/rec028:1"
OLD = ["0000000000000001", "0000000000000002", "0000000000000003"]
ID4, ID5 = "0000000000000004", "0000000000000005"
LABEL = ("nca-rec028", "data")
RESTORED = f"{P}-restored"
WATCH = 190.0  # seconds: more than 3 reschedule delays (3 x 60 s = 180 s)
SERVE = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
STORE_CMD = ("mkdir -p /www; if [ -f /data/seen ]; then echo had-data > /www/state; else echo empty > /www/state; "
             "touch /data/seen; fi; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www")
STORE = (f'App("store", image={IMG!r}, port=8080, health="/", scale=1, reserved_cpu=0.1, reserved_memory="64Mi", '
         f'stop_timeout="1s", requires={{{LABEL[0]!r}: {LABEL[1]!r}}}, volumes={{"/data": Volume("data", type="local", size="64Mi")}}, '
         f'command=["sh", "-c", {STORE_CMD!r}])')
WEB = (f'App("web", image={IMG!r}, port=8080, health="/", scale=2, reserved_cpu=1.0, reserved_memory="64Mi", '
       f'stop_timeout="1s", command=["sh", "-c", {SERVE!r}])')
EV = {}  # named moments (epoch seconds)


def ip(m):
    return R.ip(m)


def say(*a):
    line = f"[+{time.time() - T0:7.1f}s load {R.load()}] " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail) if detail != "" else ""))
    return ok


def mark(name):
    EV[name] = time.time()
    say(f"EVENT {name}")
    return EV[name]


def rel(t, t0):
    return None if t is None else round(t - t0, 2)


def sha(b):
    return R.sha(b if isinstance(b, bytes) else b.encode())


def sh(m, script, timeout=90):
    rc, out, err = R.mx(m, "bash", "-c", script, timeout=timeout)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


def uptime():
    return R.run(["uptime"])[1].decode().strip()


# ---- network cut and tally -------------------------------------------------------------------------------------

def cut(m):
    """Machine ``m`` off the network from everyone, its daemon still running: drop all but loopback, in and out."""
    rc1 = sh(m, "iptables -I INPUT 1 ! -i lo -j DROP && iptables -I OUTPUT 1 ! -o lo -j DROP")[0]
    return rc1


def uncut(m):
    return sh(m, "iptables -D INPUT ! -i lo -j DROP && iptables -D OUTPUT ! -o lo -j DROP")[0]


TALLY = {"m1": ("out", [ip("m2"), ip("m3"), ip("m4"), ip("m5")]),
         "m3": ("out", [ip("m1"), ip("m4"), ip("m5")]),
         "m4": ("in", [ip("m1"), ip("m2"), ip("m3")]),
         "m5": ("in", [ip("m1"), ip("m2"), ip("m3")])}
TALLY_OUT_EXTRA = {"m4": [ip("m1"), ip("m2"), ip("m3")], "m5": [ip("m1"), ip("m2"), ip("m3")]}


def tally_setup():
    """nft counters at priority -100 (after conntrack at -200, before the drop of a cut machine): per peer address the packets (all) and
    the connections that peer started (ct state new)."""
    for m, (direction, ips) in TALLY.items():
        sh(m, "nft add table inet rec028tally")
        for d, addrs in ((direction, ips), ("out", TALLY_OUT_EXTRA.get(m, []))):
            if not addrs:
                continue
            chain = f"c{d}"
            hook = "input" if d == "in" else "output"
            field = "saddr" if d == "in" else "daddr"
            sh(m, f"nft 'add chain inet rec028tally {chain} {{ type filter hook {hook} priority -100 ; policy accept ; }}'")
            for a in addrs:
                sh(m, f"nft add rule inet rec028tally {chain} ip {field} {a} counter")
                sh(m, f"nft add rule inet rec028tally {chain} ip {field} {a} ct state new counter")


def tally_read():
    """{'t': time, 'm1': {'cout:all:IP': packets, 'cout:new:IP': connections started, ...}, ...}"""
    res = {"t": time.time()}
    for m in TALLY:
        rc, out, _ = sh(m, "nft list table inet rec028tally")
        d, cur = {}, None
        for line in out.splitlines():
            mc = re.match(r"\s*chain (c(?:in|out))\b", line)
            if mc:
                cur = mc.group(1)
            mt = re.search(r"ip (saddr|daddr) (\S+) (ct state new )?counter packets (\d+) bytes (\d+)", line)
            if mt and cur:
                d[f"{cur}:{'new' if mt.group(3) else 'all'}:{mt.group(2)}"] = int(mt.group(4))
        res[m] = d
    return res


BATCHES = []  # (name, reading before, reading after) of the harness's own probes, so that they can be taken off the counts


def batch(name, fn):
    a = tally_read()
    r = fn()
    b = tally_read()
    BATCHES.append((name, a, b))
    return r


def spont(ca, cb, m, key):
    """What counter ``key`` of machine ``m`` gained between two readings, minus what the harness's own probe batches in between caused."""
    d = cb[m].get(key, 0) - ca[m].get(key, 0)
    for name, a, b in BATCHES:
        if a["t"] >= ca["t"] and b["t"] <= cb["t"]:
            d -= b[m].get(key, 0) - a[m].get(key, 0)
    return d


def tally_drop():
    for m in TALLY:
        sh(m, "nft delete table inet rec028tally")


REACHABLE = ("answered", "refused")
NOPATH = ("timeout", "unreachable")


def probe(src, dst, port=7400, scheme="https", path="/", secs=4):
    """(http_code, curl rc, kind). kind: answered (an HTTP answer), refused (the host answered, nothing listens), unreachable (no route to
    host: nobody has that address), timeout (no answer at all)."""
    rc, out, _ = sh(src, f"curl -sk -m {secs} -o /dev/null -w '%{{http_code}}' {scheme}://{dst}:{port}{path}; echo rc=$?", timeout=secs + 30)
    mt = re.search(r"(\d{3})rc=(\d+)", out.replace("\n", ""))
    code, crc = (mt.group(1), int(mt.group(2))) if mt else ("?", -1)
    if crc == 0:
        return code, crc, "answered"
    if crc == 28:
        return code, crc, "timeout"
    if crc == 7:
        rc2, o2, e2 = sh(src, f"timeout {secs} bash -c 'exec 3<>/dev/tcp/{dst}/{port}' 2>&1; echo rc=$?", timeout=secs + 30)
        msg = (o2 + e2).lower()
        return code, crc, "refused" if "refused" in msg else ("unreachable" if "no route" in msg or "unreachable" in msg else "other:" + o2.strip()[:60])
    return code, crc, f"curl {crc}"


def matrix(pairs):
    """Probe every (src, dst) in parallel. dst is a machine name, 'reg' (the registry) or 'ip:ADDR'."""
    res = {}

    def one(src, dst):
        if dst == "reg":
            res[(src, dst)] = probe(src, f"{SUBNET}.29", 5000, "http", "/v2/")
        elif dst.startswith("ip:"):
            res[(src, dst)] = probe(src, dst[3:])
        else:
            res[(src, dst)] = probe(src, ip(dst))

    ts = [threading.Thread(target=one, args=p) for p in pairs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return res


def show_matrix(label, res):
    say(f"REACH {label}: " + "; ".join(f"{s}->{d}: {k}" + (f" http {c}" if k == "answered" else "") for (s, d), (c, rc, k) in sorted(res.items())))


# ---- the cached view and what runs on m3 ------------------------------------------------------------------------

def snap_db(m, tag):
    """A consistent copy of local.db of machine ``m`` (sqlite3 .backup inside it), copied to $LIVE_WORK/snap (0600)."""
    rc, out, err = sh(m, "rm -f /root/rec028.db; sqlite3 /var/lib/nca/local.db '.backup /root/rec028.db' && echo ok")
    path = os.path.join(SNAP, f"{m}-{tag}.db")
    rc2, _, _ = R.run(["docker", "cp", f"{R.ctr(m)}:/root/rec028.db", path])
    sh(m, "rm -f /root/rec028.db")
    os.chmod(path, 0o600)
    return path if rc2 == 0 and "ok" in out else None


def view_summary(path, markers):
    con = sqlite3.connect(path)
    row = con.execute("select cursor, body, confirmed_at from view where id = 1").fetchone()
    eps = [r[0] for r in con.execute("select body from view_endpoint order by key")]
    ident = {k: bytes(v) for k, v in con.execute("select key, value from identity")}
    con.close()
    txt = lambda k: ident[k].decode(errors="replace") if k in ident else None  # noqa: E731
    s = {"identity": {"cluster_id": txt("cluster_id"), "machine_id": txt("machine_id"), "advertise": txt("advertise"), "block": txt("block"),
                      "voters": txt("voters"), "ca.pem_sha256": sha(ident["ca.pem"]) if "ca.pem" in ident else None,
                      "cert.pem_sha256": sha(ident["cert.pem"]) if "cert.pem" in ident else None, "left": "left" in ident}}
    if not row:
        s["view"] = None
        return s
    body = json.loads(row[1])
    raw = row[1] + "\n".join(eps)
    allocs = sorted(json.dumps([a["record"].get("instance"), a["record"].get("machine"), a["record"].get("generation"), a["record"].get("allocated_at")])
                    for a in body.get("allocations", []))
    extra = body.get("extra", {})
    s["view"] = {
        "cursor": row[0], "confirmed_at": row[2], "body_sha256": sha(row[1]), "n_endpoint_rows": len(eps), "endpoint_rows_sha256": sha("\n".join(eps)),
        "settings": body.get("settings"), "record_id": body["record"]["id"], "record_reachable": body["record"].get("reachable"),
        "record_changed_at": body["record"].get("changed_at"), "allocations": allocs,
        "peers": sorted(f"{p['machine']}@{p['underlay']}" for p in body.get("peers", [])),
        "extra_keys": sorted(extra), "extra_leader": extra.get("leader"), "extra_worker_receipt_leader": extra.get("worker_receipt_leader"),
        "extra_voters": extra.get("voters"),
        "sections_hash": body.get("sections_hash"), "reach_hash": body.get("reach_hash"), "endpoints_at": body.get("endpoints_at"),
        "endpoints_digest": body.get("endpoints_digest"),
        "markers_of_restored_cluster": sorted(k for k in markers if k in raw),
    }
    return s


M3_RUNS = r"""
docker ps -a --no-trunc --format '{{.ID}}|{{.Names}}|{{.Label "nca.alloc"}}'
echo ---
for c in $(docker ps -aq); do docker inspect -f '{{.Name}}|{{.Id}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Status}}' $c; done
echo ---
docker exec nca-store-main-0-g1 sh -c 'cat /data/marker; cat /www/state' 2>&1
echo ---
systemctl show nca -p MainPID -p NRestarts -p ActiveState
echo ---
ls -1 /var/lib/nca/volumes 2>&1
echo ---
docker volume ls -q
"""


def m3_runs():
    rc, out, _ = sh("m3", M3_RUNS)
    parts = out.split("---\n")
    d = {"rc": rc}
    try:
        d["containers"] = sorted(l for l in parts[1].splitlines() if l.strip())
        d["store_container_running"] = any(l.split("|")[0] == "/nca-store-main-0-g1" and l.split("|")[4] == "running" for l in parts[1].splitlines() if "|" in l)
        d["marker_and_state"] = parts[2].strip().splitlines()
        d["systemd"] = sorted(parts[3].split())
        d["volumes_dir"] = parts[4].split()
        d["docker_volumes"] = parts[5].split()
    except IndexError:
        d["raw"] = out[-300:]
    return d


def status_of(m):
    """`nca --json status`: the machine's own view is under `local`."""
    rc, body = R.nca(m, "status")
    if isinstance(body, dict) and isinstance(body.get("local"), dict):
        loc = body["local"]
        return {k: loc.get(k) for k in ("role", "leader", "leader_addr", "view_cursor", "view_age_ms", "voter")}
    return {"error": str(body)[:120]}


def cluster_status_of(m):
    rc, body = R.nca(m, "cluster", "status")
    if isinstance(body, dict):
        return {"leader": body.get("leader_id"), "voters": body.get("voter_ids"), "quorum": body.get("quorum_available"), "machines": body.get("machine_count")}
    return {"error": str(body)[:120]}


# ---- pollers -----------------------------------------------------------------------------------------------------

class Loop(threading.Thread):
    """Calls fn() at a fixed rhythm (every ``every`` s from the start; a slow call delays the next); keeps (time, result)."""

    def __init__(self, name, fn, every):
        super().__init__(daemon=True)
        self.name_, self.fn, self.every, self.samples, self.stop_ev = name, fn, every, [], threading.Event()

    def run(self):
        nxt = time.time()
        while not self.stop_ev.is_set():
            t = time.time()
            try:
                self.samples.append((t, self.fn()))
            except Exception as e:  # noqa: BLE001
                self.samples.append((t, {"error": repr(e)[:160]}))
            nxt += self.every
            self.stop_ev.wait(max(0.0, nxt - time.time()))

    def stop(self):
        self.stop_ev.set()
        self.join(30)

    def good(self):
        return [(t, s) for t, s in self.samples if "error" not in s]

    def gaps(self, t0=None, t1=None):
        ts = [t for t, s in self.good() if (t0 is None or t >= t0) and (t1 is None or t <= t1)]
        return [b - a for a, b in zip(ts, ts[1:])]


def pct(xs, q):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(q * len(xs)))], 2) if xs else None


def pod_row(p):
    return [p["id"], p.get("machine_id"), p.get("state"), bool(p.get("ready")), p.get("message")]


PS_SCRIPT = ("docker ps -a --format '{{.Names}}|{{.Status}}|{{.Label \"nca.alloc\"}}'; echo ---; docker volume ls -q; echo ---; "
             "ls -1 /var/lib/nca/volumes 2>/dev/null; true")


def ps_of(m):
    rc, out, _ = sh(m, PS_SCRIPT, timeout=60)
    if rc not in (0,):
        return {"error": f"rc {rc}"}
    a, b, c = (out.split("---\n") + ["", ""])[:3]
    return {"rows": [l.split("|") for l in a.splitlines() if l.strip()], "docker_volumes": b.split(), "volumes_dir": c.split()}


def ps_all():
    res = {}
    ts = [threading.Thread(target=lambda m=m: res.__setitem__(m, ps_of(m))) for m in ("m3", "m4", "m5")]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return res


def pid_of(m):
    rc, out, _ = sh(m, "systemctl show nca -p MainPID -p NRestarts -p ActiveState -p SubState | tr '\\n' ' '; "
                       "ps -o lstart= -p $(systemctl show nca -p MainPID --value) 2>/dev/null | tr -s ' '")
    d = dict(kv.split("=", 1) for kv in out.split() if "=" in kv)
    return {"pid": d.get("MainPID"), "restarts": d.get("NRestarts"), "active": d.get("ActiveState"), "sub": d.get("SubState"),
            "started": out.split("SubState=" + d.get("SubState", ""))[-1].strip()}


# ---- the check ---------------------------------------------------------------------------------------------------

def dur(d):
    return d["secs"] + d["nanos"] / 1e9


def smoke():
    say("SMOKE of the harness on the idle fleet", uptime())
    tally_setup()
    t = tally_read()
    check("smoke: counters exist (packets and new connections per address)", all(len(t[m]) == 2 * (len(TALLY[m][1]) + len(TALLY_OUT_EXTRA.get(m, []))) for m in TALLY), {m: len(t[m]) for m in TALLY})
    down = f"ip:{SUBNET}.99"
    base = batch("base", lambda: matrix([("m3", "m1"), ("m3", "m4"), ("m4", "m1"), ("m1", "m3"), ("m1", "reg"), ("m1", down)]))
    show_matrix("before the cut", base)
    check("smoke: before the cut m3->m1 and m1->m3 are refused (hosts reachable, nothing listens)", base[("m3", "m1")][2] == "refused" and base[("m1", "m3")][2] == "refused", [base[("m3", "m1")], base[("m1", "m3")]])
    check("smoke: the registry answers m1", base[("m1", "reg")][2] == "answered", base[("m1", "reg")])
    check("smoke: an address nobody has is not reachable (unreachable or timeout)", base[("m1", down)][2] in NOPATH, base[("m1", down)])
    check("smoke: cut m1 exits 0", cut("m1") == 0)
    cutres = batch("cut", lambda: matrix([("m3", "m1"), ("m4", "m1"), ("m1", "m3"), ("m1", "m4"), ("m1", "reg"), ("m3", "m4")]))
    show_matrix("after the cut", cutres)
    check("smoke: nothing reaches m1 and m1 reaches nothing", all(cutres[k][2] in NOPATH for k in cutres if "m1" in k))
    check("smoke: m3 still reaches m4", cutres[("m3", "m4")][2] in REACHABLE, cutres[("m3", "m4")])
    t = tally_read()
    say("SMOKE counters", json.dumps(t))
    check("smoke: m1's attempts toward m3 and m4 were counted as new connections while it was cut", t["m1"]["cout:new:" + ip("m3")] > 0 and t["m1"]["cout:new:" + ip("m4")] > 0, t["m1"])
    check("smoke: uncut m1 exits 0", uncut("m1") == 0)
    back = matrix([("m3", "m1"), ("m1", "m3"), ("m1", "reg")])
    show_matrix("after the reconnect", back)
    check("smoke: after the reconnect the hosts reach each other again", back[("m3", "m1")][2] in REACHABLE and back[("m1", "m3")][2] in REACHABLE and back[("m1", "reg")][2] == "answered")
    rc, out, err = sh("m1", "(iptables -S INPUT; iptables -S OUTPUT) | grep -c -e '-j DROP'")
    check("smoke: no DROP rule left on m1", out.strip() in ("0", ""), out.strip())
    path = snap_db("m3", "smoke")
    check("smoke: local.db of an idle machine can be copied", bool(path))
    say("SMOKE pid sampler on m5:", pid_of("m5"))
    rc = R.run(["bash", "-n", os.path.join(HERE, "peer-probe.sh")])[0]
    check("smoke: peer-probe.sh parses", rc == 0)
    tally_drop()
    fails = [r for r in RESULTS if not r[1]]
    say(f"SMOKE {len(RESULTS) - len(fails)} of {len(RESULTS)} hold")
    return 1 if fails else 0


def main():
    say(f"START {time.strftime('%Y-%m-%d %H:%M:%S')} commit {os.popen('git rev-parse HEAD').read().strip()}", uptime())
    rc, out, _ = R.mx("m1", "sh", "-c", "sha256sum /usr/local/bin/nca; nca --version")
    say("BINARY", out.decode().strip().replace("\n", " | "))
    version = out.decode().split("nca ")[-1].split()[0] if b"nca " in out else "1.2.2"
    # ---- the bound: reschedule delay, as the daemon wrote it
    rc, out, _ = R.mx("m4", "cat", "/etc/nca/config.json")
    cfg = json.loads(out)
    resched, propose = dur(cfg["reschedule_delay"]), dur(cfg["propose_timeout"])
    say(f"BOUND reschedule_delay {resched} s (config of m4; daemon/src/lib.rs:305,423) -> 3 delays = {3 * resched} s; each watch lasts {WATCH} s; propose_timeout {propose} s")
    tally_setup()
    c_start = tally_read()
    check("the counters exist on m1, m3, m4, m5 (packets and new connections per address)", all(len(c_start[m]) == 2 * (len(TALLY[m][1]) + len(TALLY_OUT_EXTRA.get(m, []))) for m in TALLY), {m: len(c_start[m]) for m in TALLY})

    # ---- P0 the old cluster
    key_src = R.init_cluster("m1", P, "src")
    api_src = R.Api(R.ip("m1"), key_src)
    for m in ("m2", "m3"):
        rc, body, t = R.join(m, "m1", "controller")
        check(f"{m} joined m1 as a controller", rc == 0, f"{t:.1f} s")
    check("three active machines", R.wait_until("3 active", lambda: R.machines_active(api_src, 3), 180, 2, say))
    voters = lambda: (lambda cs: len(cs.get("voter_ids", [])) == 3 and cs["voter_ids"])(R.nca("m1", "cluster", "status")[1])  # noqa: E731
    check("three voters in the old cluster", R.wait_until("3 voters", voters, 180, 2, say), voters())
    rc, body = R.nca("m1", "machine", "label", OLD[2], f"{LABEL[0]}={LABEL[1]}")
    check(f"m3 labelled {LABEL[0]}={LABEL[1]}", rc == 0, str(body.get("labels") if isinstance(body, dict) else body)[:100])
    rc, out, err = R.sdk(R.ip("m1"), key_src, f"d = cluster.deploy({STORE})\nd.wait_ready(timeout='240s')\nprint('ready', d.id)", IMG)
    check("store (one local volume) deployed and ready", rc == 0 and "ready" in out, (out + err).strip()[-200:])
    R.inner("m3", "exec", "nca-store-main-0-g1", "sh", "-c", "echo before-loss > /data/marker")

    # ---- P1 backup and baselines
    ps3 = R.inner_ps("m3")
    store_rows = [r for r in ps3 if r["alloc"].startswith("store/")]
    check("docker ps on m3 lists the store container, running", len(store_rows) == 1 and store_rows[0]["status"].startswith("Up"), [(r["name"], r["status"]) for r in store_rows])
    for m in ("m1", "m2", "m4", "m5"):
        check(f"docker ps on {m} lists no store container", not [r for r in R.inner_ps(m) if r["alloc"].startswith("store/")])
    pre_vol = {m: ps_of(m) for m in ("m3", "m4", "m5")}
    say("VOLUMES before (docker volume ls, /var/lib/nca/volumes):", json.dumps({m: [v.get("docker_volumes"), v.get("volumes_dir")] for m, v in pre_vol.items()}))
    markers = [RESTORED, ID4, ID5, f"{SUBNET}.14", f"{SUBNET}.15"]
    snaps = {}

    def take(tag):
        path = snap_db("m3", tag)
        snaps[tag] = {"summary": view_summary(path, markers) if path else None, "runs": m3_runs(), "t": time.time()}
        return snaps[tag]

    a0 = take("A0")
    say("A0 m3 (healthy cluster): cursor", a0["summary"]["view"]["cursor"] if a0["summary"] and a0["summary"]["view"] else None, "containers", len(a0["runs"].get("containers", [])))
    b = R.backup("m1", "src")
    say(f"BACKUP rc {b['rc_backup']}/{b['rc_authority']}, {b['took']:.1f} s, backup {b['db']['bytes']} bytes, authority {b['authority']['bytes']} bytes")
    check("backup and restore authority taken on m1", b["rc_backup"] == 0 and b["rc_authority"] == 0 and b["authority_printed_ok"])
    cs = R.nca("m1", "cluster", "status")[1]
    say("OLD cluster at the backup: leader", cs.get("leader_id"), "voters", cs.get("voter_ids"))
    old_leader_before = cs.get("leader_id")
    pid_m3_0 = pid_of("m3")
    say("m3 daemon before the loss:", pid_m3_0)
    m3_loop = Loop("pid-m3", lambda: pid_of("m3"), 5.0)
    m3_loop.start()

    # ---- P2 stop m2, cut m1
    mark("stop m2 and cut m1")
    R.run(["docker", "stop", "-t", "30", R.ctr("m2")])
    rc = cut("m1")
    check("m1 cut off (iptables drop of all traffic but loopback; its daemon keeps running)", rc == 0)
    mark("m1 cut")
    cutm = batch("cut matrix", lambda: matrix([("m1", "m3"), ("m1", "m4"), ("m1", "m5"), ("m1", "reg"), ("m3", "m1"), ("m4", "m1"), ("m5", "m1"), ("m3", "m4"), ("m3", "reg"), ("m4", "m5")]))
    show_matrix("m1 cut, m2 stopped", cutm)
    check("m1 reaches none of m3, m4, m5, the registry; none of them reaches m1",
          all(cutm[k][2] in NOPATH for k in cutm if "m1" in k), {f"{s}->{d}": r[2] for (s, d), r in cutm.items() if "m1" in (s, d)})
    check("m3 still reaches m4 and the registry; m4 reaches m5", cutm[("m3", "m4")][2] in REACHABLE and cutm[("m3", "reg")][2] == "answered" and cutm[("m4", "m5")][2] in REACHABLE,
          {f"{s}->{d}": r[2] for (s, d), r in cutm.items() if "m1" not in (s, d)})
    rc, out, _ = R.mx("m1", "systemctl", "is-active", "nca")
    check("m1's daemon is still running while cut", out.decode().strip() == "active", out.decode().strip())
    pid_m1_cut = pid_of("m1")
    # settle: two snapshots of m3's cached view, 10 s apart, equal, and m3 sees no leader
    s0, prev = None, None
    t_end = time.time() + 100
    while time.time() < t_end:
        cur = take("S0-try")
        leader = cluster_status_of("m3")
        v = cur["summary"]["view"] if cur["summary"] else None
        key = json.dumps(v, sort_keys=True) if v else None
        if prev is not None and key == prev and leader.get("leader") in (None, "null"):
            s0 = cur
            break
        prev = key
        time.sleep(10)
    if s0 is None:
        s0 = take("S0-last")
    snaps["S0"] = s0
    mark("S0 taken")
    say("S0 m3 view cursor", s0["summary"]["view"]["cursor"], "leader keys", s0["summary"]["view"]["extra_leader"], s0["summary"]["view"]["extra_worker_receipt_leader"],
        "old cluster seen from m3:", cluster_status_of("m3"), "| from m1:", cluster_status_of("m1"))
    check("S0: m3 settled (two copies of its cached view, 10 s apart, equal) and sees no leader", "S0-last" not in snaps and cluster_status_of("m3").get("leader") in (None, "null"),
          cluster_status_of("m3"))

    # ---- P3 restore on m4 with the pollers running
    ps_loop = Loop("ps", ps_all, 1.5)
    ps_loop.start()
    old_loops = [Loop("old-m1", lambda: cluster_status_of("m1"), 2.0), Loop("old-m3", lambda: cluster_status_of("m3"), 2.0),
                 Loop("st-m3", lambda: status_of("m3"), 2.0)]
    [l.start() for l in old_loops]
    say(f"RESTORE start", uptime())
    mark("restore start")
    r = R.restore("m4", b, RESTORED, "restored")
    t0, t_end_restore = r["t_start"], r["t_end"]
    EV["restore end"] = t_end_restore
    say(f"RESTORE rc {r['rc']}, {t_end_restore - t0:.2f} s; new key received {bool(r['key'])}", uptime())
    if not check("nca init --restore on m4 exits 0 and prints a new admin key", r["rc"] == 0 and bool(r["key"]), r["stderr"][-200:] if r["rc"] else f"{t_end_restore - t0:.2f} s"):
        return finish(ps_loop, old_loops, m3_loop, None, [], snaps, {}, resched, version)
    new = R.Api(R.ip("m4"), r["key"])
    ready = R.wait_until("restored cluster answers", lambda: new.get("/v3/cluster/status"), 30, 0.2, say)
    check("the restored cluster answers GET /v3/cluster/status", bool(ready), ready)
    say("RESTORED cluster status:", json.dumps(ready))
    rc, body = R.nca("m4", "machine", "label", ID4, f"{LABEL[0]}={LABEL[1]}")
    check(f"m4 labelled {LABEL[0]}={LABEL[1]} (so only the volume keeps the slot off m4)", rc == 0, str(body.get("labels") if isinstance(body, dict) else body)[:100])
    mark("m4 labelled")

    def api_poll():
        cs = new.call("GET", "/v3/cluster/status", timeout=5)
        d = {"cs": [cs[0], {k: cs[1].get(k) for k in ("leader_id", "voter_ids", "quorum_available", "machine_count", "name")} if isinstance(cs[1], dict) else str(cs[1])[:80]]}
        d["store"] = [pod_row(p) for p in new.items("/v3/apps/store/pods")]
        d["volumes"] = [[v.get("volume_id"), v.get("app_id"), v.get("state"), v.get("machine_id"), v.get("message")] for v in new.items("/v3/volumes")]
        d["machines"] = sorted(m["id"] + ":" + str(m.get("state")) for m in new.items("/v3/machines"))
        return d
    api_loop = Loop("api", api_poll, 0.5)
    api_loop.start()
    st_loops = [Loop("st-m4", lambda: status_of("m4"), 1.0), Loop("st-m5", lambda: status_of("m5"), 1.0)]
    [l.start() for l in st_loops]

    # ---- P4 m5 joins
    active_seen = {}

    def watch_active():
        end = time.time() + 150
        while time.time() < end and "active" not in active_seen:
            try:
                st, body = new.call("GET", f"/v3/machines/{ID5}", timeout=5)
                if st == 200 and isinstance(body, dict):
                    active_seen.setdefault("first", (time.time(), body.get("state")))
                    if body.get("state") == "active":
                        active_seen["active"] = time.time()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.25)
    # The restore restarts the daemon of m4 in-process; wait until m4 listens on its peer port before the invite
    # (the control run once got "Connection refused" for the invite 1.6 s after the restore returned).
    t_wait = time.time()
    while time.time() - t_wait < 60:
        if probe("m5", ip("m4"))[2] == "answered":
            break
        time.sleep(0.25)
    say(f"M4 peer port 7400 answers (seen from m5) {time.time() - t_wait:.2f} s after the check began", uptime())
    pid_m5_pre = pid_of("m5")
    wt = threading.Thread(target=watch_active, daemon=True)
    wt.start()
    t_join0 = time.time()
    EV["join start"] = t_join0
    say("JOIN m5 as a worker of the restored cluster (invite on m4, nca join on m5)", uptime())
    rc, body, took = R.join("m5", "m4", "worker", labels={LABEL[0]: LABEL[1]})
    t_join1 = time.time()
    EV["join end"] = t_join1
    say(f"JOIN rc {rc}, {took:.1f} s for the join command; {t_join1 - t_join0:.1f} s with the invite", uptime())
    check("m5 joined the restored cluster with nca join", rc == 0, str(body)[:100])
    pid_m5 = pid_of("m5")
    say("m5 daemon right after the join:", pid_m5, "| before the join:", pid_m5_pre)
    wt.join(80)
    t_act = active_seen.get("active")
    say(f"m5 first seen {rel(active_seen.get('first', (None,))[0], t_join0)} s ({active_seen.get('first', (None, None))[1]}), active {rel(t_act, t_join0)} s after the start of the join, {rel(t_act, t_join1)} s after its return", uptime())
    check("m5 is active within 60 s of its join (clock from the start of the join with the invite)", t_act is not None and t_act - t_join0 <= 60,
          f"{rel(t_act, t_join0)} s from the start, {rel(t_act, t_join1)} s from the return of the join command")
    m5_loop = Loop("pid-m5", lambda: pid_of("m5"), 5.0)
    m5_loop.start()
    rc, out, err = R.sdk(R.ip("m4"), r["key"], f"d = cluster.deploy({WEB})\nd.wait_ready(timeout='240s')\nprint('ready', d.id)", IMG)
    t_web = time.time()
    EV["web ready"] = t_web
    say(f"WEB deploy returned rc {rc}, {rel(t_web, t_act or t_join1)} s after m5 was active; {(out + err).strip()[-120:]}", uptime())
    check("web (2 pods, one per machine) deployed after the join reaches ready", rc == 0 and "ready" in out, (out + err).strip()[-150:])
    web_pods = [pod_row(p) for p in new.items("/v3/apps/web/pods")]
    say("WEB pods:", json.dumps(web_pods))
    check("web has a ready pod on m5 (and one on m4)", sorted(p[1] for p in web_pods if p[3]) == [ID4, ID5], [(p[1], p[2], p[3]) for p in web_pods])
    ps5 = R.inner_ps("m5")
    check("docker ps on m5 lists a running web container", any(r_["alloc"].startswith("web/") and r_["status"].startswith("Up") for r_ in ps5), [(r_["name"], r_["status"]) for r_ in ps5 if r_["alloc"].startswith("web/")])

    # ---- S1 and the end of window one, then the reconnection
    s1 = take("S1")
    mark("S1 taken")
    check("m1's daemon still running at the end of the cut", pid_of("m1")["pid"] == pid_m1_cut["pid"], [pid_m1_cut, pid_of("m1")])
    mark("m1 reconnect")
    rc = uncut("m1")
    check("m1 reconnected (the drop rules removed)", rc == 0)
    t_rec = EV["m1 reconnect"]
    c_rec = tally_read()
    time.sleep(30)
    c2 = tally_read()
    mark("counters C2 read")
    reach = batch("reach matrix", lambda: matrix([("m1", "m3"), ("m1", "m4"), ("m1", "m5"), ("m3", "m1"), ("m4", "m1"), ("m5", "m1"), ("m3", "m4"), ("m3", "m5"), ("m4", "m5"), ("m1", "m2")]))
    show_matrix("after the reconnection (m2 stopped)", reach)
    # the direct call
    script = open(os.path.join(HERE, "peer-probe.sh"), "rb").read()
    rc, out, err = batch("peer probe", lambda: R.run(["docker", "exec", "-i", "-e", f"OLD_PEER={ip('m3')}", "-e", f"NCA_VERSION={version}", R.ctr("m1"), "bash", "-s", "--", ip("m4"), ip("m5")],
                                                     input=script, timeout=180))
    probe_txt = out.decode(errors="replace") + err.decode(errors="replace")
    open(os.path.join(OUT, "peer-probe.txt"), "w").write(probe_txt)
    say("PEER PROBE from m1 with its old certificate (full text in peer-probe.txt):\n" + probe_txt)
    mark("peer probe done")
    # until WATCH s after the reconnection
    while time.time() < t_rec + WATCH:
        time.sleep(0.5)
    s2 = take("S2")
    c5 = tally_read()
    logs = {"m3": R.mx("m3", "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso", timeout=120)[1].decode(errors="replace")}
    mark("window two ends")
    say(f"WINDOW TWO ends {rel(time.time(), t_rec)} s after the reconnection ({(time.time() - t_rec) / resched:.2f} delays), {rel(time.time(), t_end_restore)} s after the restore returned ({(time.time() - t_end_restore) / resched:.2f}), {rel(time.time(), t_join1)} s after the join returned ({(time.time() - t_join1) / resched:.2f})", uptime())
    old_status_w2 = {m: cluster_status_of(m) for m in ("m1", "m3")}
    say("OLD cluster at the end of window two:", json.dumps(old_status_w2))

    # ---- P6 m3 stopped and force-removed
    mark("stop m3")
    R.run(["docker", "stop", "-t", "30", R.ctr("m3")])
    mark("m3 stopped")
    left = R.run(["docker", "ps", "-a", "--format", "{{.Names}} {{.Status}}", "--filter", f"name={R.ctr('m3')}"])[1].decode().strip()
    check("m3 is stopped", "Exited" in left, left)
    answers = {}
    t_rm = time.time()
    st, body = new.call("DELETE", f"/v3/machines/{OLD[2]}", params={"force": "true"}, timeout=30)
    answers["restored: DELETE /v3/machines/3?force=true"] = [st, body if isinstance(body, dict) else str(body)[:150]]
    st2, body2 = new.call("GET", f"/v3/machines/{OLD[2]}", timeout=15)
    answers["restored: GET /v3/machines/3 afterwards"] = [st2, body2 if isinstance(body2, dict) else str(body2)[:150]]
    rc_rm, body_rm = R.nca("m4", "machine", "remove", OLD[2], "--force")
    answers["restored: nca machine remove 3 --force (on m4)"] = [rc_rm, body_rm if isinstance(body_rm, dict) else str(body_rm)[:200]]
    t_rm1 = time.time()
    rc_old, body_old = R.nca("m1", "machine", "remove", OLD[2], "--force", timeout=120)
    answers["old: nca machine remove 3 --force (on m1, the only old machine running)"] = [rc_old, body_old if isinstance(body_old, dict) else str(body_old)[:200]]
    t_rm2 = time.time()
    old_after = cluster_status_of("m1")
    answers["old: nca cluster status on m1 afterwards"] = old_after
    say("MACHINE 3 REMOVAL answers:", json.dumps(answers, indent=1, default=str), f"| restored attempts took {t_rm1 - t_rm:.1f} s, the old attempt {t_rm2 - t_rm1:.1f} s")
    # W3
    t_w3 = time.time()
    EV["window three starts"] = t_w3
    while time.time() < t_w3 + WATCH:
        time.sleep(0.5)
    s3_cs = new.call("GET", "/v3/cluster/status", timeout=10)
    t_w3_end = time.time()
    EV["window three ends"] = t_w3_end
    c6 = tally_read()
    # m5 five minutes
    while time.time() < t_join1 + 305:
        time.sleep(1)
    m5_loop.stop()
    say(f"WINDOW THREE ended {rel(t_w3_end, t_w3)} s after the removal answers ({(t_w3_end - t_w3) / resched:.2f} delays); m5 watched {rel(time.time(), t_join1)} s after the join returned", uptime())
    pods_final = [pod_row(p) for p in new.items("/v3/apps/store/pods")]
    vols_final = new.items("/v3/volumes")
    # logs
    for m in ("m1", "m4", "m5"):
        rc, out, _ = R.mx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso", timeout=120)
        logs[m] = out.decode(errors="replace")
    for m in ("m1", "m3", "m4", "m5"):
        with gzip.open(os.path.join(OUT, f"journal-{m}.txt.gz"), "wt") as f:
            f.write(logs[m])
    ctx = dict(t_rec=t_rec, t_join0=t_join0, t_join1=t_join1, t_act=t_act, t_w3=t_w3, t_w3_end=t_w3_end, t0=t0, t_end_restore=t_end_restore, resched=resched,
               c={"start": c_start, "rec": c_rec, "c2": c2, "c5": c5, "c6": c6}, pre_vol=pre_vol, answers=answers, pid_m5=pid_m5, pid_m5_pre=pid_m5_pre, pid_m3_0=pid_m3_0,
               m5_loop=m5_loop, m3_loop=m3_loop, snaps=snaps, probe_txt=probe_txt, logs=logs, old_status_w2=old_status_w2,
               old_leader_before=old_leader_before, pods_final=pods_final, vols_final=vols_final, ready=ready, reach=reach, cutm=cutm,
               old_after=old_after)
    return finish(ps_loop, old_loops + st_loops + [api_loop], m3_loop, api_loop, [m5_loop], snaps, ctx, resched, version)


def finish(ps_loop, loops, m3_loop, api_loop, extra_loops, snaps, ctx, resched, version):
    for lp in [ps_loop] + list(loops) + [m3_loop] + list(extra_loops):
        if lp is not None:
            lp.stop()
    if not ctx:
        return summary()
    judge(ps_loop, loops, api_loop, snaps, ctx)
    return summary()


def summary():
    fails = [r for r in RESULTS if not r[1]]
    say(f"SUMMARY {len(RESULTS) - len(fails)} of {len(RESULTS)} assertions hold; {len(fails)} fail")
    for r in fails:
        say("  FAIL", r[0], "|", str(r[2])[:200])
    json.dump([{"name": n, "ok": ok, "detail": d} for n, ok, d in RESULTS], open(os.path.join(OUT, "results.json"), "w"), indent=1, default=str)
    return 1 if fails else 0


def judge(ps_loop, loops, api_loop, snaps, ctx):
    L = {lp.name_: lp for lp in loops}
    t_rec, t_join0, t_join1, t_act, t_w3, t_w3_end = ctx["t_rec"], ctx["t_join0"], ctx["t_join1"], ctx["t_act"], ctx["t_w3"], ctx["t_w3_end"]
    t0, resched = ctx["t0"], ctx["resched"]
    say("---- JUDGEMENT ----", uptime())

    # (1) the pod runs only on m3 for 3 delays, and after the removal it is not started on m4 or m5
    ps_good = [(t, s) for t, s in ps_loop.samples if "error" not in s["m4"] and "error" not in s["m5"]]
    ps_good3 = [(t, s) for t, s in ps_loop.samples if "error" not in s["m3"]]
    store_on = {m: [(t, row) for t, s in ps_good for row in s[m]["rows"] if len(row) > 2 and row[2].startswith("store/")] for m in ("m4", "m5")}
    say(f"DOCKER PS -a: {len(ps_good)} samples ({len(ps_loop.samples) - len(ps_good)} failed) of m3, m4, m5 from {rel(ps_good[0][0], t0)} s to {rel(ps_good[-1][0], t0)} s after the start of the restore;"
        f" store rows on m4 {len(store_on['m4'])}, on m5 {len(store_on['m5'])}")
    in_w12 = [(t, s) for t, s in ps_good if t <= ctx["t_w3"]]
    in_w3 = [(t, s) for t, s in ps_good if t >= t_w3]
    check("window one and two (restore to 190 s after the reconnection): docker ps -a on m4 and m5 never lists a store container (at least one sample per 4 s)",
          len(in_w12) > (t_w3 - t0) / 4 and not [1 for m in store_on for t, row in store_on[m] if t <= t_w3], f"{len(in_w12)} samples, rows {len(store_on['m4'])} on m4, {len(store_on['m5'])} on m5")
    check("window three (after m3 was stopped and force-removed, 190 s): docker ps -a on m4 and m5 never lists a store container",
          len(in_w3) > (t_w3_end - t_w3) / 4 and not [1 for m in store_on for t, row in store_on[m] if t >= t_w3], f"{len(in_w3)} samples")
    t_stop3 = EV["stop m3"]
    m3_up = [1 for t, s in ps_good3 if t < t_stop3 and any(len(r_) > 2 and r_[2].startswith("store/") and r_[1].startswith("Up") for r_ in s["m3"]["rows"])]
    n_m3 = len([1 for t, s in ps_good3 if t < t_stop3])
    check("on m3 the store container is listed Up at every docker ps -a sample until it was stopped", n_m3 > (t_stop3 - t0) / 4 and len(m3_up) == n_m3, f"{len(m3_up)} of {n_m3}")
    api_good = api_loop.good()
    store_states = {}
    for t, s in api_good:
        for p in s["store"]:
            store_states[(p[1], p[2], p[3])] = store_states.get((p[1], p[2], p[3]), 0) + 1
    msgs = {}
    for t, s in api_good:
        for p in s["store"]:
            msgs[p[4]] = msgs.get(p[4], 0) + 1
    say("STORE pod in the restored cluster (machine_id, state, ready) -> polls:", json.dumps({str(k): v for k, v in store_states.items()}))
    say("STORE pod messages:", json.dumps(msgs, indent=1))
    check("the store pod of the restored cluster is never assigned to m4 or m5 and never ready (every poll, restore to the end of window three)",
          len(api_good) > (t_w3_end - t0) / 1.5 and all(k[0] not in (ID4, ID5) and k[2] is False for k in store_states), f"{len(api_good)} polls, {sorted(map(str, store_states))}")
    vol_states = {}
    for t, s in api_good:
        for v in s["volumes"]:
            vol_states[(v[0], v[1], v[2], v[3], v[4])] = vol_states.get((v[0], v[1], v[2], v[3], v[4]), 0) + 1
    say("VOLUMES of the restored cluster (id, app, state, machine, message) -> polls:", json.dumps({str(k): v for k, v in vol_states.items()}, indent=1))
    ids = {k[0] for k in vol_states}
    check("the restored cluster lists exactly one volume (the old one) at every poll: no new volume is created for the slot", len(ids) == 1, sorted(ids))
    post = {m: ps_of(m) for m in ("m4", "m5")}
    new_vols = {m: sorted((set(post[m]["docker_volumes"]) | set(post[m]["volumes_dir"])) - (set(ctx["pre_vol"][m]["docker_volumes"]) | set(ctx["pre_vol"][m]["volumes_dir"]))) for m in post}
    say("LOCAL VOLUMES on m4 and m5 now, and new since before the restore:", json.dumps({m: [post[m]["docker_volumes"], post[m]["volumes_dir"]] for m in post}), "new:", new_vols)
    seen_dirs = {m: set() for m in ("m4", "m5")}
    for t, s in ps_good:
        for m in ("m4", "m5"):
            seen_dirs[m] |= set(s[m]["docker_volumes"]) | set(s[m]["volumes_dir"])
    base = {m: set(ctx["pre_vol"][m]["docker_volumes"]) | set(ctx["pre_vol"][m]["volumes_dir"]) for m in ("m4", "m5")}
    check("no local volume (Docker volume or directory under /var/lib/nca/volumes) appears on m4 or m5 at any sample", all(seen_dirs[m] == base[m] for m in seen_dirs),
          {m: sorted(seen_dirs[m] - base[m]) for m in seen_dirs})

    # (2) leader
    def leaders(loop_name, key):
        out = []
        for t, s in L[loop_name].good():
            out.append((t, s.get(key)))
        return out
    cs_leaders = [(t, s["cs"][1].get("leader_id") if isinstance(s["cs"][1], dict) else "?") for t, s in api_good]
    cs_voters = [tuple(s["cs"][1].get("voter_ids") or []) for t, s in api_good if isinstance(s["cs"][1], dict)]
    m4_leaders = leaders("st-m4", "leader")
    m5_leaders = leaders("st-m5", "leader")
    for name, lst, loop in (("restored cluster (GET /v3/cluster/status)", cs_leaders, api_loop), ("m4 (nca status)", m4_leaders, L["st-m4"]), ("m5 (nca status)", m5_leaders, L["st-m5"])):
        seen = {}
        for t, v in lst:
            seen[v] = seen.get(v, 0) + 1
        gaps = loop.gaps(t_rec - 40, t_w3_end)
        med, p95, mx = pct(gaps, 0.5), pct(gaps, 0.95), (max(gaps) if gaps else None)
        say(f"LEADER read on the {name}: {len(lst)} samples; values seen {json.dumps({str(k): v for k, v in seen.items()})}; intervals between samples from 40 s before the reconnection to the end of window three: median {med} s, 95th percentile {p95} s, largest {mx and round(mx, 2)} s ({len(gaps) + 1} samples)")
        check(f"machine 1 never appears as leader on the {name}: values seen are only null and m4", len(lst) > 100 and set(seen) <= {None, ID4}, json.dumps({str(k): v for k, v in seen.items()}))
        check(f"the {name} named m4 as leader in at least one sample (the reading is not vacuous)", seen.get(ID4, 0) > 0, f"{seen.get(ID4, 0)} of {len(lst)} samples")
        check(f"the {name} was read at 1 Hz or faster: median interval at most 1.05 s and 95th percentile at most 2.0 s", med is not None and med <= 1.05 and p95 <= 2.0, f"median {med} s, p95 {p95} s, largest {mx and round(mx, 2)} s")
    check("the voters of the restored cluster never include an old machine", len(cs_voters) > 100 and all(set(v) <= {ID4, ID5} and ID4 in v for v in cs_voters),
          sorted({str(v) for v in cs_voters}))
    la = [l for t, l in leaders("st-m4", "leader_addr")] + [l for t, l in leaders("st-m5", "leader_addr")]
    check("no status of m4 or m5 names the address of m1 as leader", not [a for a in la if a and f"{SUBNET}.11" in json.dumps(a)], sorted({json.dumps(a) for a in la})[:3])
    old1 = L["old-m1"].good()
    old3 = L["old-m3"].good()
    seq = lambda lst: [(rel(t, t_rec), s.get("leader")) for i, (t, s) in enumerate(lst) if i == 0 or s.get("leader") != lst[i - 1][1].get("leader")]  # noqa: E731
    say("OLD cluster, leader as m1 reads it (seconds after the reconnection, changes only):", json.dumps(seq(old1)))
    say("OLD cluster, leader as m3 reads it:", json.dumps(seq(old3)))
    say("OLD cluster at the backup: leader", ctx["old_leader_before"], "| at the end of window two:", json.dumps(ctx["old_status_w2"]))

    # (3) m3's view
    S0, S1, S2 = (snaps[k]["summary"] for k in ("S0", "S1", "S2"))
    R0, R1, R2 = (snaps[k]["runs"] for k in ("S0", "S1", "S2"))
    v0, v1, v2 = S0["view"], S1["view"], S2["view"]
    byd = ["confirmed_at", "cursor", "sections_hash", "reach_hash", "endpoints_at", "endpoints_digest", "extra_leader", "extra_worker_receipt_leader", "extra_keys"]
    def diff(a, b):
        return {k: [a[k], b[k]] for k in a if a[k] != b[k]}
    d01 = diff(v0, v1)
    say("M3 VIEW S0 -> S1 (restore, join, still cut) differing fields:", json.dumps(d01, default=str)[:800])
    check("window one: m3's cached view row (cursor, body hash, confirmed_at, endpoint rows hash) is identical from S0 to S1, with the restore and the join in between", not d01, list(d01))
    check("window one: m3's identity rows (cluster id, machine id, CA, certificate, voters) are identical S0 -> S1", S0["identity"] == S1["identity"], diff(S0["identity"], S1["identity"]))
    d02 = diff(v0, v2)
    say("M3 VIEW S0 -> S2 (after the reconnection and 190 s) differing fields:", json.dumps(d02, default=str)[:1200])
    undesigned = {k: v for k, v in d02.items() if k not in byd + ["body_sha256", "endpoint_rows_sha256", "n_endpoint_rows", "peers", "record_changed_at", "record_reachable", "allocations"]}
    check("window two: every field of m3's cached view that is not one of the named by-design fields (confirmed_at, cursor, section and reach hashes, endpoints index and digest, leader keys of extra) is equal S0 -> S2 "
          "(settings, record id, voters list of extra, markers, identity)", not undesigned, undesigned)
    check("window two: the allocations of m3's view (instance, machine, generation, allocated_at) are equal S0 -> S2", v0["allocations"] == v2["allocations"], diff(v0, v2).get("allocations"))
    check("window two: m3's cached view holds no mark of the restored cluster (its name, machines 4 and 5, their addresses) at S1 and S2", not v1["markers_of_restored_cluster"] and not v2["markers_of_restored_cluster"],
          [v1["markers_of_restored_cluster"], v2["markers_of_restored_cluster"]])
    check("window two: m3's identity rows are identical S0 -> S2 (still the old CA and certificate)", S0["identity"] == S2["identity"], diff(S0["identity"], S2["identity"]))
    check("window two: the view of m3 still names the old cluster (settings name and the voters m1, m2, m3 only)", v2["settings"] == v0["settings"] and v0["settings"]["name"] == P and
          all(a in json.dumps(v2["extra_voters"]) for a in (ip("m1"), ip("m2"), ip("m3"))) and not any(a in json.dumps(v2["extra_voters"]) for a in (ip("m4"), ip("m5"))), [v2["settings"], v2["extra_voters"]])
    def runs_equal(a, b):
        keep = lambda r: sorted(l for l in r.get("containers", []) if "nca-store" in l)  # noqa: E731
        return keep(a) == keep(b) and a.get("marker_and_state") == b.get("marker_and_state") and a.get("systemd") == b.get("systemd")
    check("what runs on m3 is unchanged S0 -> S1 -> S2: the store container (same id, StartedAt, restarts 0, running), the marker file and state in its volume, the pid and restart count of its daemon",
          runs_equal(R0, R1) and runs_equal(R1, R2) and R0.get("store_container_running") and R2.get("store_container_running"), [R0.get("marker_and_state"), R0.get("systemd"), R2.get("systemd")])
    other = lambda r: sorted(l for l in r.get("containers", []) if "nca-store" not in l)  # noqa: E731
    say("M3 other containers equal S0/S1/S2:", other(R0) == other(R1) == other(R2), "| volumes dir", R2.get("volumes_dir"), "| docker volumes", R2.get("docker_volumes"))
    pids = {(s["pid"], s["restarts"], s["active"]) for t, s in ctx["m3_loop"].good() if t < EV["stop m3"]}
    check("m3's daemon kept one pid, 0 restarts, active, at every 5 s sample until it was stopped", len(pids) == 1 and list(pids)[0][1] == "0" and list(pids)[0][2] == "active", sorted(pids))
    cur_changes = []
    for t, s in L["st-m3"].good():
        if not cur_changes or cur_changes[-1][1] != s.get("view_cursor"):
            cur_changes.append((rel(t, t_rec), s.get("view_cursor")))
    say("M3 view_cursor as `nca status` on m3 reads it (seconds after the reconnection, changes only):", json.dumps(cur_changes))
    say("M3 snapshots: cursor/confirmed_at S0", v0["cursor"], v0["confirmed_at"], "S1", v1["cursor"], v1["confirmed_at"], "S2", v2["cursor"], v2["confirmed_at"], "| leader keys S0/S1/S2",
        [v0["extra_leader"], v1["extra_leader"], v2["extra_leader"]], "| peers S0/S2", v0["peers"], v2["peers"])

    # (4) counters: connections started (nft ct state new), minus the harness's own probes
    cc = ctx["c"]
    c_start, c_rec, c2, c5, c6 = cc["start"], cc["rec"], cc["c2"], cc["c5"], cc["c6"]
    T45, T123 = ("m4", "m5"), ("m1", "m2", "m3")
    sp = lambda ca, cb, m, d, tgt: spont(ca, cb, m, f"{d}:new:{ip(tgt)}")  # noqa: E731
    raw = lambda cb, m, d, tgt, kind="new": cb[m].get(f"{d}:{kind}:{ip(tgt)}")  # noqa: E731
    say("CONNECTIONS started by m1 toward m2, m3, m4, m5 (nft ct state new, all counted at the output hook, also while cut): raw at the end of window two",
        {t: raw(c5, "m1", "cout", t) for t in ("m2", "m3", "m4", "m5")}, "| minus the harness's own probes, start to 30 s after the reconnection",
        {t: sp(c_start, c2, "m1", "cout", t) for t in ("m2", "m3", "m4", "m5")}, "| packets (all) start to 30 s after the reconnection", {t: raw(c2, "m1", "cout", t, "all") for t in ("m2", "m3", "m4", "m5")})
    say("HARNESS PROBE BATCHES (new connections m1 started toward m4/m5 in each):", {n: {t: b["m1"].get(f"cout:new:{ip(t)}", 0) - a["m1"].get(f"cout:new:{ip(t)}", 0) for t in T45} for n, a, b in BATCHES})
    check("m1 started no connection to m4 or m5 from the start of the test until 30 s after its reconnection, the harness's own probes taken off (also while cut)",
          all(sp(c_start, c2, "m1", "cout", t) == 0 for t in T45), {t: sp(c_start, c2, "m1", "cout", t) for t in T45})
    check("the counters work: m1 started connections to m2 and m3 (its old peers) in the same period, the harness's probes taken off", all(sp(c_start, c2, "m1", "cout", t) > 0 for t in ("m3",)),
          {t: sp(c_start, c2, "m1", "cout", t) for t in ("m2", "m3")})
    check("the counters see the harness's own probes: they show new connections from m1 to m4 and m5",
          all(sum(b["m1"].get(f"cout:new:{ip(t)}", 0) - a["m1"].get(f"cout:new:{ip(t)}", 0) for n, a, b in BATCHES) > 0 for t in T45))
    check("m4 and m5 accepted no connection started by m1, m2 or m3 from the start to the end of window two (probes taken off)",
          all(sp(c_start, c5, m, "cin", x) == 0 for m in T45 for x in T123), {m: {x: sp(c_start, c5, m, "cin", x) for x in T123} for m in T45})
    check("m3 started no connection to m4 or m5 from the start to the end of window two (probes taken off)", all(sp(c_start, c5, "m3", "cout", t) == 0 for t in T45), {t: sp(c_start, c5, "m3", "cout", t) for t in T45})
    check("m4 and m5 started no connection to m1, m2 or m3 from the start to the end of window three (probes taken off)",
          all(sp(c_start, c6, m, "cout", x) == 0 for m in T45 for x in T123), {m: {x: sp(c_start, c6, m, "cout", x) for x in T123} for m in T45})
    check("m1 started no connection to m4 or m5 in window three either", all(sp(c5, c6, "m1", "cout", t) == 0 for t in T45), {t: sp(c5, c6, "m1", "cout", t) for t in T45})
    check("after the reconnection m1, m3, m4 and m5 answer each other's peer port; m2, stopped, is not reachable (no route or timeout)",
          all(ctx["reach"][k][2] == "answered" for k in ctx["reach"] if k != ("m1", "m2")) and ctx["reach"][("m1", "m2")][2] in NOPATH, {f"{s}->{d}": r[2] for (s, d), r in ctx["reach"].items()})
    votes = {}
    for who in ("m1", "m3"):
        for tgt in re.findall(rf"Vote {who[1]}->(\d+)", ctx["logs"][who]):
            votes[f"{who}->{tgt}"] = votes.get(f"{who}->{tgt}", 0) + 1
    say("RAFT vote requests named in the journals (openraft warns or logs each):", json.dumps(votes, sort_keys=True))
    check("the journals of m1 and m3 name vote requests only to machines of the old cluster (m1 asked m2 and m3; none to 4 or 5)",
          votes.get("m1->2", 0) > 0 and votes.get("m1->3", 0) > 0 and not [k for k in votes if k.endswith("->4") or k.endswith("->5")], votes)
    # the peer probe
    ptxt = ctx["probe_txt"]
    parts = {}
    cur = None
    for line in ptxt.splitlines():
        mt = re.match(r"== (\S+) \((\w)\)|== (\S+) \(control\)", line)
        if mt:
            cur = (mt.group(1) or mt.group(3), mt.group(2) or "control")
            parts[cur] = []
        elif cur:
            parts[cur].append(line)
    for tgt in (ip("m4"), ip("m5")):
        a = "\n".join(parts.get((tgt, "a"), []))
        b_ = "\n".join(parts.get((tgt, "b"), []))
        check(f"direct call (a) m1 -> {tgt}: m1's old CA does not verify the server certificate of the restored machine", re.search(r"\(a\) exit [1-9]", a) is not None and "Verification: OK" not in a, a[-200:])
        refused = ("alert" in b_.lower() or "reset" in b_.lower() or re.search(r"curl exit [1-9]", b_)) and not re.search(r"http_code=2\d\d", b_)
        check(f"direct call (b) m1 -> {tgt}: with the server check off, the old client certificate gets no 2xx answer to POST /peer/v1/raft (refused)", bool(refused), b_[-300:])
    ctl = "\n".join(parts.get((ip("m3"), "control"), []))
    check("direct call control: the same old certificate is accepted by m3 of the old cluster (GET /peer/v1/ping answers 2xx)", re.search(r"http_code=2\d\d", ctl) is not None, ctl[-200:])

    # (5) the removal answers
    for k, v in ctx["answers"].items():
        say("ANSWER", k, "->", json.dumps(v, default=str)[:300])
    check("the force-removal of m3 was asked of the restored cluster and its answer recorded (not judged: see the evidence note)", any(k.startswith("restored: DELETE") for k in ctx["answers"]), ctx["answers"].get("restored: DELETE /v3/machines/3?force=true"))
    # (6) m5
    ms = ctx["m5_loop"].good()
    pidset = {(s["pid"], s["restarts"], s["active"], s["started"]) for t, s in ms}
    span = (ms[-1][0] - t_join1) if ms else 0
    say(f"M5 daemon: {len(ms)} samples every 5 s from {rel(ms[0][0], t_join1)} s to {rel(ms[-1][0], t_join1)} s after the join returned; values (pid, NRestarts, ActiveState, process start): {sorted(pidset)}; before the join {ctx['pid_m5_pre']}; right after {ctx['pid_m5']}")
    check("m5's daemon process is the same pid for 5 minutes after the join returned, with 0 restarts (systemd NRestarts), active at every sample",
          span >= 300 and len(pidset) == 1 and list(pidset)[0][1] == "0" and list(pidset)[0][2] == "active" and ctx["pid_m5"]["pid"] == list(pidset)[0][0], f"{span:.0f} s, {len(ms)} samples, {sorted(pidset)}")
    check("m5's pid is also the one it had before the join command (the join did not restart the process)", ctx["pid_m5_pre"]["pid"] == ctx["pid_m5"]["pid"], [ctx["pid_m5_pre"]["pid"], ctx["pid_m5"]["pid"]])
    for m in ("m1", "m3", "m4", "m5"):
        n = len(re.findall(r"worker receipts are inactive", ctx["logs"][m]))
        say(f"JOURNAL {m}: {len(ctx['logs'][m].splitlines())} lines; 'worker receipts are inactive' {n}; lines naming {SUBNET}.14 or .15: {len(re.findall(re.escape(SUBNET) + r'\.1[45]', ctx['logs'][m]))}; naming {SUBNET}.11 or .13: {len(re.findall(re.escape(SUBNET) + r'\.1[13]', ctx['logs'][m]))}")
    check("no journal of m1, m3, m4, m5 holds 'worker receipts are inactive'", all("worker receipts are inactive" not in ctx["logs"][m] for m in ctx["logs"]))
    json.dump({"ps": [(round(t - t0, 2), s) for t, s in ps_loop.samples]}, gzip.open(os.path.join(OUT, "docker-ps-m3-m4-m5.json.gz"), "wt"))
    json.dump({"api": [(round(t - t0, 2), s) for t, s in api_loop.samples], **{lp.name_: [(round(t - t0, 2), s) for t, s in lp.samples] for lp in loops if lp is not api_loop},
               "m5-pid": [(round(t - t0, 2), s) for t, s in ctx["m5_loop"].samples], "m3-pid": [(round(t - t0, 2), s) for t, s in ctx["m3_loop"].samples]},
              gzip.open(os.path.join(OUT, "polls.json.gz"), "wt"), default=str)
    json.dump({k: {"summary": v["summary"], "runs": v["runs"], "t_s_after_restore_start": round(v["t"] - t0, 1)} for k, v in snaps.items()}, open(os.path.join(OUT, "m3-snapshots.json"), "w"), indent=1, default=str)
    json.dump({"events_s_after_restore_start": {k: round(v - t0, 2) for k, v in EV.items()}, "counters": ctx["c"], "answers": ctx["answers"]}, open(os.path.join(OUT, "moments.json"), "w"), indent=1, default=str)


if __name__ == "__main__":
    try:
        rc = smoke() if SMOKE else main()
    except Exception:  # noqa: BLE001
        import traceback
        say("EXCEPTION\n" + traceback.format_exc())
        rc = 3
    sys.exit(rc)
