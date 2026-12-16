#!/usr/bin/env python3
"""EDGE-030: `nca init --restore` on a machine that already holds cluster state is refused and nothing changes.

Run on the WSL host with the machines of up.sh running (m1 init, m2 and m3 joined: cluster A; m4: cluster B;
m5: unenrolled). Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE. Usage: check.py OUTDIR

What it does, in order:
  1. deploys an app on A (3 pods) and on B (1 pod), takes a backup and a restore authority of each;
  2. snapshots every machine twice, 65 s apart, with no attempt in between, to find what the daemon writes by itself;
  3. restore attempts with the daemon running: m1 and m2 of A, each with backup A and backup B (4 attempts);
  4. the same four attempts with the daemon stopped (`nca stop`), then `nca start` and a check that the machine is back;
  5. shuts B down, restores B's backup on the fresh m5, stops m5's daemon at once and makes one attempt with it
     stopped (the machine's name may not be cached yet: see cached_name), starts it again, then two attempts on m5
     with the daemon running (backup B, backup A).
Before and after each attempt it snapshots the machine (tls hashes, every file of /var/lib/nca with its hash,
identity rows, replicated log prefix, cluster and machine id, containers with start times, daemon pid), and after each
it makes a write through that machine and reads it back from another machine. Exit status 0 only when every
assertion holds. Nothing that looks like a key or token is written to the output files.
"""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

P = os.environ["LIVE_PREFIX"]
S = os.environ["LIVE_SUBNET_PREFIX"]
HOME = os.path.expanduser("~")
W = os.environ.get("LIVE_WORK", f"{HOME}/nca123/live-{P}")
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../../../.."))
OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "run.log"), "w")
IP = {f"m{i}": f"{S}.{10 + i}" for i in range(1, 6)}
CLUSTER = {"m1": "A", "m2": "A", "m3": "A", "m4": "B", "m5": "R"}  # R: restored from B on m5
ALL = ["m1", "m2", "m3", "m4", "m5"]
IDLE_SECONDS = 65
results = []
info = []

SECRET_RE = re.compile(r"nca_v1\.[A-Za-z0-9_-]{16}[A-Za-z0-9_.-]*|nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9_-]*"
                       r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\\n]*[A-Za-z0-9+/]{20}")


def redact(text):
    return SECRET_RE.sub("<secret>", text)


def say(*a):
    line = redact(" ".join(str(x) for x in a))
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def sh(args, inp=None, timeout=180):
    try:
        return subprocess.run(args, input=inp, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "timeout")


def mx(m, *cmd, inp=None, timeout=120):
    return sh(["docker", "exec", "-i", f"{P}-{m}", *cmd], inp=inp, timeout=timeout)


def nca(m, *args, inp=None, timeout=120):
    return mx(m, "nca", *args, inp=inp, timeout=timeout)


def nca_json(m, *args, timeout=60):
    r = mx(m, "nca", "--json", *args, timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"nca {args} on {m}: exit {r.returncode}: {redact(r.stderr[-300:])}")
    return json.loads(r.stdout)


def record(name, ok, detail):
    results.append((name, bool(ok), detail))
    say(("PASS " if ok else "FAIL ") + name + ": " + detail)


def wait_until(secs, fn, step=2):
    end = time.time() + secs
    while time.time() < end:
        try:
            if fn():
                return True
        except Exception:
            pass
        time.sleep(step)
    return False


# ------------------------------------------------------------------ snapshots
GATHER = r"""
cd /
echo '##list'
find /var/lib/nca -printf '%y %m %p\n' 2>/dev/null | sort
echo '##hash'
find /var/lib/nca /etc/nca/config.json -type f -exec sha256sum {} + 2>/dev/null | sort -k2
echo '##containers'
ids=$(docker ps -q --no-trunc 2>/dev/null)
[ -n "$ids" ] && docker inspect -f '{{.Id}} {{.Name}} {{.State.Running}} {{.State.StartedAt}}' $ids 2>/dev/null | sort
echo '##daemon'
systemctl show nca -p MainPID -p NRestarts -p ActiveState
"""


