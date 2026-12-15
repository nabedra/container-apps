#!/usr/bin/env python3
"""EDGE-003: init or join on an enrolled machine is refused and nothing changes.

Run on the WSL host with the live cluster up (`live prepare && live enroll`) and the app of
deploy_app.py running. Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE.
Usage: check.py OUTDIR

It adds a second one-machine cluster (container x1) and a restored one-machine cluster (x2)
beside the live machines, takes a snapshot of every machine, runs the refused commands, takes a
second snapshot and compares. Exit status 0 only when every assertion holds.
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

P = os.environ["LIVE_PREFIX"]
S = os.environ["LIVE_SUBNET_PREFIX"]
HOME = os.path.expanduser("~")
W = os.environ.get("LIVE_WORK", f"{HOME}/nca123/live-{P}")
OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "run.log"), "w")
MACHINES = ["m1", "m2", "m3", "m4", "x1", "x2"]
IP = {"m1": f"{S}.11", "m2": f"{S}.12", "m3": f"{S}.13", "m4": f"{S}.14", "x1": f"{S}.21", "x2": f"{S}.22"}
SECRETS = []  # token values, redacted from every log line
results = []  # (name, ok, detail)


# What a key or token looks like (the patterns of keyscan.sh). Nothing that matches is written.
SECRET_RE = re.compile(r"nca_v1\.[A-Za-z0-9_-]{16}[A-Za-z0-9_.-]*|nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9_-]*"
                       r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[\\n]*[A-Za-z0-9+/]{20}")


def redact(text):
    for s in SECRETS:
        text = text.replace(s, "<token>")
    return SECRET_RE.sub("<secret>", text)


def say(*a):
    line = redact(" ".join(str(x) for x in a))
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def sh(args, inp=None, timeout=180, check=False):
    r = subprocess.run(args, input=inp, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{args}: {r.returncode} {r.stderr[-500:]}")
    return r


def mx(m, *cmd, inp=None, timeout=120, check=False):
    return sh(["docker", "exec", "-i", f"{P}-{m}", *cmd], inp=inp, timeout=timeout, check=check)


def nca(m, *args, inp=None):
    return mx(m, "nca", *args, inp=inp)


def nca_json(m, *args):
    r = mx(m, "nca", "--json", *args, check=True)
    return json.loads(r.stdout)


def record(name, ok, detail):
    results.append((name, bool(ok), detail))
    say(("PASS " if ok else "FAIL ") + name + ": " + detail)


def wait_until(secs, fn, what):
    end = time.time() + secs
    while time.time() < end:
        try:
            if fn():
                return
        except Exception:
            pass
        time.sleep(2)
    raise RuntimeError("timeout waiting for " + what)


# ------------------------------------------------------------------ extra machines
def start_extra(m):
    image = sh(["docker", "inspect", "-f", "{{.Config.Image}}", f"{P}-m1"], check=True).stdout.strip()
    args = ["docker", "run", "-d", "--name", f"{P}-{m}", "--hostname", m, "--privileged", "--cgroupns=private",
            "--cpus", "2", "--memory", "3g", "--network", f"{P}-net", "--ip", IP[m],
            "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp",
            "-v", f"{P}-{m}-docker:/var/lib/docker"]
    if os.path.isdir("/lib/modules"):
        args += ["-v", "/lib/modules:/lib/modules:ro"]
    sh(args + [image], check=True)
    wait_until(60, lambda: mx(m, "systemctl", "is-active", "--quiet", "multi-user.target").returncode == 0, "boot " + m)
    wait_until(180, lambda: mx(m, "docker", "version", "--format", "{{.Server.Version}}").returncode == 0, "docker " + m)
    sh(["docker", "cp", f"{W}/nca", f"{P}-{m}:/usr/local/bin/nca"], check=True)
    mx(m, "nca", "install", check=True)
    wait_until(60, lambda: mx(m, "test", "-S", "/run/nca/nca.sock").returncode == 0, "socket " + m)


def remove_extra():
    for m in ("x1", "x2"):
        sh(["docker", "rm", "-f", f"{P}-{m}"])
        sh(["docker", "volume", "rm", f"{P}-{m}-docker"])


# ------------------------------------------------------------------ snapshots
def listeners(m):
    ports = set()
    for f, st in (("tcp", "0A"), ("tcp6", "0A"), ("udp", "07"), ("udp6", "07")):
        r = mx(m, "cat", f"/proc/net/{f}")
        for line in r.stdout.splitlines()[1:]:
            c = line.split()
            if len(c) > 3 and c[3] == st:
                ports.add(f"{f}:{int(c[1].rsplit(':', 1)[1], 16)}")
    return sorted(ports)


def snapshot(m, upto=None):
    s = {}
    r = mx(m, "sh", "-c", "cd /; sha256sum $(find /var/lib/nca/tls -type f | sort) /etc/nca/config.json /var/lib/nca/overlay.key")
    s["files"] = {l.split()[1]: l.split()[0] for l in r.stdout.splitlines() if l.strip()}
    s["tree"] = sorted(mx(m, "sh", "-c", "ls -A /var/lib/nca; echo ---; ls -A /var/lib/nca/tls").stdout.split())
    d = tempfile.mkdtemp()
    try:
        for f in ("local.db", "local.db-wal", "local.db-shm", "raft.db", "raft.db-wal", "raft.db-shm"):
            sh(["docker", "cp", f"{P}-{m}:/var/lib/nca/{f}", d])
        c = sqlite3.connect(os.path.join(d, "local.db"))
        s["identity"] = {k: hashlib.sha256(v if isinstance(v, bytes) else str(v).encode()).hexdigest()
                         for k, v in c.execute("select key, value from identity order by key")}
        c.close()
        c = sqlite3.connect(os.path.join(d, "raft.db"))
        mx_idx = c.execute("select max(idx) from log").fetchone()[0]
        n = mx_idx if upto is None else upto
        h = hashlib.sha256()
        count = 0
        first = None
        for idx, term, entry in c.execute("select idx, term, entry from log where idx <= ? order by idx", (n,)):
            h.update(f"{idx}:{term}:".encode() + bytes(entry))
            count += 1
            first = idx if first is None else first
        s["raft"] = {"first": first, "upto": n, "entries": count, "max_idx_now": mx_idx, "sha256": h.hexdigest()}
        c.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    st = nca_json(m, "status")
    s["status"] = {"cluster_id": st["local"]["cluster_id"], "cluster_name": (st.get("cluster") or {}).get("name"),
                   "machine": st["local"]["machine"], "role": st["local"]["role"],
                   "initialised": st["local"]["initialised"],
                   "voter_ids": (st.get("cluster") or {}).get("voter_ids"),
                   "machine_count": (st.get("cluster") or {}).get("machine_count"),
                   "pod_count": (st.get("cluster") or {}).get("pod_count")}
    try:
        ms = nca_json(m, "machines")["items"]
        s["machines"] = sorted((x["id"], x["address"], x["role"], x["state"]) for x in ms)
    except Exception as e:  # a worker has no admin API
        s["machines"] = f"unavailable: {type(e).__name__}"
    try:
        s["tokens"] = sorted((t["id"], t["scope"], t["uses_left"], t["expires_at"]) for t in nca_json(m, "token", "list")["items"])
    except Exception as e:
        s["tokens"] = f"unavailable: {type(e).__name__}"
    ids = mx(m, "docker", "ps", "-q", "--no-trunc").stdout.split()
    started = {}
    if ids:
        for l in mx(m, "docker", "inspect", "-f", "{{.Id}} {{.Name}} {{.State.Running}} {{.State.StartedAt}}", *ids).stdout.splitlines():
            i, name, running, at = l.split()
            started[i] = [name, running, at]
    s["containers"] = started
    r = mx(m, "systemctl", "show", "nca", "-p", "MainPID", "-p", "NRestarts", "-p", "ActiveEnterTimestampMonotonic")
    s["daemon"] = dict(l.split("=", 1) for l in r.stdout.split())
    s["listeners"] = listeners(m)
    s["nca_processes"] = sorted(mx(m, "sh", "-c", "ps -eo pid,comm | awk '$2 ~ /^nca/'").stdout.split("\n"))
    return s


def snap_one(m, upto):
    for attempt in range(3):
        try:
            return snapshot(m, (upto or {}).get(m, {}).get("raft", {}).get("upto") if upto else None)
        except Exception as e:  # a machine whose daemon is restarting after a refused-check failure
            err = f"{type(e).__name__}: {str(e)[:200]}"
            time.sleep(15)
    return {"error": err}


def snap_all(upto=None):
    return {m: snap_one(m, upto) for m in MACHINES}


def diff(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out += diff(a.get(k), b.get(k), f"{path}/{k}")
        return out
    return [] if a == b else [(path, a, b)]


# ------------------------------------------------------------------ main
def main():
    say("binary", sh(["sha256sum", f"{W}/nca"]).stdout.split()[0], sh([f"{W}/nca", "--version"]).stdout.strip())
    say("uptime", sh(["uptime"]).stdout.strip())
    remove_extra()
    start_extra("x1")
    start_extra("x2")
    other = f"{P}-other"
    nca_json("x1", "init", "--name", other, "--advertise", f"{IP['x1']}:7400")
    say("second cluster up on x1:", nca_json("x1", "status")["local"]["cluster_id"])
    # restored machine: a backup and the restore authority of cluster B, restored onto x2
    mx("x1", "nca", "cluster", "backup", "--out", "/srv/b.db", check=True)
    mx("x1", "nca", "cluster", "restore-authority", "--out", "/srv/auth", check=True)
    files = tempfile.mkdtemp()
    for f in ("b.db", "auth"):
        sh(["docker", "cp", f"{P}-x1:/srv/{f}", files], check=True)
    auth_sha = hashlib.sha256(open(os.path.join(files, "auth"), "rb").read()).hexdigest()
    for m in ("x2", "m1"):
        for f in ("b.db", "auth"):
            sh(["docker", "cp", os.path.join(files, f), f"{P}-{m}:/srv/{f}"], check=True)
    shutil.rmtree(files, ignore_errors=True)
    rest = ["--restore", "/srv/b.db", "--restore-authority", "/srv/auth", "--restore-authority-sha256", auth_sha]
    nca_json("x2", "init", "--name", f"{P}-restored", "--advertise", f"{IP['x2']}:7400", *rest)
    say("restored machine up on x2:", nca_json("x2", "status")["local"]["cluster_id"])

    def invite(m, role):
        t = nca_json(m, "machine", "invite", "--role", role, "--max-uses", "1")
        SECRETS.append(t["value"])
        return t["value"], t["id"]

    tok = {}
    tok["A_ctrl"], ida = invite("m1", "controller")
    tok["A_worker"], idb = invite("m1", "worker")
    tok["B_ctrl"], idc = invite("x1", "controller")
    tok["B_worker"], idd = invite("x1", "worker")
    say("fresh tokens (ids only):", {"A_ctrl": ida, "A_worker": idb, "B_ctrl": idc, "B_worker": idd})

    time.sleep(3)
    before0 = snap_all()
    time.sleep(10)
    before = snap_all()  # what drifts at rest shows in the difference to before0
    json.dump(before, open(os.path.join(OUT, "snapshot-before.json"), "w"), indent=1, sort_keys=True)
    volatile = {m: [p for p, _, _ in diff(before0[m]["identity"], before[m]["identity"])] for m in MACHINES}
    say("identity keys that drift at rest (excluded from comparison):", {m: v for m, v in volatile.items() if v})
    for m in MACHINES:
        for k in ("cluster_id", "machine_id", "block", "data_key", "ca.pem", "ca.key", "view_pod_cidr", "install_id"):
            assert "/" + k not in volatile[m], (m, k)
    apps_before = {m: [n for n in (v[0] for v in before[m]["containers"].values()) if "edge003-app" in n] for m in MACHINES}
    say("app containers before:", apps_before)
    n_app = sum(len(v) for v in apps_before.values())
    record("pods running before", n_app == 3, f"{n_app} app containers on {[m for m in MACHINES if apps_before[m]]}")
    record("worker m3 runs a pod before the commands", len(apps_before["m3"]) == 1, f"{apps_before['m3']}")
    # the cluster each machine belongs to: its name and id, as a controller of that cluster reports them
    owner = {"m1": "m1", "m2": "m1", "m3": "m1", "m4": "m1", "x1": "x1", "x2": "x2"}

    A = f"{IP['m1']}:7400"
    B = f"{IP['x1']}:7400"
    cmds = [
        # (label, machine, args, token)
        ("init (record command)", "m1", ["init", "--name", "other", "--advertise", f"{IP['m1']}:7400"], None),
        ("join, fresh token of own cluster", "m2", ["join", "--peer", A, "--token-stdin", "--advertise", f"{IP['m2']}:7400"], "A_ctrl"),
        ("join, token of the second cluster", "m2", ["join", "--peer", B, "--token-stdin", "--advertise", f"{IP['m2']}:7400"], "B_ctrl"),
        ("init, every flag", "m1", ["init", "--name", P, "--advertise", f"{IP['m1']}:7400", "--admin-san", "edge003.example",
                                   "--pod-cidr", "10.96.0.0/16", "--machine-prefix", "26", "--reserve-cpu", "0.5",
                                   "--reserve-memory", "256Mi", "--reserve-disk", "1Gi", "--save-context", "edge003-ctx"], None),
        ("init --restore with real backup and authority", "m1", ["init", "--name", "other", "--advertise", f"{IP['m1']}:7400"] + rest, None),
        ("init on machine enrolled by join (controller)", "m2", ["init", "--name", "other", "--advertise", f"{IP['m2']}:7400"], None),
        ("init on machine enrolled by join (worker)", "m3", ["init", "--name", "other", "--advertise", f"{IP['m3']}:7400"], None),
        ("join worker, own worker token, ingress and flags", "m3", ["join", "--peer", f"{IP['m2']}:7400", "--token-stdin", "--ingress",
                                                                  "--advertise", f"{IP['m3']}:7400", "--admin-san", "x.example",
                                                                  "--reserve-cpu", "0.5"], "A_worker"),
        ("join, other cluster worker token, reserve flag", "m4", ["join", "--peer", B, "--token-stdin", "--reserve-memory", "256Mi"], "B_worker"),
        ("join on the init machine, other cluster token", "m1", ["join", "--peer", B, "--token-stdin"], "B_ctrl"),
        ("init on second cluster's machine", "x1", ["init", "--name", other + "2", "--advertise", B], None),
        ("join on second cluster's machine, token of first", "x1", ["join", "--peer", A, "--token-stdin"], "A_ctrl"),
        ("init on restored machine", "x2", ["init", "--name", "again", "--advertise", f"{IP['x2']}:7400"], None),
        ("join on restored machine, token of first", "x2", ["join", "--peer", A, "--token-stdin"], "A_worker"),
    ]
    log = open(os.path.join(OUT, "commands.jsonl"), "w")
    cmd_out = []
    for label, m, args, t in cmds:
        t0 = time.time()
        try:
            r = nca(m, *args, inp=(tok[t] + "\n") if t else None)
            rc, out, err = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            rc, out, err = 124, "", "timeout"
        dt = time.time() - t0
        shown = "nca " + " ".join(args) + (" < token " + t if t else "")
        entry = {"label": label, "machine": m, "command": shown, "exit": rc, "seconds": round(dt, 2), "stdout": out.strip(), "stderr": err.strip()}
        cmd_out.append((label, m, rc, out + err))
        for k in ("stdout", "stderr"):
            entry[k] = redact(entry[k])
        log.write(json.dumps(entry) + "\n")
        say(f"[{m}] {shown} -> exit {rc} in {dt:.1f}s: {(entry['stderr'] or entry['stdout'])[:230]}")
    log.close()
    time.sleep(15)
    after = snap_all(upto=before)
    json.dump(after, open(os.path.join(OUT, "snapshot-after.json"), "w"), indent=1, sort_keys=True)

    # ---- assertions
    for label, m, rc, text in cmd_out:
        cid = before[owner[m]]["status"]["cluster_id"]
        name = before[owner[m]]["status"]["cluster_name"]
        assert before[m]["status"]["cluster_id"] == cid and name
        record(f"refused: {label}", rc != 0, f"exit {rc}")
        record(f"names the cluster by name and id: {label}", f'cluster "{name}" (id {cid})' in text,
               f"name {name!r} in message: {name in text}; id {cid} in message: {cid in text}; "
               f"as 'cluster \"NAME\" (id ID)': {f'cluster \"{name}\" (id {cid})' in text}")
    for m in MACHINES:
        b, a = before[m], after[m]
        if "error" in a:
            record(f"{m} readable after the commands", False, a["error"])
            continue
        ident = {k: v for k, v in b["identity"].items() if "/" + k not in volatile[m]}
        ident_after = {k: a["identity"].get(k) for k in ident}
        d = diff(ident, ident_after) + diff(set(b["identity"]), set(a["identity"]))
        record(f"{m} identity rows unchanged ({len(ident)} stable keys incl. cluster_id, machine_id, block, data_key, CA keys)",
               not d and a["status"]["cluster_id"] == b["status"]["cluster_id"], f"{d[:3]}")
        record(f"{m} tls files and config.json and overlay.key unchanged", b["files"] == a["files"],
               f"{len(b['files'])} files; changed: {diff(b['files'], a['files'])}")
        record(f"{m} data directory layout unchanged", b["tree"] == a["tree"], f"{diff(b['tree'], a['tree'])[:3]}")
        record(f"{m} cluster id, machine id, role, voters, machines unchanged",
               b["status"] == a["status"] and b["machines"] == a["machines"] if m not in () else True,
               f"{b['status']['cluster_id']} machine {b['status']['machine']}; diff {diff(b['status'], a['status'])}")
        record(f"{m} replicated log prefix unchanged", b["raft"]["sha256"] == a["raft"]["sha256"] and b["raft"]["entries"] == a["raft"]["entries"],
               f"entries {b['raft']['first']}..{b['raft']['upto']} ({b['raft']['entries']}), now up to {a['raft']['max_idx_now']}; sha256 {b['raft']['sha256'][:12]}")
        record(f"{m} daemon not restarted, no new process, no new listener",
               b["daemon"] == a["daemon"] and [x.split()[-1] for x in b["nca_processes"] if x.strip()] == [x.split()[-1] for x in a["nca_processes"] if x.strip()]
               and b["listeners"] == a["listeners"], f"MainPID {b['daemon']['MainPID']}->{a['daemon']['MainPID']}, listeners {len(b['listeners'])}->{len(a['listeners'])}")
        record(f"{m} running containers keep running", b["containers"] == a["containers"],
               f"{len(b['containers'])} containers, same ids and StartedAt: {b['containers'] == a['containers']}")
    for m in ("m1", "x1"):
        record(f"token list of the cluster of {m} unchanged (ids, scope, uses_left, expiry)", before[m]["tokens"] == after[m].get("tokens"),
               f"{len(before[m]['tokens'])} tokens; uses_left before {[t[2] for t in before[m]['tokens']]} after {[t[2] for t in (after[m].get('tokens') or [])]}")
    app_after = sum(1 for m in MACHINES for v in after[m].get("containers", {}).values() if "edge003-app" in v[0] and v[1] == "true")
    record("pods running after", app_after == 3, f"{app_after} app containers running")
    json.dump([{"name": n, "ok": ok, "detail": d} for n, ok, d in results], open(os.path.join(OUT, "results.json"), "w"), indent=1)
    leaked = [f for f in os.listdir(OUT) if SECRET_RE.search(open(os.path.join(OUT, f), errors="replace").read())]
    record("no key or token in the output files", not leaked, f"files holding one: {leaked}")
    bad = [n for n, ok, _ in results if not ok]
    say(f"{len(results) - len(bad)} of {len(results)} assertions hold; failing: {bad}")
    say("uptime", sh(["uptime"]).stdout.strip())
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        pass
    sys.exit(rc)
