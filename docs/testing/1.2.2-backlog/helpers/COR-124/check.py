#!/usr/bin/env python3
"""COR-124: backup writes one consistent state copy. Expectations: expectations.md (written before the run).

Usage (fleet of 5 machines up, ``enroll.py`` done):  python3 check.py OUT_DIR [--seeds 1,2,...]

Per seed (``random.Random(seed)``): two apps a and b with 3 revisions; a client thread sends ``cluster.deploy(a, b)`` every
100 ms (each call changes the scale of both and a route of a); ``nca cluster backup -o FILE`` runs on the standby (odd
seeds) or on a follower voter (even seeds) while the client sends; the file is restored on the fresh machine m5 and read
through the API; the restored state is compared with the source's history. Keys and the backup files stay under $LIVE_WORK
(mode 0600), never in OUT_DIR.
"""
import gzip
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import restore_lib as R  # noqa: E402

CLONE = os.environ.get("LIVE_CLONE", "t5")
sys.path.insert(0, os.path.expanduser(f"~/nca123/{CLONE}/sdk/python/src"))
from nabedra_container_apps import App, Cluster, Route  # noqa: E402

IMG = f"{R.SUBNET}.29:5000/live/busybox:stable"
IDLE = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
HTTPD = ["httpd", "-f", "-p", "8080", "-h", "/tmp"]
CONTROLLERS = ["m1", "m2", "m3", "m4"]
RESTORE_ON = "m5"
WITNESS = "c124w"
EVENT_ACTIONS = {"create", "start", "die", "kill", "stop", "restart", "destroy", "oom", "pause", "unpause", "rename"}
NAME_RE = re.compile(r"^nca-(?P<app>c124s\d\d[ab]|c124w)-main-(?P<slot>\d+)-g(?P<gen>\d+)$")

OUT = None
LOG = None
RESULTS = []
FAILS = []


def say(*a):
    line = time.strftime("%H:%M:%S") + " " + " ".join(str(x) for x in a)
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def check(seed, name, ok, **detail):
    ok = bool(ok)
    say(("PASS " if ok else "FAIL ") + f"[seed {seed}] {name}", json.dumps(detail, default=str)[:400] if detail else "")
    RESULTS.append({"seed": seed, "name": name, "ok": ok, **detail})
    if not ok:
        FAILS.append((seed, name))
    return ok


def decl(seed, k):
    """The two declarations of deploy number k of a seed."""
    tag = f"c124s{seed:02d}"
    a = App(tag + "a", image=IMG, port=8080, scale=2 + k % 3, reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi",
            command=HTTPD, routes=[Route(f"s{seed:02d}.cor124.test", path=f"/k{k}", https=False)])
    b = App(tag + "b", image=IMG, port=None, scale=2 + (k + 1) % 3, reserved_cpu=0.05, reserved_memory="32Mi",
            max_memory="64Mi", command=IDLE)
    return a, b


def strip_version(d):
    return {k: v for k, v in d.items() if k != "version"}


# ---- containers and Docker events --------------------------------------------------------------------------------

def container_snapshot(seed_tag):
    """name -> {machine, id, state, started, restarts, created} for the seed's apps and the witness on the 4 controllers."""
    script = ("ids=$(docker ps -aq --no-trunc --filter name=nca-%s --filter name=nca-%s); "
              "[ -z \"$ids\" ] || docker inspect --format '{{.Id}}|{{.Name}}|{{.State.Status}}|{{.State.StartedAt}}|"
              "{{.RestartCount}}|{{.Created}}' $ids" % (seed_tag, WITNESS))
    snap = {}
    for m in CONTROLLERS:
        rc, out, err = R.mx(m, "sh", "-c", script, timeout=60)
        if rc:
            raise RuntimeError(f"snapshot on {m} exited {rc}: {err.decode(errors='replace')[:200]}")
        for line in out.decode().splitlines():
            f = line.split("|")
            if len(f) == 6:
                name = f[1].lstrip("/")
                snap[name] = {"machine": m, "id": f[0], "state": f[2], "started": f[3], "restarts": int(f[4]), "created": f[5]}
    return snap


def persistent(name):
    mo = NAME_RE.match(name)
    return bool(mo) and (mo["app"] == WITNESS or int(mo["slot"]) < 2)