def gather(m):
    out = mx(m, "bash", "-c", GATHER, timeout=120).stdout
    sec, cur = {}, None
    for line in out.splitlines():
        if line.startswith("##"):
            cur = line[2:]
            sec[cur] = []
        elif cur:
            sec[cur].append(line)
    s = {}
    s["list"] = sec.get("list", [])
    s["hashes"] = {l.split()[1]: l.split()[0] for l in sec.get("hash", []) if len(l.split()) == 2}
    s["tls"] = {p: h for p, h in s["hashes"].items() if p.startswith("/var/lib/nca/tls/")}
    s["containers"] = {l.split()[0]: l.split()[1:] for l in sec.get("containers", []) if l.strip()}
    s["daemon"] = dict(l.split("=", 1) for l in sec.get("daemon", []) if "=" in l)
    return s


def db_parts(m, upto):
    d = tempfile.mkdtemp()
    res = {}
    try:
        for f in ("local.db", "local.db-wal", "local.db-shm", "raft.db", "raft.db-wal", "raft.db-shm"):
            sh(["docker", "cp", f"{P}-{m}:/var/lib/nca/{f}", d])
        c = sqlite3.connect(os.path.join(d, "local.db"))
        res["identity"] = {k: hashlib.sha256(v if isinstance(v, bytes) else str(v).encode()).hexdigest()
                           for k, v in c.execute("select key, value from identity order by key")}
        c.close()
        c = sqlite3.connect(os.path.join(d, "raft.db"))
        mx_idx = c.execute("select max(idx) from log").fetchone()[0]
        n = mx_idx if upto is None else upto
        h = hashlib.sha256()
        count = 0
        if n is not None:
            for idx, term, entry in c.execute("select idx, term, entry from log where idx <= ? order by idx", (n,)):
                h.update(f"{idx}:{term}:".encode() + bytes(entry))
                count += 1
        res["raft"] = {"upto": n, "entries": count, "max_idx_now": mx_idx, "sha256": h.hexdigest()}
        c.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return res


def status_parts(m):
    s = {}
    st = nca_json(m, "status")
    s["cluster_id"] = st["local"].get("cluster_id")
    s["machine"] = st["local"].get("machine")
    s["role"] = st["local"].get("role")
    s["initialised"] = st["local"].get("initialised")
    cs = nca_json(m, "cluster", "status")
    s["cluster"] = {"id": cs["id"], "name": cs["name"], "machine_count": cs["machine_count"],
                    "voter_ids": cs["voter_ids"], "quorum_available": cs["quorum_available"]}
    ms = nca_json(m, "machines")["items"]
    s["machines"] = sorted((x["id"], x["address"], x["role"], x["state"]) for x in ms)
    return s


def snapshot(m, upto=None, daemon_up=True):
    s = gather(m)
    for key, fn in (("db", lambda: db_parts(m, upto)), ("status", (lambda: status_parts(m)) if daemon_up else (lambda: None))):
        for _ in range(3):
            try:
                s[key] = fn()
                break
            except Exception as e:
                s[key] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
                time.sleep(5)
    return s


def snapshot_all(machines, upto=None):
    with ThreadPoolExecutor(len(machines)) as ex:
        futs = {m: ex.submit(snapshot, m, (upto or {}).get(m, {}).get("db", {}).get("raft", {}).get("upto") if upto else None)
                for m in machines}
        return {m: f.result() for m, f in futs.items()}


def volatile_of(a, b):
    """Files and identity keys that differ between two snapshots taken with no attempt in between."""
    files = {p for p in set(a["hashes"]) | set(b["hashes"]) if a["hashes"].get(p) != b["hashes"].get(p)}
    listing = set(a["list"]) ^ set(b["list"])
    files |= {l.split(" ", 2)[2] for l in listing}
    ia, ib = a["db"].get("identity", {}), b["db"].get("identity", {})
    keys = {k for k in set(ia) | set(ib) if ia.get(k) != ib.get(k)}
    return {"files": sorted(files), "identity": sorted(keys)}


