#!/usr/bin/env python3
"""EDGE-003 on 1.2.5: `nca setup` with options and `nca join` on a machine that holds cluster state.

Run by run.sh on the WSL host once the six machines and the apps are there. EXPECTED.md says what is
asserted. Usage: check.py OUTDIR. Exit status 0 only when every counted assertion holds.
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

P = os.environ["FIX_PREFIX"]
S = os.environ["FIX_SUBNET"]
W = os.environ["FIX_WORK"]
sys.path.insert(0, os.environ["FIX_HELPERS"])
OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "run.log"), "w")
CMDLOG = open(os.path.join(OUT, "commands.jsonl"), "w")
MACHINES = ["m1", "m2", "m3", "m4", "m5", "m6"]
IP = {m: f"{S}.{10 + int(m[1:])}" for m in MACHINES}
NAMES = {"m1": "edge003-a", "m2": "edge003-a", "m3": "edge003-a", "m4": "edge003-a",
         "m5": "edge003-b", "m6": "edge003-b"}
OWNER = {"m1": "m1", "m2": "m1", "m3": "m1", "m4": "m1", "m5": "m5", "m6": "m5"}
MUST_STABLE = ("cluster_id", "machine_id", "block", "data_key", "ca.pem", "ca.key")
SECRETS = []
results = []

SECRET_RE = re.compile(r"nca_v1\.[A-Za-z0-9_-]{16}[A-Za-z0-9_.=-]*|nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9_-]*"
                       r"|ncal_[A-Za-z0-9_-]{16,}|ncaj_[A-Za-z0-9_=.-]{16,}"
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


def record(name, ok, detail="", counted=True):
    results.append({"name": name, "ok": bool(ok), "counted": counted, "detail": redact(str(detail))})
    tag = ("PASS " if ok else "FAIL ") if counted else ("NOTE-yes " if ok else "NOTE-no ")
    say(tag + name + (": " + str(detail) if detail != "" else ""))


def sh(args, inp=None, timeout=180, check=False):
    r = subprocess.run(args, input=inp, capture_output=True, text=True, timeout=timeout, errors="replace")
    if check and r.returncode:
        raise RuntimeError(redact(f"{args}: {r.returncode} {r.stderr[-500:]}"))
    return r


def mx(m, *cmd, inp=None, timeout=120, check=False):
    return sh(["docker", "exec", "-i", f"{P}-{m}", *cmd], inp=inp if inp is not None else "",
              timeout=timeout, check=check)


def nca_json(m, *args):
    r = mx(m, "nca", "--json", *args, check=True, timeout=60)
    return json.loads(r.stdout)


def uptime():
    return sh(["uptime"]).stdout.strip()


# ------------------------------------------------------------------ snapshots
def tree_hashes(m, *roots):
    r = mx(m, "sh", "-c", "for d in " + " ".join(roots) + "; do [ -e $d ] && find $d -type f -o -type s; done | sort | "
           "while read -r f; do if [ -S \"$f\" ]; then echo \"socket $f\"; else sha256sum \"$f\"; fi; done")
    out = {}
    for line in r.stdout.splitlines():
        h, f = line.split(None, 1)
        out[f] = h
    return out


def units(m):
    r = mx(m, "sh", "-c", "for f in /etc/systemd/system/nca* /usr/lib/systemd/system/nca* /lib/systemd/system/nca*; do "
           "[ -e \"$f\" ] && echo \"$f $(stat -c %Y \"$f\") $(sha256sum \"$f\" | cut -d' ' -f1)\"; done; true")
    return sorted(set(r.stdout.split("\n")) - {""})


def containers(m):
    ids = mx(m, "docker", "ps", "-q", "--no-trunc").stdout.split()
    out = {}
    if ids:
        for line in mx(m, "docker", "inspect", "-f", "{{.Id}} {{.Name}} {{.State.Running}} {{.State.StartedAt}}",
                       *ids).stdout.splitlines():
            i, name, running, at = line.split()
            out[i] = [name, running, at]
    return out


def common(m):
    s = {}
    s["units"] = units(m)
    s["containers"] = containers(m)
    s["docker_networks"] = sorted(mx(m, "docker", "network", "ls", "--format", "{{.Name}}").stdout.split())
    r = mx(m, "systemctl", "show", "nca", "-p", "MainPID", "-p", "NRestarts", "-p", "ActiveState", "-p", "LoadState")
    s["daemon"] = dict(line.split("=", 1) for line in r.stdout.split())
    s["nca_processes"] = sorted(line.strip() for line in mx(
        m, "sh", "-c", "ps -eo pid,comm,args | awk '$2 == \"nca\"'").stdout.splitlines() if line.strip())
    listeners = []
    for line in mx(m, "ss", "-lntup").stdout.splitlines()[1:]:
        c = line.split()
        if '"nca"' in line:
            listeners.append(f"{c[0]} {c[4]}")
    s["listeners"] = sorted(listeners)
    return s


def copy_dbs(m, names):
    d = tempfile.mkdtemp()
    for f in names:
        sh(["docker", "cp", f"{P}-{m}:/var/lib/nca/{f}", d])
    return d


def snapshot(m, upto=None):
    s = common(m)
    s["files"] = tree_hashes(m, "/var/lib/nca/tls", "/etc/nca/config.json", "/var/lib/nca/overlay.key")
    s["root_files"] = tree_hashes(m, "/root")
    s["tree"] = sorted(mx(m, "sh", "-c", "ls -A /var/lib/nca; echo ---; ls -A /var/lib/nca/tls").stdout.split())
    d = copy_dbs(m, ["local.db", "local.db-wal", "local.db-shm", "raft.db", "raft.db-wal", "raft.db-shm"])
    try:
        c = sqlite3.connect(os.path.join(d, "local.db"))
        s["identity"] = {k: hashlib.sha256(v if isinstance(v, bytes) else str(v).encode()).hexdigest()
                         for k, v in c.execute("select key, value from identity order by key")}
        c.close()
        c = sqlite3.connect(os.path.join(d, "raft.db"))
        last = c.execute("select max(idx) from log").fetchone()[0]
        n = last if upto is None else upto
        h = hashlib.sha256()
        count, first = 0, None
        for idx, term, entry in c.execute("select idx, term, entry from log where idx <= ? order by idx", (n,)):
            h.update(f"{idx}:{term}:".encode() + bytes(entry))
            count += 1
            first = idx if first is None else first
        s["raft"] = {"first": first, "upto": n, "entries": count, "last_now": last, "sha256": h.hexdigest()}
        c.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    st = nca_json(m, "status")
    cluster = st.get("cluster") or {}
    s["status"] = {"cluster_id": st["local"].get("cluster_id"), "cluster_name": cluster.get("name"),
                   "machine": st["local"].get("machine"), "role": st["local"].get("role"),
                   "initialised": st["local"].get("initialised"), "voter_ids": cluster.get("voter_ids"),
                   "machine_count": cluster.get("machine_count")}
    try:
        s["machines"] = sorted([x["id"], x["address"], x["role"], x["state"]] for x in nca_json(m, "machines")["items"])
    except Exception:
        s["machines"] = "unavailable on this machine"
    try:
        s["tokens"] = sorted([t["id"], t.get("scope"), t.get("uses_left"), t.get("expires_at")]
                             for t in nca_json(m, "token", "list")["items"])
    except Exception:
        s["tokens"] = "unavailable on this machine"
    return s


def off_snapshot(m):
    s = common(m)
    s["all_files"] = tree_hashes(m, "/var/lib/nca", "/etc/nca", "/root", "/run/nca")
    d = copy_dbs(m, ["local.db", "local.db-wal", "local.db-shm"])
    try:
        c = sqlite3.connect(os.path.join(d, "local.db"))
        s["cluster_id"] = c.execute("select cast(value as text) from identity where key = 'cluster_id'").fetchone()[0]
        s["machine_id"] = c.execute("select cast(value as text) from identity where key = 'machine_id'").fetchone()[0]
        c.close()
    finally:
        shutil.rmtree(d, ignore_errors=True)
    return s


def safe(fn, m, *a):
    err = ""
    for _ in range(3):
        try:
            return fn(m, *a)
        except Exception as e:
            err = redact(f"{type(e).__name__}: {str(e)[:300]}")
            time.sleep(10)
    return {"error": err}


def diff(a, b, path=""):
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out += diff(a.get(k), b.get(k), f"{path}/{k}")
        return out
    return [] if a == b else [(path, a, b)]


def brief(d):
    return "equal" if not d else f"differs: {d[:3]}"


def dump(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        f.write(redact(json.dumps(obj, indent=1, sort_keys=True)) + "\n")


# ------------------------------------------------------------------ commands
def invite(m, role):
    t = nca_json(m, "machine", "invite", "--role", role, "--max-uses", "1", "--expires-in", "2h")
    SECRETS.append(t["value"])
    return {"value": t["value"], "id": t["id"]}


def run_commands(phase, cmds, tokens, own):
    """Each command once. `own`: {machine: (name, id)} of the cluster the machine belongs to."""
    for label, m, args, tok, usage in cmds:
        secret_args = [a for a in args if a.startswith("ncal_")]
        SECRETS.extend(x for x in secret_args if x not in SECRETS)
        t0 = time.time()
        r = mx(m, "timeout", "150", "nca", *args, inp=(tokens[tok]["value"] + "\n") if tok else "", timeout=200)
        dt = time.time() - t0
        shown = redact("nca " + " ".join(a if " " not in a else repr(a) for a in args))
        shown = shown.replace("<token>", "<link token>") if secret_args else shown
        if tok:
            shown += f" < join token {tok}"
        out, err = redact(r.stdout.strip()), redact(r.stderr.strip())
        CMDLOG.write(json.dumps({"phase": phase, "label": label, "machine": m, "command": shown,
                                 "exit": r.returncode, "seconds": round(dt, 2), "stdout": out, "stderr": err}) + "\n")
        CMDLOG.flush()
        say(f"[{phase}][{m}] {shown} -> exit {r.returncode} in {dt:.2f}s: {(err or out)[:400]}")
        name, cid = own[m]
        text = r.stdout + r.stderr
        record(f"{phase} refused: {label}", r.returncode not in (0, 124), f"exit {r.returncode}")
        record(f"{phase} names the cluster: {label}", f'cluster "{name}" (id {cid})' in text,
               f"name in message: {name in text}; id in message: {cid in text}", counted=not usage)


def setup_args(ip):
    return ["setup", "--name", "other", "--advertise", f"{ip}:7400"]


# ------------------------------------------------------------------ phase 1
def phase_running(cmds, tokens, own):
    time.sleep(3)
    before0 = {m: safe(snapshot, m) for m in MACHINES}
    # Longer than SAVE_INTERVAL_MS (15 s, daemon/src/machine/authorization.rs): a row the daemon saves by
    # itself differs between the two snapshots on a fast machine too.
    time.sleep(20)
    before = {m: safe(snapshot, m) for m in MACHINES}
    dump("p1-before.json", before)
    drift = {m: sorted(k for k, _, _ in diff(before0[m]["identity"], before[m]["identity"])) for m in MACHINES}
    say("identity rows that differ between the two snapshots before (left out):", {m: v for m, v in drift.items() if v})
    for m in MACHINES:
        bad = [k for k in MUST_STABLE if "/" + k in drift[m]]
        record(f"p1 {m} stable rows did not drift", not bad, bad)
    record("p1 identity rows present", all(k in before[m]["identity"] for m in MACHINES
                                           for k in ("cluster_id", "machine_id", "block"))
           and all(k in before[m]["identity"] for m in MACHINES if m != "m4" for k in ("data_key", "ca.key", "ca.pem")),
           {m: sorted(before[m]["identity"]) for m in ("m1", "m4")})
    for m in MACHINES:
        say(f"before {m}: cluster {before[m]['status']['cluster_name']} {before[m]['status']['cluster_id']} "
            f"{before[m]['status']['machine']} role {before[m]['status']['role']}, "
            f"{len(before[m]['containers'])} containers, listeners {before[m]['listeners']}, "
            f"files {sorted(before[m]['files'])}")
    apps = {m: [v[0] for v in before[m]["containers"].values() if "edge003" in v[0]] for m in MACHINES}
    say("app containers before:", apps)
    record("p1 pods running before (A 4, B 1, restored 1, worker m4 at least 1)",
           sum(len(apps[m]) for m in ("m1", "m2", "m3", "m4")) == 4 and len(apps["m5"]) == 1
           and len(apps["m6"]) == 1 and len(apps["m4"]) >= 1, {m: len(v) for m, v in apps.items()})

    say("phase 1 commands start:", uptime())
    run_commands("p1", cmds, tokens, own)
    say("phase 1 commands end:", uptime())
    time.sleep(15)
    after = {m: safe(snapshot, m, before[m]["raft"]["upto"]) for m in MACHINES}
    dump("p1-after.json", after)
    now_ms = time.time() * 1000

    for m in MACHINES:
        b, a = before[m], after[m]
        if "error" in a:
            record(f"p1 {m} cluster id unchanged", False, "not readable after the commands: " + a["error"])
            continue
        record(f"p1 {m} cluster id unchanged", a["status"]["cluster_id"] == b["status"]["cluster_id"]
               and a["identity"].get("cluster_id") == b["identity"]["cluster_id"],
               f"{b['status']['cluster_id']} -> {a['status']['cluster_id']}")
        record(f"p1 {m} machine id and address block unchanged", a["status"]["machine"] == b["status"]["machine"]
               and all(a["identity"].get(k) == b["identity"][k] for k in ("machine_id", "block")),
               f"{b['status']['machine']} -> {a['status']['machine']}")
        stable = {k: v for k, v in b["identity"].items() if "/" + k not in drift[m]}
        d = diff(stable, {k: a["identity"].get(k) for k in stable}) + diff(sorted(b["identity"]), sorted(a["identity"]))
        record(f"p1 {m} identity rows unchanged ({len(stable)} rows: ids, CA cert and keys, data key, block)", not d, brief(d))
        record(f"p1 {m} tls/, config.json, overlay.key unchanged", a["files"] == b["files"],
               f"{len(b['files'])} files; {brief(diff(b['files'], a['files']))}")
        record(f"p1 {m} data directory names unchanged", a["tree"] == b["tree"], brief(diff(b["tree"], a["tree"])))
        record(f"p1 {m} unit files unchanged", a["units"] == b["units"], brief(diff(b["units"], a["units"])))
        record(f"p1 {m} files under /root unchanged (contexts)", a["root_files"] == b["root_files"],
               f"{len(b['root_files'])} files; {brief(diff(b['root_files'], a['root_files']))}")
        record(f"p1 {m} status and machine list unchanged", a["status"] == b["status"] and a["machines"] == b["machines"],
               brief(diff(b["status"], a["status"]) + diff(b["machines"], a["machines"])))
        record(f"p1 {m} replicated log prefix unchanged",
               (a["raft"]["sha256"], a["raft"]["entries"]) == (b["raft"]["sha256"], b["raft"]["entries"]),
               f"entries {b['raft']['first']}..{b['raft']['upto']} ({b['raft']['entries']}), now up to "
               f"{a['raft']['last_now']}; sha256 {b['raft']['sha256'][:12]} -> {a['raft']['sha256'][:12]}")
        record(f"p1 {m} daemon not restarted, same nca processes, same nca listeners",
               (a["daemon"], a["nca_processes"], a["listeners"]) == (b["daemon"], b["nca_processes"], b["listeners"]),
               f"MainPID {b['daemon']['MainPID']}->{a['daemon']['MainPID']}, listeners "
               f"{len(b['listeners'])}->{len(a['listeners'])}, processes {len(b['nca_processes'])}->{len(a['nca_processes'])}")
        record(f"p1 {m} running containers keep running", a["containers"] == b["containers"],
               f"{len(b['containers'])} containers before, same ids and start times: {a['containers'] == b['containers']}")
        record(f"p1 {m} Docker networks unchanged", a["docker_networks"] == b["docker_networks"], b["docker_networks"])
    for m in ("m1", "m5", "m6"):
        b, a = before[m]["tokens"], after[m].get("tokens")
        if not isinstance(b, list) or not isinstance(a, list):
            record(f"p1 token list of {m} unchanged", False, f"{b} -> {a}")
            continue
        gone = [t for t in b if t not in a and t[3] is not None and t[3] <= now_ms]
        record(f"p1 token list of {m} unchanged (ids, scope, uses_left, expiry)", [t for t in b if t not in gone] == a,
               f"{len(b)} entries; uses_left before {[t[2] for t in b]} after {[t[2] for t in a]}; "
               f"expired and gone: {gone}")
    for key, t in tokens.items():
        owner = "m5" if key.startswith("B") else "m1"
        lists = [x.get(owner, {}).get("tokens") for x in (before, after)]
        uses = [next((e[2] for e in (x or []) if isinstance(x, list) and e[0] == t["id"]), "absent") for x in lists]
        record(f"p1 join token {key}: uses_left 1 before and after (no use charged)", uses == [1, 1], f"{uses}")
    return before


# ------------------------------------------------------------------ phases 2 to 4
def off_phase(phase, machines, cmds, tokens, own):
    time.sleep(5)
    before0 = {m: safe(off_snapshot, m) for m in machines}
    time.sleep(10)
    before = {m: safe(off_snapshot, m) for m in machines}
    dump(f"{phase}-before.json", before)
    drift = {m: sorted(f for f in set(before0[m]["all_files"]) | set(before[m]["all_files"])
                       if before0[m]["all_files"].get(f) != before[m]["all_files"].get(f)) for m in machines}
    say(f"{phase} files that differ between the two snapshots before (left out):", {m: v for m, v in drift.items() if v})
    keep = re.compile(r"\.db($|-wal$|-shm$)|\.pem$|\.key$|/config\.json$")
    for m in [x for x in machines if "error" in before[x]]:
        record(f"{phase} {m} cluster id unchanged", False, "not readable before the commands: " + before[m]["error"])
    machines_ok = [x for x in machines if "error" not in before[x]]
    for m in machines_ok:
        b = before[m]
        record(f"{phase} {m} no .db, key, certificate or config drifted", not [f for f in drift[m] if keep.search(f)], drift[m])
        say(f"{phase} before {m}: daemon {b['daemon']}, units {[u.split()[0] for u in b['units']]}, "
            f"-wal files {[f for f in b['all_files'] if f.endswith('-wal')]}, {len(b['all_files'])} files, "
            f"{len(b['containers'])} containers, nca processes {b['nca_processes']}")
    say(f"{phase} commands start:", uptime())
    run_commands(phase, cmds, tokens, own)
    say(f"{phase} commands end:", uptime())
    time.sleep(10)
    after = {m: safe(off_snapshot, m) for m in machines}
    dump(f"{phase}-after.json", after)
    for m in machines_ok:
        b, a = before[m], after[m]
        if "error" in a:
            record(f"{phase} {m} cluster id unchanged", False, a["error"])
            continue
        record(f"{phase} {m} cluster id unchanged", a["cluster_id"] == b["cluster_id"], f"{b['cluster_id']} -> {a['cluster_id']}")
        record(f"{phase} {m} machine id unchanged", a["machine_id"] == b["machine_id"], f"{b['machine_id']} -> {a['machine_id']}")
        fb = {f: h for f, h in b["all_files"].items() if f not in drift[m]}
        fa = {f: h for f, h in a["all_files"].items() if f not in drift[m]}
        record(f"{phase} {m} every file of /var/lib/nca, /etc/nca, /root, /run/nca unchanged", fa == fb,
               f"{len(fb)} files; {brief(diff(fb, fa))}")
        record(f"{phase} {m} unit files unchanged", a["units"] == b["units"], f"{len(b['units'])} units; {brief(diff(b['units'], a['units']))}")
        record(f"{phase} {m} daemon stays as it was, no nca process",
               a["daemon"] == b["daemon"] and not a["nca_processes"] and not b["nca_processes"],
               f"{b['daemon']} -> {a['daemon']}; processes {a['nca_processes']}")
        record(f"{phase} {m} running containers keep running", a["containers"] == b["containers"],
               f"{len(b['containers'])} containers, same ids and start times: {a['containers'] == b['containers']}")
        record(f"{phase} {m} Docker networks unchanged", a["docker_networks"] == b["docker_networks"], b["docker_networks"])


def off_commands(m, extra, tokens_own, tokens_other, restore):
    c = [
        (f"{m} setup --name --advertise", m, setup_args(IP[m]), None, False),
        (f"{m} setup --reserve-memory", m, ["setup", "--reserve-memory", "256Mi"], None, False),
        (f"{m} join, own cluster token ({tokens_own})", m,
         ["join", "--peer", PEER[OWNER[m]], "--token-stdin"], tokens_own, False),
        (f"{m} join, other cluster token ({tokens_other})", m,
         ["join", "--peer", PEER["m5" if OWNER[m] == "m1" else "m1"], "--token-stdin"], tokens_other, False),
    ]
    if restore:
        c.append((f"{m} setup --restore with authority", m, setup_args(IP[m]) + restore, None, False))
    return c


PEER = {m: f"{S}.{10 + int(m[1:])}:7400" for m in MACHINES}


def wait_active(m):
    end = time.time() + 120
    while time.time() < end:
        try:
            if all(x["state"] == "active" for x in nca_json("m3", "machines")["items"]) and \
                    nca_json(m, "status")["local"]["initialised"]:
                return True
        except Exception:
            pass
        time.sleep(3)
    return False


def guarded(phase, fn):
    """A phase that cannot finish (the control build changes the machines) is a failed assertion."""
    try:
        fn()
    except Exception as e:
        record(f"{phase} ran to its end", False, f"{type(e).__name__}: {str(e)[:400]}")


def main():
    say("binary", sh(["sha256sum", f"{W}/nca"]).stdout.split()[0], sh([f"{W}/nca", "version"]).stdout.strip())
    say("uptime at start:", uptime())
    ids = {m: nca_json(m, "status")["local"]["cluster_id"] for m in ("m1", "m5")}
    say("cluster A id", ids["m1"], "cluster B id", ids["m5"])
    record("setup: A and B are two clusters", ids["m1"] != ids["m5"], ids)
    own = {m: (NAMES[m], ids[OWNER[m]]) for m in MACHINES}
    for m in MACHINES:
        st = nca_json(m, "status")
        say(f"{m}: cluster id {st['local']['cluster_id']}, name {(st.get('cluster') or {}).get('name')}, "
            f"role {st['local'].get('role')}")

    restore_auth_sha = sh(["docker", "exec", f"{P}-m1", "sha256sum", "/srv/auth"], check=True).stdout.split()[0]
    restore = ["--restore", "/srv/b.db", "--restore-authority", "/srv/auth",
               "--restore-authority-sha256", restore_auth_sha]

    tokens = {"A-controller": invite("m1", "controller"), "A-worker": invite("m1", "worker"),
              "B-controller": invite("m5", "controller"), "B-worker": invite("m5", "worker")}
    say("fresh join tokens (ids only):", {k: v["id"] for k, v in tokens.items()})

    from website import Website
    web = Website(os.environ["WEB"])
    link_token = web.token("edge003")
    SECRETS.append(link_token)

    A, B = PEER["m1"], PEER["m5"]
    m1ip = IP["m1"]

    def join(peer, *more):
        return ["join", "--peer", peer, "--token-stdin", *more]

    def one(m, label, args, tok=None, usage=False):
        return (f"{m} {label}", m, args, tok, usage)

    cmds = [
        # the record's three commands
        one("m1", "setup --name other --advertise (record)", setup_args(m1ip)),
        one("m2", "join, fresh token of its own cluster (record)", join(A, "--advertise", f"{IP['m2']}:7400"), "A-controller"),
        one("m2", "join, token of the second cluster (record)", join(B, "--advertise", f"{IP['m2']}:7400"), "B-controller"),
        # each option alone, on the machine that ran nca setup
        one("m1", "setup --name", ["setup", "--name", "other"]),
        one("m1", "setup --name (the cluster's own name)", ["setup", "--name", "edge003-a"]),
        one("m1", "setup --advertise", ["setup", "--advertise", f"{m1ip}:7400"]),
        one("m1", "setup --admin-san", ["setup", "--admin-san", "edge003.example"]),
        one("m1", "setup --pod-cidr", ["setup", "--pod-cidr", "10.96.0.0/16"]),
        one("m1", "setup --machine-prefix", ["setup", "--machine-prefix", "26"]),
        one("m1", "setup --restore", ["setup", "--restore", "/srv/b.db"]),
        one("m1", "setup --restore with authority and its SHA-256", ["setup", *restore]),
        one("m1", "setup --save-context", ["setup", "--save-context", "edge003-ctx"]),
        one("m1", "setup --reserve-cpu", ["setup", "--reserve-cpu", "0.5"]),
        one("m1", "setup --reserve-memory", ["setup", "--reserve-memory", "256Mi"]),
        one("m1", "setup --reserve-disk", ["setup", "--reserve-disk", "1Gi"]),
        one("m1", "setup, every option", [*setup_args(m1ip), "--admin-san", "edge003.example", "--pod-cidr",
                                          "10.96.0.0/16", "--machine-prefix", "26", "--reserve-cpu", "0.5",
                                          "--reserve-memory", "256Mi", "--reserve-disk", "1Gi", "--save-context",
                                          "edge003-ctx"]),
        one("m1", "setup, every option with --restore", [*setup_args(m1ip), "--admin-san", "edge003.example",
                                                         "--pod-cidr", "10.96.0.0/16", "--machine-prefix", "26",
                                                         "--save-context", "edge003-ctx", *restore]),
        one("m1", "setup link token --name", ["setup", link_token, "--name", "other"]),
        one("m1", "setup --restore-authority without --restore", ["setup", "--restore-authority", "/srv/auth"], usage=True),
        one("m1", "setup --restore-authority-sha256 without --restore",
            ["setup", "--restore-authority-sha256", restore_auth_sha], usage=True),
        one("m1", "join, token of its own cluster", join(A), "A-controller"),
        one("m1", "join, token of the second cluster", join(B), "B-controller"),
        # joined machines
        one("m2", "setup --name --advertise", setup_args(IP["m2"])),
        one("m2", "setup link token --name", ["setup", link_token, "--name", "other"]),
        one("m3", "setup --name --advertise", setup_args(IP["m3"])),
        one("m3", "join, token of its own cluster", join(A), "A-controller"),
        one("m4", "setup --name --advertise (worker)", setup_args(IP["m4"])),
        one("m4", "join, own worker token, ingress and options (worker)",
            join(PEER["m2"], "--ingress", "--advertise", f"{IP['m4']}:7400", "--admin-san", "x.example",
                 "--reserve-cpu", "0.5"), "A-worker"),
        one("m4", "join, other cluster's worker token, --reserve-memory (worker)",
            join(B, "--reserve-memory", "256Mi"), "B-worker"),
        # the second cluster and the restored one
        one("m5", "setup --name", ["setup", "--name", "again"]),
        one("m5", "join, token of the first cluster", join(A), "A-controller"),
        one("m6", "setup --name --advertise (restored)", setup_args(IP["m6"])),
        one("m6", "join, token of the first cluster (restored)", join(A), "A-worker"),
        one("m6", "join, token of its own cluster (restored)", join(B), "B-controller"),
    ]
    say("==== phase 1: daemon running")
    guarded("p1", lambda: phase_running(cmds, tokens, own))

    say("==== phase 2: daemon stopped")
    for m in ("m1", "m4", "m6"):
        say(f"systemctl stop nca on {m}:", mx(m, "systemctl", "stop", "nca").returncode)
    p2 = off_commands("m1", None, "A-controller", "B-controller", restore) \
        + off_commands("m4", None, "A-worker", "B-worker", None) \
        + off_commands("m6", None, "B-controller", "A-controller", None)
    p2.append(("m1 setup link token --name", "m1", ["setup", link_token, "--name", "other"], None, False))
    guarded("p2", lambda: off_phase("p2", ["m1", "m4", "m6"], p2, tokens, own))
    for m in ("m1", "m4", "m6"):
        mx(m, "systemctl", "start", "nca")
    record("p2 machines active again after the daemons start", wait_active("m1") and wait_active("m4"))

    say("==== phase 3: daemon killed")
    r = mx("m4", "sh", "-c", "p=$(systemctl show nca -P MainPID); kill -9 $p; systemctl stop nca; systemctl is-active nca")
    say("kill -9 then stop on m4:", r.stdout.strip())
    guarded("p3", lambda: off_phase("p3", ["m4"], off_commands("m4", None, "A-worker", "B-worker", None), tokens, own))
    mx("m4", "systemctl", "start", "nca")
    record("p3 m4 active again after its daemon starts", wait_active("m4"))

    say("==== phase 4: uninstalled without --purge")
    for m in ("m2", "m5"):
        u = mx(m, "nca", "uninstall")
        say(f"nca uninstall on {m}: exit {u.returncode}: {(u.stdout + u.stderr).strip()[:600]}")
    p4 = off_commands("m2", None, "A-controller", "B-controller", None) \
        + off_commands("m5", None, "B-controller", "A-controller", None)
    guarded("p4", lambda: off_phase("p4", ["m2", "m5"], p4, tokens, own))

    st = web.state()
    link = st["links"]["edge003"]
    record("the link token's website got no call", link["calls"] == 0 and link["checks"] == 0,
           f"calls {link['calls']}, checks {link['checks']}")
    dump("results.json", results)
    leaked = []
    for f in os.listdir(OUT):
        text = open(os.path.join(OUT, f), errors="replace").read()
        if SECRET_RE.search(text) or any(s in text for s in SECRETS):
            leaked.append(f)
    record("no key or token in the output files", not leaked, leaked)
    dump("results.json", results)
    counted = [x for x in results if x["counted"]]
    bad = [x["name"] for x in counted if not x["ok"]]
    notes = [x for x in results if not x["counted"]]
    say(f"{len(counted) - len(bad)} of {len(counted)} assertions hold")
    for n in bad:
        say("failed:", n)
    say("recorded, not counted:", [(n["name"], n["ok"]) for n in notes])
    say("uptime at end:", uptime())
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