class Events:
    """``docker events`` of each controller's inner Docker, one file per machine (container events only)."""

    def __init__(self, tag):
        self.procs = {}
        self.files = {}
        for m in CONTROLLERS:
            path = os.path.join(OUT, f"events-{tag}-{m}.jsonl")
            self.files[m] = path
            self.procs[m] = subprocess.Popen(
                ["docker", "exec", R.ctr(m), "timeout", "300", "docker", "events", "--filter", "type=container",
                 "--format", "{{json .}}"], stdout=open(path, "w"), stderr=subprocess.DEVNULL)

    def stop(self):
        for m, p in self.procs.items():
            R.mx(m, "sh", "-c", "pkill -f 'docker events --filter type=container' || true", timeout=30)
            time.sleep(0.2)
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()

    def read(self):
        """[(time, machine, name, action)] of the container events whose container is a pod of this check."""
        rows = []
        for m, path in self.files.items():
            for line in open(path):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                name = (e.get("Actor") or {}).get("Attributes", {}).get("name", "")
                if NAME_RE.match(name):
                    rows.append((e.get("timeNano", 0) / 1e9, m, name, e.get("Action", e.get("status", ""))))
        return sorted(rows)


# ---- the client --------------------------------------------------------------------------------------------------

class Client(threading.Thread):
    """One SDK client: ``cluster.deploy(a, b)`` every 100 ms (the next call starts at the later of the previous start +
    100 ms and the previous end), numbers k0, k0 + 1, ... until stopped."""

    def __init__(self, cluster, seed, k0):
        super().__init__(daemon=True)
        self.cluster, self.seed, self.k = cluster, seed, k0
        self.stop_flag = threading.Event()
        self.calls = []

    def run(self):
        nxt = time.time()
        while not self.stop_flag.is_set():
            now = time.time()
            if now < nxt:
                self.stop_flag.wait(nxt - now)
                continue
            rec = {"k": self.k, "ts": now}
            try:
                dep = self.cluster.deploy(*decl(self.seed, self.k))
                rec.update(ok=True, rev=dep.revision, action=dep.action)
            except Exception as e:  # noqa: BLE001 - recorded, judged later
                rec.update(ok=False, rev=None, action=None, err=f"{type(e).__name__}: {str(e)[:200]}")
            rec["te"] = time.time()
            self.calls.append(rec)
            self.k += 1
            nxt = max(now + 0.1, rec["te"])


# ---- one seed -----------------------------------------------------------------------------------------------------

def role_of(m):
    rc, body = R.nca(m, "status")
    return body["local"]["role"] if isinstance(body, dict) and "local" in body else None


def reset_fresh_machine():
    t = time.time()
    rc, out, err = R.mx(RESTORE_ON, "nca", "uninstall", "--purge", timeout=300)
    rc2, out2, err2 = R.mx(RESTORE_ON, "nca", "install", timeout=300)
    ok = R.wait_until("socket on fresh machine", lambda: R.mx(RESTORE_ON, "test", "-S", "/run/nca/nca.sock")[0] == 0, 90, every=1)
    return {"uninstall_rc": rc, "install_rc": rc2, "socket": bool(ok), "seconds": round(time.time() - t, 1)}