def compare(b, a, vol, strict=False, daemon_same=True):
    """Differences between the snapshot before and the one after an attempt."""
    d = []
    vf = set() if strict else set(vol["files"])
    hb = {p: h for p, h in b["hashes"].items() if p not in vf}
    ha = {p: h for p, h in a["hashes"].items() if p not in vf}
    if hb != ha:
        d.append(("files", sorted(p for p in set(hb) | set(ha) if hb.get(p) != ha.get(p))))
    lb = sorted(l for l in b["list"] if l.split(" ", 2)[2] not in vf)
    la = sorted(l for l in a["list"] if l.split(" ", 2)[2] not in vf)
    if lb != la:
        d.append(("listing", sorted(set(lb) ^ set(la))))
    if b["tls"] != a["tls"]:
        d.append(("tls", sorted(p for p in set(b["tls"]) | set(a["tls"]) if b["tls"].get(p) != a["tls"].get(p))))
    ib, ia = b["db"].get("identity"), a["db"].get("identity")
    if ib is None or ia is None:
        d.append(("identity", "unreadable"))
    else:
        vi = set() if strict else set(vol["identity"])
        if {k: v for k, v in ib.items() if k not in vi} != {k: v for k, v in ia.items() if k not in vi}:
            d.append(("identity", sorted(k for k in set(ib) | set(ia) if ib.get(k) != ia.get(k) and k not in vi)))
    rb, ra = b["db"].get("raft"), a["db"].get("raft")
    if rb is None or ra is None or rb["sha256"] != ra["sha256"] or rb["entries"] != ra["entries"]:
        d.append(("raft", [rb, ra]))
    if b["containers"] != a["containers"]:
        d.append(("containers", sorted(set(map(str, b["containers"].items())) ^ set(map(str, a["containers"].items())))))
    if daemon_same and b["daemon"] != a["daemon"]:
        d.append(("daemon", [b["daemon"], a["daemon"]]))
    sb, sa = b.get("status"), a.get("status")
    if sb is not None and sa is not None and sb != sa:
        d.append(("status", [sb, sa]))
    if sb is not None and sa is None:
        d.append(("status", "unreadable after"))
    return d


# What a stop and start of the daemon rewrites by itself (measured by cycle.py on the first attempt: the same set with
# and without stopped restore attempts in between). The four databases change byte for byte at every start; their
# content that matters is compared through the identity rows and the log prefix instead. `last_leader` is the leader the
# machine saw last, `worker_authorization_lease` is renewed by the daemon.
RESTART_DB = [f"/var/lib/nca/{n}" for n in ("local.db", "raft.db", "state.db", "usage.db")]
RESTART_WALSHM = {p + s for p in RESTART_DB for s in ("-wal", "-shm")}
RESTART_FILES = set(RESTART_DB) | RESTART_WALSHM
RESTART_IDENTITY = {"last_leader", "worker_authorization_lease"}


def compare_restart(b, a):
    """Differences between two snapshots that span a stop and start of the daemon, or any long stretch of its running.
    Like compare(), but the four databases are not compared byte for byte (the identity rows other than the two the
    daemon rewrites, and the log prefix, stand for them) and the two rewritten identity keys are left out."""
    d = []
    hb = {p: h for p, h in b["hashes"].items() if p not in RESTART_FILES}
    ha = {p: h for p, h in a["hashes"].items() if p not in RESTART_FILES}
    if hb != ha:
        d.append(("files", sorted(p for p in set(hb) | set(ha) if hb.get(p) != ha.get(p))))
    lb = sorted(l for l in b["list"] if l.split(" ", 2)[2] not in RESTART_WALSHM)
    la = sorted(l for l in a["list"] if l.split(" ", 2)[2] not in RESTART_WALSHM)
    if lb != la:
        d.append(("listing", sorted(set(lb) ^ set(la))))
    if b["tls"] != a["tls"]:
        d.append(("tls", sorted(p for p in set(b["tls"]) | set(a["tls"]) if b["tls"].get(p) != a["tls"].get(p))))
    ib, ia = b["db"].get("identity"), a["db"].get("identity")
    if ib is None or ia is None:
        d.append(("identity", "unreadable"))
    else:
        fb = {k: v for k, v in ib.items() if k not in RESTART_IDENTITY}
        fa = {k: v for k, v in ia.items() if k not in RESTART_IDENTITY}
        if fb != fa:
            d.append(("identity", sorted(k for k in set(fb) | set(fa) if fb.get(k) != fa.get(k))))
    rb, ra = b["db"].get("raft"), a["db"].get("raft")
    if rb is None or ra is None or rb["sha256"] != ra["sha256"] or rb["entries"] != ra["entries"]:
        d.append(("raft", [rb, ra]))
    if b["containers"] != a["containers"]:
        d.append(("containers", sorted(set(map(str, b["containers"].items())) ^ set(map(str, a["containers"].items())))))
    sb, sa = b.get("status"), a.get("status")
    if sb is not None and sa is not None and sb != sa:
        d.append(("status", [sb, sa]))
    if sb is not None and sa is None:
        d.append(("status", "unreadable after"))
    return d


def cached_name(m):
    """The cluster name the machine's local.db caches in its view row (what the CLI of a stopped daemon can read), or
    None when the row or the name is not there. Reads a copy; touches nothing on the machine."""
    d = tempfile.mkdtemp()
    try:
        for f in ("local.db", "local.db-wal", "local.db-shm"):
            sh(["docker", "cp", f"{P}-{m}:/var/lib/nca/{f}", d])
        c = sqlite3.connect(os.path.join(d, "local.db"))
        row = c.execute("select json_extract(body, '$.settings.name') from view where id = 1").fetchone()
        c.close()
        return row[0] if row else None
    except Exception:
        return None
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ writes
SEQ = {"n": 0}


def write_through(m):
    """A write through machine m: set a secret, read it back on m and on every other running machine of its cluster."""
    SEQ["n"] += 1
    name = f"edge030-{m}-{SEQ['n']}"
    r = nca(m, "secret", "set", name, "--value-stdin", inp="v\n", timeout=60)
    if r.returncode:
        return False, f"secret set exit {r.returncode}: {redact(r.stderr.strip()[:160])}"
    peers = [x for x in ALL if CLUSTER[x] == CLUSTER[m] and x not in down]

    def has(x):
        return name in [i["name"] for i in nca_json(x, "secret", "list")["items"]]

    seen = {x: wait_until(30, lambda x=x: has(x), 1) for x in peers}
    return all(seen.values()), f"set {name} exit 0, listed on {sorted(x for x, v in seen.items() if v)} of {peers}"


down = set()  # machines shut down on purpose

# ------------------------------------------------------------------ main
attempt_log = open(os.path.join(OUT, "attempts.jsonl"), "w")
all_snaps = {}


def attempt(label, m, backup, expect, vol, stopped=False):
    """Run one restore attempt on machine m. backup is 'a' or 'b'. expect: (name, id) of the machine's own cluster."""
    before = snapshot(m, daemon_up=not stopped)
    args = ["init", "--name", f"{P}-attempt", "--advertise", f"{IP[m]}:7400", "--restore", f"/srv/{backup}.db",
            "--restore-authority", f"/srv/{backup}.auth", "--restore-authority-sha256", SHA[backup]]
    uptime_before = uptime()
    t0 = time.time()
    r = nca(m, *args, timeout=120)
    dt = time.time() - t0
    text = redact((r.stdout + r.stderr).strip())
    say(f"[{m}] {label}: exit {r.returncode} in {dt:.1f}s: {text[:260]!r}")
    time.sleep(5)
    after = snapshot(m, upto=before["db"].get("raft", {}).get("upto"), daemon_up=not stopped)
    all_snaps[label] = {"before": before, "after": after}
    name, cid = expect
    own = f'cluster "{name}" (id {cid})'
    record(f"{label}: exits non-zero", r.returncode != 0, f"exit {r.returncode}")
    if not stopped:
        names = own in text
        record(f"{label}: message names the cluster of the machine", names,
               f"expects {own!r}: {names}; text {text[:200]!r}")
    else:
        # The CLI reads the cluster from the machine's local.db: by name and id when the view row caches the name,
        # by id alone when it does not (daemon/src/cli/mod.rs refused_when_stopped, cluster_label).
        cached = cached_name(m)
        want = own if cached is not None else f"cluster {cid}"
        ok = want in text and cached in (None, name)
        record(f"{label}: message names the cluster of the machine", ok,
               f"local.db caches the name {cached!r}; expects {want!r}: {want in text}; text {text[:240]!r}")
        info.append((label, f"stopped daemon: cached name {cached!r}; form seen: "
                            f"{'name and id' if own in text else 'id alone' if f'cluster {cid}' in text else 'no cluster'}"))
    d = compare(before, after, vol, daemon_same=True)
    if stopped:
        info.append((label + ": every file, not excluding the files the running daemon writes", compare(before, after, vol, strict=True, daemon_same=True)))
    record(f"{label}: tls files, files of /var/lib/nca, identity, log prefix, containers, status unchanged",
           not d, f"{len(before['tls'])} tls files, {len(before['hashes'])} files hashed, "
                  f"raft prefix {before['db'].get('raft', {}).get('entries')} entries; differences: {d}")
    if not stopped:
        ok, detail = write_through(m)
        record(f"{label}: a write through {m} commits", ok, detail)
    attempt_log.write(json.dumps({"label": label, "machine": m, "backup": backup, "stopped": stopped, "exit": r.returncode,
                                  "seconds": round(dt, 2), "output": text[:600], "uptime": uptime_before,
                                  "differences": d}) + "\n")
    attempt_log.flush()
    return r.returncode, text