def run_seed(seed, key, apis):
    rng = random.Random(seed)
    tag = f"c124s{seed:02d}"
    aid, bid = tag + "a", tag + "b"
    kind = "standby" if seed % 2 == 1 else "follower"
    draw_follower = rng.random()
    ep = rng.choice(CONTROLLERS)
    n_ticks = rng.randint(3, 12)
    phase = rng.uniform(0, 0.1)
    tail = rng.uniform(0.2, 0.6)
    rec = {"seed": seed, "kind": kind, "client_endpoint": ep, "ticks_before_command": n_ticks, "phase_s": round(phase, 4),
           "tail_s": round(tail, 3), "load_start": R.load()}
    say(f"=== seed {seed} ({kind}) client via {ep}, command after {n_ticks} ticks + {phase:.3f} s, load {rec['load_start']}")
    src = apis["m1"]
    st0 = src.get("/v3/cluster/status")
    roles = {m: role_of(m) for m in CONTROLLERS}
    voters = st0["voter_ids"]
    leader = st0["leader_id"]
    mid = lambda m: f"{int(m[1:]):016d}"  # noqa: E731 - machine mK has the ID 000...0K
    followers = [m for m in CONTROLLERS if roles[m] == "voter" and mid(m) != leader]
    standbys = [m for m in CONTROLLERS if roles[m] == "standby"]
    bm = standbys[0] if kind == "standby" else followers[int(draw_follower * len(followers))]
    rec.update(roles=roles, leader_start=leader, voters=voters, backup_machine=bm, healthy=st0.get("quorum_available"))
    say(f"roles {roles}; leader {leader}; backup on {bm} ({roles[bm]})")
    cl = Cluster(f"https://{R.ip(ep)}:7400", api_key=key)
    events = None
    try:
        # the 3 revisions
        init = []
        for k in range(3):
            t = time.time()
            dep = cl.deploy(*decl(seed, k))
            init.append({"k": k, "ts": t, "te": time.time(), "rev": dep.revision, "action": dep.action})
        rec["init"] = init
        rec["noop_repeat"] = None
        t = time.time()
        dep.wait_ready(timeout="4m")  # the pods of the third revision are ready
        rec["init_ready_s"] = round(time.time() - t, 1)
        time.sleep(2)
        events = Events(tag)
        time.sleep(0.5)
        t_base = time.time()
        base = container_snapshot(tag)
        rec["baseline_containers"] = base
        persistent_names = sorted(n for n in base if persistent(n))
        say(f"baseline: {len(base)} containers, {len(persistent_names)} persistent: " + ", ".join(persistent_names))

        # the client and the command
        client = Client(cl, seed, 3)
        t_client = time.time()
        client.start()
        time.sleep(max(0.0, t_client + n_ticks * 0.1 + phase - time.time()))
        bfile = f"/root/c124-s{seed:02d}.db"
        R.mx(bm, "rm", "-f", bfile)
        up0 = open("/proc/loadavg").read().split()[0]
        t_cmd = time.time()
        rc, out, err = R.mx(bm, "nca", "--json", "cluster", "backup", "-o", bfile, timeout=300)
        t_cmd_end = time.time()
        rec["backup"] = {"machine": bm, "role": roles[bm], "t_cmd": t_cmd, "t_end": t_cmd_end, "rc": rc, "seconds": round(t_cmd_end - t_cmd, 3),
                         "stdout": out.decode(errors="replace")[:300], "stderr": err.decode(errors="replace")[:300], "load": up0}
        time.sleep(tail)
        client.stop_flag.set()
        client.join(60)
        time.sleep(1.5)
        t_final = time.time()
        final = container_snapshot(tag)
        events.stop()
        ev = events.read()
        calls = client.calls
        rec["calls"] = calls
        say(f"backup rc {rc} in {rec['backup']['seconds']} s; client sent {len(calls)} calls; load {R.load()}")

        # E1
        allcalls = init + calls
        revs = [c["rev"] for c in allcalls if c.get("ok", True)]
        check(seed, "1 every deploy call returned, none raised", all(c.get("ok", True) for c in calls) and len(calls) >= 1,
              sent=len(calls), failed=[c for c in calls if not c.get("ok", True)][:3])
        check(seed, "1 actions are created/updated, revisions rise by 1",
              init[0]["action"] == "created" and all(c["action"] == "updated" for c in init[1:] + calls)
              and all(b - a == 1 for a, b in zip(revs, revs[1:])), first=revs[:1], last=revs[-1:], noop_repeat=rec["noop_repeat"])
        # E2
        check(seed, "2 backup exits 0", rc == 0, rc=rc, stderr=rec["backup"]["stderr"])
        if rc:
            return rec
        # copy files out; authority from a voter
        os.makedirs(R.WORK, exist_ok=True)
        files = {}
        a_machine = "m1" if roles["m1"] == "voter" else followers[0]
        afile = f"/root/c124-s{seed:02d}-authority.json"
        R.mx(a_machine, "rm", "-f", afile)
        rca, outa, erra = R.mx(a_machine, "nca", "--json", "cluster", "restore-authority", "--out", afile, timeout=120)
        rec["authority_rc"] = rca
        for src_m, srcf, name in ((bm, bfile, "db"), (a_machine, afile, "authority")):
            p = os.path.join(R.WORK, f"seed{seed:02d}-{name}")
            R.run(["docker", "cp", f"{R.ctr(src_m)}:{srcf}", p])
            os.chmod(p, 0o600)
            data = open(p, "rb").read()
            files[name] = {"path": p, "bytes": len(data), "sha256": R.sha(data)}
        rec["files"] = {k: {kk: vv for kk, vv in v.items() if kk != "path"} for k, v in files.items()}
        rc_mode, mode_out, _ = R.mx(bm, "stat", "-c", "%a", bfile)
        check(seed, "2 backup file exists, mode 0600, non-empty", files["db"]["bytes"] > 0 and mode_out.decode().strip() == "600",
              bytes=files["db"]["bytes"], mode=mode_out.decode().strip())

        # restore on the fresh machine
        r = R.restore(RESTORE_ON, files, f"c124-restored-{seed:02d}", f"s{seed:02d}")
        rec["restore"] = {"rc": r["rc"], "seconds": round(r["t_end"] - r["t_start"], 1), "body": r["body"], "stderr": r["stderr"]}
        check(seed, "3 nca init --restore exits 0 on the fresh machine", r["rc"] == 0 and bool(r["key"]), rc=r["rc"], seconds=rec["restore"]["seconds"])
        if not r["key"]:
            return rec
        rapi = R.Api(R.ip(RESTORE_ON), r["key"])
        apps_ids = [aid, bid, WITNESS]
        rst = rapi.get("/v3/cluster/status")
        Rrev = rst["revision"]
        rlist = rapi.items("/v3/apps")
        rget = {i: rapi.get(f"/v3/apps/{i}") for i in apps_ids}
        rhist = {i: rapi.items(f"/v3/apps/{i}/history") for i in apps_ids}
        # source, read after the client stopped
        sst = src.get("/v3/cluster/status")
        shist = {i: src.items(f"/v3/apps/{i}/history") for i in apps_ids}
        rec["restored"] = {"revision": Rrev, "status": rst, "list_ids": [x["id"] for x in rlist],
                           "versions": {i: rget[i].get("version") for i in apps_ids},
                           "hist_ids": {i: [h["id"] for h in rhist[i]] for i in apps_ids}}
        rec["source_end"] = {"revision": sst["revision"], "leader": sst["leader_id"],
                             "hist_ids": {i: [h["id"] for h in shist[i]] for i in apps_ids}}
        rec["raw_restored"] = {"list": rlist, "get": rget, "history": rhist}
        rec["raw_source_history"] = shist

        # E4
        list_ids = sorted(x["id"] for x in rlist)
        check(seed, "4 restored app list is exactly a, b and the witness", list_ids == sorted(apps_ids), ids=list_ids)
        by_id = {x["id"]: x for x in rlist}
        check(seed, "4 every list item equals the app's get", all(strip_version(by_id.get(i, {})) == strip_version(rget[i]) for i in apps_ids))

        # E5
        sh_by = {i: {h["id"]: h for h in shist[i]} for i in apps_ids}
        rh_by = {i: {h["id"]: h for h in rhist[i]} for i in apps_ids}
        acked = [c for c in allcalls if c["te"] < t_cmd]
        acked_revs = [c["rev"] for c in acked]
        missing, differ, wrong = [], [], []
        for c in acked:
            for i, which in ((aid, 0), (bid, 1)):
                h = rh_by[i].get(c["rev"])
                if h is None:
                    missing.append((i, c["rev"]))
                    continue
                if h != sh_by[i].get(c["rev"]):
                    differ.append((i, c["rev"]))
                want = decl(seed, c["k"])[which].to_dict()
                if h["spec"].get("scale") != want["scale"] or h["spec"].get("routes") != want["routes"]:
                    wrong.append((i, c["rev"]))
        src_has_all = all(c["rev"] in sh_by[aid] and c["rev"] in sh_by[bid] for c in allcalls if c.get("ok", True))
        check(seed, "5 restored histories hold every revision acknowledged before the command (equal to the source's entries)",
              not missing and not differ and not wrong and len(acked) >= 3,
              acknowledged=len(acked), max_acked=max(acked_revs), missing=missing[:3], differ=differ[:3], wrong=wrong[:3])
        check(seed, "5 harness: the source holds every revision a call returned", src_has_all, calls=len(allcalls))

        # E6
        max_sent_before_exit = max(c["rev"] for c in allcalls if c.get("ok", True) and c["ts"] < t_cmd_end)
        check(seed, "6 R is between the last acknowledged revision and the last sent before the command exited",
              max(acked_revs) <= Rrev <= max_sent_before_exit, R=Rrev, max_acked=max(acked_revs), max_sent=max_sent_before_exit,
              source_revision_end=sst["revision"])

        # E7
        ha, hb = rh_by[aid].get(Rrev), rh_by[bid].get(Rrev)
        check(seed, "7 both apps have a history entry R", ha is not None and hb is not None, R=Rrev)
        if ha is not None and hb is not None:
            check(seed, "7 declaration of a (get and list) equals history entry R exactly",
                  strip_version(rget[aid]) == ha["spec"] and strip_version(by_id[aid]) == ha["spec"],
                  version=rget[aid].get("version"))
            check(seed, "7 declaration of b (get and list) equals history entry R exactly",
                  strip_version(rget[bid]) == hb["spec"] and strip_version(by_id[bid]) == hb["spec"],
                  version=rget[bid].get("version"))
            m = re.fullmatch(r"/k(\d+)", (ha["spec"].get("routes") or [{}])[0].get("path", ""))
            kR = int(m.group(1)) if m else None
            deploy_k = {c["k"]: c for c in allcalls if c.get("ok", True)}
            agree = (kR is not None and deploy_k.get(kR, {}).get("rev") == Rrev and ha["spec"]["scale"] == 2 + kR % 3
                     and hb["spec"]["scale"] == 2 + (kR + 1) % 3)
            check(seed, "7 the two apps agree on one deploy (route of a, scales of a and b, revision of that deploy)", agree,
                  k=kR, a_scale=ha["spec"]["scale"], b_scale=hb["spec"]["scale"], rev_of_k=deploy_k.get(kR, {}).get("rev"))
        wit_ok = rhist[WITNESS] and strip_version(rget[WITNESS]) == rhist[WITNESS][0]["spec"]
        check(seed, "7 the witness equals its newest history entry", bool(wit_ok))

        # E8
        prefix_ok = True
        detail = {}
        for i in (aid, bid):
            want = [h for h in shist[i] if h["id"] <= Rrev]
            ok_i = rhist[i] == want
            prefix_ok &= ok_i
            detail[i] = {"restored_ids": len(rhist[i]), "source_ids_le_R": len(want), "newest_restored": rhist[i][0]["id"] if rhist[i] else None}
        check(seed, "8 restored history of a and of b is exactly the source's history cut at R", prefix_ok, R=Rrev, **detail)

        # E9
        changed = []
        for n in persistent_names:
            b0, b1 = base[n], final.get(n)
            if b1 is None or any(b0[x] != b1[x] for x in ("id", "started", "restarts")) or b1["state"] != "running" or b1["machine"] != b0["machine"]:
                changed.append({"name": n, "before": b0, "after": b1})
        pev = [e for e in ev if e[0] >= t_base and e[3] in EVENT_ACTIONS and persistent(e[2])]
        other = {}
        for e in ev:
            if e[0] >= t_base and e[3] in EVENT_ACTIONS and not persistent(e[2]):
                other[e[3]] = other.get(e[3], 0) + 1
        check(seed, "9 persistent pods keep their container (id, StartedAt, RestartCount, running) and have no container event",
              not changed and not pev and len(persistent_names) >= 6, persistent=len(persistent_names), changed=changed[:2],
              events=pev[:3])
        rec["pods"] = {"persistent": persistent_names, "events_other_pods": other, "events_persistent": pev,
                       "slot_ge2_containers_before": sorted(n for n in base if not persistent(n)),
                       "slot_ge2_containers_after": sorted(n for n in final if not persistent(n))}

        # E10 (measured)
        overlap = [c for c in calls if c["ts"] < t_cmd_end and c["te"] > t_cmd]
        during = [c for c in calls if t_cmd <= c["ts"] <= t_cmd_end]
        before_cmd = [c for c in calls if c["te"] < t_cmd]
        gaps = [round(b["ts"] - a["ts"], 3) for a, b in zip(calls, calls[1:])]
        rec["overlap"] = {"calls_overlapping_command": len(overlap), "calls_started_inside_command": len(during),
                          "calls_before_command": len(before_cmd), "calls_after_command": len(calls) - len(before_cmd) - len(overlap),
                          "median_call_s": round(sorted(c["te"] - c["ts"] for c in calls)[len(calls) // 2], 3),
                          "median_gap_s": sorted(gaps)[len(gaps) // 2] if gaps else None, "max_gap_s": max(gaps) if gaps else None}
        check(seed, "10 (measured) client calls overlapped the command", True, **rec["overlap"])
        rec["R_minus_max_acked"] = Rrev - max(acked_revs)
        return rec
    finally:
        rec["load_end"] = R.load()
        if events is not None:
            try:
                events.stop()
            except Exception:  # noqa: BLE001
                pass
        rec["reset_fresh_machine"] = reset_fresh_machine()
        for i in (aid, bid):
            try:
                cl.apps.remove(i)
            except Exception as e:  # noqa: BLE001
                say(f"remove {i}: {type(e).__name__}: {str(e)[:100]}")
        cl.close()


def main():
    global OUT, LOG
    OUT = os.path.abspath(sys.argv[1])
    os.makedirs(OUT, exist_ok=True)
    LOG = open(os.path.join(OUT, "check.log"), "w")
    seeds = list(range(1, 21))
    if "--seeds" in sys.argv:
        seeds = [int(x) for x in sys.argv[sys.argv.index("--seeds") + 1].split(",")]
    key = R.read_key("src")
    apis = {m: R.Api(R.ip(m), key) for m in CONTROLLERS}
    say("start", time.strftime("%Y-%m-%d"), "uptime:", open("/proc/loadavg").read().strip())
    say("binary on m1:", R.mx("m1", "sha256sum", "/usr/local/bin/nca")[1].decode().split()[0], "version", R.mx("m1", "nca", "version")[1].decode().strip())
    st = apis["m1"].get("/v3/cluster/status")
    say("cluster", {k: st[k] for k in ("revision", "leader_id", "voter_ids", "quorum_available", "machine_count")})
    # the witness
    cl = Cluster(f"https://{R.ip('m1')}:7400", api_key=key)
    dep = cl.deploy(App(WITNESS, image=IMG, port=None, scale=2, reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", command=IDLE))
    dep.wait_ready(timeout="4m")
    cl.close()
    say("witness ready at revision", dep.revision)
    allrec = []
    for seed in seeds:
        try:
            rec = run_seed(seed, key, apis)
        except Exception as e:  # noqa: BLE001 - the seed fails, the next one runs
            import traceback
            say(f"EXCEPTION in seed {seed}: {type(e).__name__}: {str(e)[:300]}")
            say(traceback.format_exc()[-1500:])
            check(seed, "harness: seed ran to its end", False, error=f"{type(e).__name__}: {str(e)[:200]}")
            rec = {"seed": seed, "exception": f"{type(e).__name__}: {str(e)[:300]}"}
        allrec.append(rec)
        with gzip.open(os.path.join(OUT, f"seed-{seed:02d}.json.gz"), "wt") as f:
            json.dump(rec, f, default=str)
    # summary table
    bad = sorted({s for s, _ in FAILS})
    with open(os.path.join(OUT, "table.tsv"), "w") as f:
        f.write("seed\tkind\tbackup_on\tbackup_rc\tbackup_s\tcalls\toverlap\tR\tR-max_acked\tchecks_failed\tload_start\tload_end\n")
        for rec in allrec:
            s = rec["seed"]
            fl = [n for (ss, n) in FAILS if ss == s]
            f.write("\t".join(str(x) for x in (
                s, rec.get("kind"), rec.get("backup_machine"), (rec.get("backup") or {}).get("rc"), (rec.get("backup") or {}).get("seconds"),
                len(rec.get("calls") or []), (rec.get("overlap") or {}).get("calls_overlapping_command"),
                (rec.get("restored") or {}).get("revision"), rec.get("R_minus_max_acked"), len(fl), rec.get("load_start"), rec.get("load_end"))) + "\n")
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, default=str)
    n_pass = sum(1 for r in RESULTS if r["ok"])
    say(f"checks {n_pass} of {len(RESULTS)} hold; seeds with a failed check: {bad}; uptime {open('/proc/loadavg').read().strip()}")
    sys.exit(1 if FAILS else 0)


if __name__ == "__main__":
    main()