def back_in_cluster(m, label, cid):
    ok = wait_until(150, lambda: (lambda s: s["cluster_id"] == cid and s["initialised"] and s["cluster"]["machine_count"] == 3
                                  and len(s["cluster"]["voter_ids"]) == 3
                                  and all(x[3] == "active" for x in s["machines"]))(status_parts(m)), 3)
    return ok


def main():
    say("binary", sh(["sha256sum", f"{W}/nca"]).stdout.split()[0], sh([f"{W}/nca", "--version"]).stdout.strip())
    say("uptime", uptime())
    say("commit", sh(["git", "-C", REPO, "rev-parse", "HEAD"]).stdout.strip())
    image = f"{S}.29:5000/live/busybox:stable"
    work = tempfile.mkdtemp(dir=W)
    os.chmod(work, 0o700)

    # ---- 1. apps, backups, authorities
    for m, n in (("m1", 3), ("m4", 1)):
        spec = {"resources": [{"kind": "app", "spec": {"id": "edge030-app", "image": image, "port": None, "scale": n,
                                                       "reserved_cpu": 0.1, "reserved_memory": "32Mi", "max_memory": "64Mi",
                                                       "stop_timeout": "1s",
                                                       "command": ["sh", "-ec", "echo edge030-started; exec sleep 3600"]}}]}
        p = os.path.join(work, "app.json")
        json.dump(spec, open(p, "w"))
        sh(["docker", "cp", p, f"{P}-{m}:/srv/app.json"])
        r = nca(m, "deploy", "-f", "/srv/app.json", "--wait", "180s", timeout=240)
        say(f"deploy on {m}: exit {r.returncode}: {redact(r.stdout.strip()[-80:])}")
    global IDS, NAMES, SHA
    IDS, NAMES, SHA = {}, {}, {}
    for c, m in (("A", "m1"), ("B", "m4")):
        cs = nca_json(m, "cluster", "status")
        IDS[c], NAMES[c] = cs["id"], cs["name"]
    say("clusters:", {c: (NAMES[c], IDS[c]) for c in IDS})
    record("A and B have different ids and run their apps", IDS["A"] != IDS["B"] and
           len(nca_json("m1", "app", "pods", "edge030-app")["items"]) == 3 and
           len(nca_json("m4", "app", "pods", "edge030-app")["items"]) == 1, "3 pods on A, 1 pod on B")
    for tag, m in (("a", "m1"), ("b", "m4")):
        r1 = nca(m, "cluster", "backup", "--out", f"/srv/{tag}.db")
        r2 = nca(m, "cluster", "restore-authority", "--out", f"/srv/{tag}.auth")
        printed = re.search(r"SHA-256 ([0-9a-f]{64})", r2.stdout)
        for f in (f"{tag}.db", f"{tag}.auth"):
            sh(["docker", "cp", f"{P}-{m}:/srv/{f}", work])
        SHA[tag] = hashlib.sha256(open(os.path.join(work, f"{tag}.auth"), "rb").read()).hexdigest()
        record(f"backup and authority {tag.upper()} written", r1.returncode == 0 and r2.returncode == 0 and printed and printed.group(1) == SHA[tag],
               f"db {os.path.getsize(os.path.join(work, tag + '.db'))} bytes, authority printed sha256 equals file sha256: {bool(printed) and printed.group(1) == SHA[tag]}")
    for m in ("m1", "m2", "m5"):
        for f in ("a.db", "a.auth", "b.db", "b.auth"):
            sh(["docker", "cp", os.path.join(work, f), f"{P}-{m}:/srv/{f}"])
        mx(m, "chmod", "600", "/srv/a.db", "/srv/a.auth", "/srv/b.db", "/srv/b.auth")
    shutil.rmtree(work, ignore_errors=True)

    # ---- force flags named by the help text
    helps = {}
    for args in (["--help"], ["init", "--help"], ["join", "--help"], ["cluster", "--help"], ["machine", "--help"], ["uninstall", "--help"]):
        helps[" ".join(args)] = mx("m5", "nca", *args).stdout
    words = {k: sorted(set(re.findall(r"--?(?:force|yes|overwrite|replace|wipe|reset)\w*", v))) for k, v in helps.items()}
    docs_hits = []
    for f in ("README.md", "docs/api/v3.md", "docs/api/v2.md", "docs/release-1.2.md", "docs/upgrade-1.2.md"):
        for i, line in enumerate(open(os.path.join(REPO, f), errors="replace"), 1):
            if re.search(r"force|overwrite", line, re.I) and re.search(r"init|restore|join", line, re.I):
                docs_hits.append(f"{f}:{i}")
    info.append(("force flags in help text", words))
    info.append(("lines in README and API documents that name force or overwrite together with init, restore or join", docs_hits))
    say("force-like flags in help text:", words, "; document lines:", docs_hits)

    # ---- 2. idle pair: what the daemon writes by itself
    time.sleep(10)
    s0 = snapshot_all(["m1", "m2", "m3", "m4"])
    say(f"idle: waiting {IDLE_SECONDS} s with no attempt; uptime", uptime())
    time.sleep(IDLE_SECONDS)
    s1 = snapshot_all(["m1", "m2", "m3", "m4"])
    vol = {m: volatile_of(s0[m], s1[m]) for m in s0}
    for m in vol:
        say(f"volatile on {m}: files {vol[m]['files']}; identity keys {vol[m]['identity']}")
        fixed = [k for k in vol[m]["identity"] if re.search(r"cluster|machine_id|key|ca|cert|install|block", k) and k != "worker_authorization_lease"]
        record(f"{m}: no cluster id, machine id, key, certificate or block drifts at rest", not fixed, f"drifting identity keys: {vol[m]['identity']}")
    json.dump({"idle_first": s0, "idle_second": s1, "volatile": vol}, open(os.path.join(OUT, "snapshot-idle.json"), "w"), indent=1, sort_keys=True)
    expect = {m: (NAMES["A"], IDS["A"]) for m in ("m1", "m2", "m3")}
    for m in ("m1", "m2", "m3"):
        st = s1[m]["status"]
        record(f"{m}: in cluster A before the attempts", st["cluster_id"] == IDS["A"] and st["cluster"]["machine_count"] == 3 and
               len(st["cluster"]["voter_ids"]) == 3, f"cluster {st['cluster_id']}, machine {st['machine']}, {st['cluster']['machine_count']} machines, voters {len(st['cluster']['voter_ids'])}")
    pods = {m: sum(1 for v in s1[m]["containers"].values() if "edge030-app" in v[0]) for m in ALL[:4]}
    record("one app pod running on each of m1, m2 and m3, one on m4", pods == {"m1": 1, "m2": 1, "m3": 1, "m4": 1}, str(pods))
    base_final = s1

    # ---- 3. attempts with the daemon running
    for m in ("m1", "m2"):
        for backup in ("a", "b"):
            attempt(f"running {m} restore {backup.upper()}", m, backup, expect[m], vol[m])

    # ---- 4. attempts with the daemon stopped
    for m in ("m1", "m2"):
        before = snapshot(m)
        r = nca(m, "stop", timeout=150)
        stopped = wait_until(60, lambda: mx(m, "systemctl", "is-active", "nca").stdout.strip() != "active", 2)
        record(f"stopped {m}: `nca stop` stops the daemon", r.returncode == 0 and stopped,
               f"exit {r.returncode}, unit {mx(m, 'systemctl', 'is-active', 'nca').stdout.strip()}")
        for backup in ("a", "b"):
            attempt(f"stopped {m} restore {backup.upper()}", m, backup, expect[m], vol[m], stopped=True)
        r = nca(m, "start", timeout=150)
        ok = back_in_cluster(m, "", IDS["A"])
        after = snapshot(m, upto=before["db"].get("raft", {}).get("upto"))
        d = compare_restart(before, after)
        dc = [x for x in d if x[0] == "containers"]
        dn = [x for x in d if x[0] != "containers"]
        record(f"stopped {m}: after `nca start` the machine is back in cluster A with the same tls files, identity rows (not last_leader, worker_authorization_lease), log prefix, files outside the four databases and status", r.returncode == 0 and ok and not dn,
               f"start exit {r.returncode}; status back: {ok}; differences to before the stop: {dn}")
        record(f"stopped {m}: after `nca start` every container has the same id and start time", not dc, f"{len(before['containers'])} containers; differences: {dc}")
        ok, detail = write_through(m)
        record(f"stopped {m}: a write through {m} commits after the restart", ok, detail)
        all_snaps[f"stop-cycle {m}"] = {"before": before, "after": after}

    # ---- 5. B shut down, restore on m5, attempts on the restored machine
    ok = sh(["docker", "stop", "-t", "60", f"{P}-m4"], timeout=120).returncode == 0
    down.add("m4")
    record("cluster B shut down", ok and sh(["docker", "inspect", "-f", "{{.State.Running}}", f"{P}-m4"]).stdout.strip() == "false", "machine m4 stopped")
    t0 = time.time()
    r = nca("m5", "--json", "init", "--name", f"{P}-restored", "--advertise", f"{IP['m5']}:7400", "--restore", "/srv/b.db",
            "--restore-authority", "/srv/b.auth", "--restore-authority-sha256", SHA["b"], timeout=180)
    try:
        cid = json.loads(r.stdout).get("cluster_id")
    except Exception:
        cid = None
    say(f"restore of B on m5: exit {r.returncode} in {time.time() - t0:.1f}s; cluster id {cid}")
    record("restore of B's backup on the fresh m5 succeeds with B's cluster id", r.returncode == 0 and cid == IDS["B"],
           f"exit {r.returncode}, cluster id {cid}, B's {IDS['B']}")
    # The cluster's name may not be in m5's local.db yet (the view row is written once a voter has produced a view).
    # Stop the daemon at once and look; whether the name is cached or not, one attempt is made and judged by what
    # local.db holds (attempt() reads it). Nothing is edited by hand.
    r = nca("m5", "stop", timeout=150)
    stopped = wait_until(60, lambda: mx("m5", "systemctl", "is-active", "nca").stdout.strip() != "active", 2)
    record("stopped m5 right after its restore: `nca stop` stops the daemon", r.returncode == 0 and stopped, f"exit {r.returncode}")
    cn = cached_name("m5")
    info.append(("m5 stopped right after the restore: name cached in local.db", cn))
    say(f"m5 stopped right after the restore: name cached in local.db: {cn!r}")
    attempt("stopped m5 (just restored) restore A", "m5", "a", (NAMES["B"], IDS["B"]), {"files": [], "identity": []}, stopped=True)
    r = nca("m5", "start", timeout=150)
    ok = wait_until(150, lambda: status_parts("m5")["cluster"]["id"] == IDS["B"], 3)
    record("m5 is back in B's cluster after `nca start`", r.returncode == 0 and ok, f"start exit {r.returncode}; status back: {ok}")
    ok = wait_until(180, lambda: status_parts("m5")["cluster"]["id"] == IDS["B"] and
                    any(v[0].startswith("/nca-edge030-app") and v[1] == "true" for v in snapshot_pods("m5")), 3)
    info.append(("m5 serves the restored app pod", ok))
    try:
        NAMES["R"] = nca_json("m5", "cluster", "status")["name"]
    except Exception:
        NAMES["R"] = NAMES["B"]
    expect["m5"] = (NAMES["R"], IDS["B"])
    time.sleep(10)
    t0s = snapshot("m5")
    time.sleep(IDLE_SECONDS)
    t1s = snapshot("m5")
    vol["m5"] = volatile_of(t0s, t1s)
    say(f"volatile on m5: files {vol['m5']['files']}; identity keys {vol['m5']['identity']}")
    json.dump({"idle_first": t0s, "idle_second": t1s, "volatile": vol["m5"]}, open(os.path.join(OUT, "snapshot-idle-m5.json"), "w"), indent=1, sort_keys=True)
    for backup in ("b", "a"):
        attempt(f"running m5 (restored) restore {backup.upper()}", "m5", backup, expect["m5"], vol["m5"])

    spans = {l: compare_restart(v["before"], v["after"]) for l, v in all_snaps.items() if l.startswith("running ")}
    info.append(("compare_restart applied to each running attempt: differences", spans))
    say("compare_restart on the running attempts:", {l: [x[0] for x in dd] for l, dd in spans.items()})

    # ---- final state of every running machine
    final = snapshot_all(["m1", "m2", "m3", "m5"])
    for m in ("m1", "m2", "m3"):
        st = final[m]["status"]
        if "cluster_id" not in st:  # the machine is not readable as a member of any cluster
            record(f"{m}: still in cluster A at the end", False, f"status unreadable: {st}")
        else:
            record(f"{m}: still in cluster A at the end", st["cluster_id"] == IDS["A"] and st["cluster"]["machine_count"] == 3 and
                   len(st["cluster"]["voter_ids"]) == 3 and all(x[3] == "active" for x in st["machines"]),
                   f"cluster {st['cluster_id']}, machine {st['machine']} (was {base_final[m]['status']['machine']}), {st['cluster']['machine_count']} machines")
        d = [x for x in compare_restart(base_final[m], final[m]) if x[0] in ("tls", "identity", "containers")]
        record(f"{m}: tls files, identity rows (not last_leader, worker_authorization_lease) and containers at the end equal those before the first attempt",
               not d, f"differences: {d}")
    try:
        pods_a = nca_json("m1", "app", "pods", "edge030-app")["items"]
    except Exception as e:
        pods_a = []
        say("pods of A unreadable:", type(e).__name__)
    record("A's app still has 3 ready pods at the end", len(pods_a) == 3 and all(p["ready"] for p in pods_a), f"{sum(1 for p in pods_a if p['ready'])} of {len(pods_a)} ready")
    ok, detail = write_through("m3")
    record("a write through m3 commits at the end", ok, detail)
    json.dump(all_snaps, open(os.path.join(OUT, "snapshots.json"), "w"), sort_keys=True)
    json.dump([{"name": n, "ok": ok, "detail": d} for n, ok, d in results], open(os.path.join(OUT, "results.json"), "w"), indent=1)
    json.dump(info, open(os.path.join(OUT, "info.json"), "w"), indent=1, default=str)
    leaked = [f for f in os.listdir(OUT) if SECRET_RE.search(open(os.path.join(OUT, f), errors="replace").read())]
    record("no key or token in the output files", not leaked, f"files holding one: {leaked}")
    bad = [n for n, ok, _ in results if not ok]
    say(f"{len(results) - len(bad)} of {len(results)} assertions hold; failing: {bad}")
    say("uptime", uptime())
    return 1 if bad else 0


def snapshot_pods(m):
    ids = mx(m, "docker", "ps", "-q", "--no-trunc").stdout.split()
    if not ids:
        return []
    out = mx(m, "docker", "inspect", "-f", "{{.Name}} {{.State.Running}}", *ids).stdout.splitlines()
    return [l.split() for l in out]


if __name__ == "__main__":
    sys.exit(main())
