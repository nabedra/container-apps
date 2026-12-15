#!/usr/bin/env python3
"""SEC-023, host side (WSL): removing a secret removes its value. One phase per call:

    check.py setup      sets `s` and `keep`, deploys app `old` and job `jold` with env S from `s`, starts a long run
    check.py stall      redeploys both with no reference to `s`; the new `old` never listens, so its earlier pods stay
    check.py remove     B1, `nca secret remove s`, list through each machine from the moment the call returns, B2,
                        sealed record before and after in the backups and in the live machines' state files
    check.py restore    two fresh machines on isolated networks, one restored from B1, one from B2
    check.py reset      sets `s` again with a new value, deploys app `fresh`, B3
    check.py sdk        removes a second secret through `cluster.secrets.remove`, then removes `s` while `fresh` references it
    check.py leak-check stops if a value is in a file of the out directory
    check.py control    the file search and the list check against things that are not there

The values are random per run (`$LIVE_WORK/values-sec023.json`, mode 600) and are only compared, never printed.
Needs `live prepare && live enroll` first (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE set).
"""
import base64
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

P = live.PREFIX
WORK = live.WORK
MACH = ["m1", "m2", "m3", "m4"]
CTRL = ["m1", "m2", "m4"]  # controllers: the worker m3 answers no cluster command on its socket
LIVE = os.path.expanduser("~/nca123/bin/live")
NCA_BIN = open(os.path.expanduser("~/nca123/rel/CURRENT")).read().strip()
OUT = os.path.join(HERE, "out")
VALUES_FILE = os.path.join(WORK, "values-sec023.json")
MACHINE_IMAGE = "nca-live-machine:1"


def values():
    if not os.path.exists(VALUES_FILE):
        v = {k: base64.b64encode(os.urandom(48)).decode() for k in ("s1", "s2", "keep", "sdk")}
        fd = os.open(VALUES_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(v, f)
    return json.load(open(VALUES_FILE))


V = values()
LABEL = {V["s1"]: "s1", V["s2"]: "s2", V["keep"]: "keep", V["sdk"]: "sdk"}


def emit(tag, **data):
    print(tag + " " + json.dumps(data, sort_keys=True, default=str), flush=True)


def uptime():
    return open("/proc/loadavg").read().split()[:3]


def sha(b):
    return hashlib.sha256(b).hexdigest()


def nca(machine, *args, input=None, check=True):
    """`nca --json ARGS` on the machine: (exit code, parsed output or text)."""
    r = subprocess.run(["docker", "exec", "-i", f"{P}-{machine}", "nca", "--json", *args], input=input,
                       capture_output=True, text=True, timeout=120)
    if check and r.returncode:
        raise RuntimeError(f"{machine}: nca {' '.join(args)} exited {r.returncode}: {r.stderr.strip()[:300]}")
    text = r.stdout if r.returncode == 0 else (r.stderr or r.stdout)
    try:
        return r.returncode, json.loads(text)
    except ValueError:
        return r.returncode, text.strip()


def client(*args):
    """The SDK side (`client.py`) through the client container; stdout lines are printed, never values."""
    r = subprocess.run([LIVE, "client", "m2", "python3", "-", *args], input=open(os.path.join(HERE, "client.py")).read(),
                       capture_output=True, text=True, timeout=600)
    for line in r.stdout.splitlines():
        print("CLIENT " + line, flush=True)
    if r.returncode:
        emit("CLIENT_FAILED", args=args, rc=r.returncode, stderr_tail=r.stderr.strip()[-500:])
        raise SystemExit(1)


def names(machine):
    _, d = nca(machine, "secret", "list")
    return {i.get("name", i.get("id")) for i in d["items"]}


def secret_state():
    """Names and versions of the secrets as each machine lists them."""
    out = {}
    for m in CTRL:
        _, d = nca(m, "secret", "list")
        out[m] = {i.get("name", i.get("id")): i.get("version") for i in d["items"]}
    return out


# ---- containers -----------------------------------------------------------------------------

def snapshot(label):
    """Every container of every machine that has a variable S or any variable holding one of the values."""
    rows = []
    script = ('for c in $(docker ps -aq --no-trunc); do docker inspect --format '
              '"{{.Name}}|{{.Id}}|{{json .Config.Env}}|{{.State.Running}}|{{.State.StartedAt}}" $c; done')
    for m in MACH:
        for line in live.mx(m, "sh", "-c", script).splitlines():
            name, cid, env_json, running, started = line.split("|", 4)
            env = json.loads(env_json) if env_json != "null" else []
            kv = [e.split("=", 1) for e in env if "=" in e]
            s = dict(kv).get("S")
            holding = sorted(k for k, v in kv for val in LABEL if val in v)
            if s is None and not holding:
                continue
            row = {"machine": m, "name": name.lstrip("/"), "running": running == "true", "started": started,
                   "S_in_Config.Env": LABEL.get(s, "other") if s is not None else "absent", "vars_holding_a_value": holding}
            if row["running"] and s is not None:
                r = subprocess.run(["docker", "exec", f"{P}-{m}", "docker", "exec", cid, "printenv", "S"], capture_output=True)
                row["printenv_S"] = LABEL.get(r.stdout.decode()[:-1], "other") if r.returncode == 0 else f"exit {r.returncode}"
            full = subprocess.run(["docker", "exec", f"{P}-{m}", "docker", "inspect", cid], capture_output=True).stdout.decode()
            row["inspect_holds"] = sorted({lbl for val, lbl in LABEL.items() if val in full})
            rows.append(row)
    for row in rows:
        emit("CONTAINER", label=label, **row)
    return rows


def probe(prefix):
    """State of the container whose name starts with `prefix`, wherever it runs: running, started, and what its own
    `printenv S` gives, as a label."""
    for m in MACH:
        out = live.mx(m, "sh", "-c", f'for c in $(docker ps -aq --no-trunc --filter name={prefix}); do docker inspect --format '
                      '"{{.Name}}|{{.Id}}|{{.State.Status}}|{{.State.StartedAt}}|{{.State.FinishedAt}}" $c; done').strip()
        for line in out.splitlines():
            name, cid, status, started, finished = line.split("|")
            row = {"machine": m, "name": name.lstrip("/"), "status": status, "started": started, "finished": finished}
            if status == "running":
                r = subprocess.run(["docker", "exec", f"{P}-{m}", "docker", "exec", cid, "printenv", "S"], capture_output=True)
                row["printenv_S"] = LABEL.get(r.stdout.decode()[:-1], "other") if r.returncode == 0 else f"exit {r.returncode}"
            return row
    return {"status": "no such container"}


# ---- timing of the list --------------------------------------------------------------------

def poll(t0, watch, cap=8.0, extra=5):
    """Lists the secrets through every machine in parallel, again and again, from t0 (the moment the remove call
    returned): per machine the calls as (start, end, {name: present}). Stops `extra` calls after the first list
    in which watch[0] is absent, or at `cap` seconds."""
    calls = {m: [] for m in CTRL}

    def run(m):
        after = None
        while time.monotonic() - t0 < cap:
            a = time.monotonic() - t0
            listed = names(m)
            b = time.monotonic() - t0
            calls[m].append((round(a, 3), round(b, 3), {w: w in listed for w in watch}))
            if after is None and not calls[m][-1][2][watch[0]]:
                after = 0
            elif after is not None:
                after += 1
                if after >= extra:
                    return

    ts = [threading.Thread(target=run, args=(m,)) for m in CTRL]
    [t.start() for t in ts]
    [t.join() for t in ts]
    return calls


def absent_within(calls, name, limit=5.0):
    """Per machine: a list that ended within `limit` s shows `name` absent, and no later list shows it again."""
    res = {}
    for m, cs in calls.items():
        first = next((c for c in cs if not c[2][name]), None)
        later = [c for c in cs if first and c[0] >= first[0] and c[2][name]]
        res[m] = bool(first and first[1] <= limit and not later)
    return res


def report_timing(label, calls, name, control_name):
    for m, cs in calls.items():
        first = next((c for c in cs if not c[2][name]), None)
        emit("LIST_TIMING", label=label, machine=m, secret=name, calls=len(cs),
             first_call_start_s=cs[0][0], first_call_end_s=cs[0][1],
             first_absent_call_start_s=first[0] if first else None, first_absent_call_end_s=first[1] if first else None,
             calls_before_first_absent=cs.index(first) if first else None,
             present_after_absent=any(c[2][name] for c in cs[cs.index(first):]) if first else None,
             control_secret=control_name, control_present_in_all_calls=all(c[2][control_name] for c in cs),
             control_present_in_calls=sum(1 for c in cs if c[2][control_name]))
    ok = absent_within(calls, name)
    emit("LIST_CHECK", label=label, secret=name, limit_s=5.0, absent_within_limit=ok, passed=all(ok.values()))
    return ok


# ---- backups and the sealed record ------------------------------------------------------------

def backup(label):
    f, a = f"/root/{label}.db", f"/root/{label}-authority.json"
    live.mx("m1", "rm", "-f", f, a)
    _, out = nca("m1", "cluster", "backup", "--out", f)
    _, auth = nca("m1", "cluster", "restore-authority", "--out", a)
    for src, dst in ((f, f"{WORK}/{label}.db"), (a, f"{WORK}/{label}-authority.json")):
        subprocess.run(["docker", "cp", f"{P}-m1:{src}", dst], check=True, capture_output=True)
    raw = open(f"{WORK}/{label}.db", "rb").read()
    asha = sha(open(f"{WORK}/{label}-authority.json", "rb").read())
    emit("BACKUP", label=label, backup_output=out, file_bytes=len(raw), file_sha256=sha(raw), trailer_magic=raw[-64:-48],
         authority_output=auth if len(json.dumps(auth)) < 400 else sorted(auth), authority_sha256=asha)
    return raw, asha


def sqlite_of(raw, label):
    assert raw[-64:-48] == b"nca-backup-file\n"
    path = f"{WORK}/{label}.sqlite"
    open(path, "wb").write(raw[:-64])
    return raw[:-64], sqlite3.connect(path)


def sealed_rows(label, con, name):
    """What the replicated state holds under `name`, per table (ciphertext only by length and hash prefix)."""
    q = {"secret": "select version, ciphertext from secret where name=?",
         "secret_version": "select version, ciphertext from secret_version where name=?",
         "secret_version_floor": "select version from secret_version_floor where name=?",
         "secret_meta": "select digest, updated_at from secret_meta where name=?",
         "pinned_secret": "select app, pod, generation, version from pinned_secret where secret=?"}
    out = {}
    for table, sql in q.items():
        rows = []
        for r in con.execute(sql, (name,)):
            r = list(r)
            for i, x in enumerate(r):
                if isinstance(x, bytes):
                    r[i] = {"bytes": len(x), "sha256_12": sha(x)[:12],
                            **{f"equals_sha256_of_{lbl}": x in (hashlib.sha256(v.encode()).digest(),
                                                                hashlib.sha256(v.encode()).hexdigest().encode())
                               for v, lbl in LABEL.items()}}
            rows.append(r)
        out[table] = rows
    emit("SEALED", label=label, secret=name, rows=out)
    return out


def ciphertext(con, name):
    r = con.execute("select ciphertext from secret where name=?", (name,)).fetchone()
    return r[0] if r else None


def needles(c1):
    n = {"ciphertext_whole": c1, "ciphertext_first24": c1[:24], "ciphertext_last24": c1[-24:]}
    for v, lbl in ((V["s1"], "s1"), (V["s2"], "s2")):
        n[f"{lbl}_raw"] = v.encode()
        n[f"{lbl}_sha256_digest"] = hashlib.sha256(v.encode()).digest()
        n[f"{lbl}_sha256_hex"] = hashlib.sha256(v.encode()).hexdigest().encode()
    return n


def count(data, needle):
    n, i = 0, 0
    while True:
        i = data.find(needle, i)
        if i < 0:
            return n
        n, i = n + 1, i + 1


def file_counts(label, where, data, c1):
    emit("NEEDLES", label=label, where=where, bytes=len(data), **{k: count(data, n) for k, n in needles(c1).items()},
         refs_by_name_in_declarations={"s": count(data, b'{"secret":"s"}') + count(data, b'{"secret": "s"}')})


def fetch_state(label):
    """Copies /var/lib/nca of every machine to the host: {machine: {file: bytes}}."""
    root = f"{WORK}/state-{label}"
    subprocess.run(["rm", "-rf", root])
    os.makedirs(root)
    out = {}
    for m in MACH:
        subprocess.run(["docker", "cp", f"{P}-{m}:/var/lib/nca", f"{root}/{m}"], check=True, capture_output=True)
        files = {}
        for d, _, fs in os.walk(f"{root}/{m}"):
            for f in fs:
                p = os.path.join(d, f)
                if os.path.isfile(p) and not os.path.islink(p):
                    files[os.path.relpath(p, f"{root}/{m}")] = open(p, "rb").read()
        out[m] = files
    return out


def search_state(label, state, c1):
    for m, files in state.items():
        hits = {}
        for f, data in files.items():
            c = {k: count(data, n) for k, n in needles(c1).items()}
            if any(c.values()):
                hits[f] = {k: v for k, v in c.items() if v}
        emit("STATE_SEARCH", label=label, machine=m, files_scanned=len(files), bytes_scanned=sum(map(len, files.values())),
             files_with_hits=hits)


# ---- phases -------------------------------------------------------------------------------------

def phase_setup():
    emit("START", load_average=uptime(), binary=NCA_BIN, binary_sha256=sha(open(NCA_BIN, "rb").read()))
    rc, o = nca("m1", "secret", "set", "s", "--value-stdin", input=V["s1"])
    emit("SET", name="s", rc=rc, output=o)
    rc, o = nca("m1", "secret", "set", "keep", "--value-stdin", input=V["keep"])
    emit("SET", name="keep", rc=rc, output=o)
    emit("LIST", label="after set", secrets=secret_state())
    rc, o = nca("m3", "secret", "list", check=False)
    emit("WORKER_LIST", machine="m3", rc=rc, error=o["error"]["code"] if isinstance(o, dict) else str(o)[:200])
    client("old")
    snapshot("after old deployed")


def phase_stall():
    client("stall")
    snapshot("after redeploy without the reference")


def phase_swap():
    """Replaces `old` and `jold` (their pods pin `s` while they run) with `slow`."""
    _, runs = nca("m1", "job", "runs", "jold")
    for r in runs["items"]:
        if r["state"] == "running":  # a run in flight pins `s` and the removal of `s` is refused until it ends
            rc, o = nca("m1", "job", "run", "cancel", r["id"], check=False)
            emit("RUN_CANCELLED", run=r["id"], rc=rc)
    time.sleep(5)
    for kind, name in (("app", "old"), ("job", "jold")):
        rc, o = nca("m1", kind, "remove", name, check=False)
        emit("REMOVED", kind=kind, name=name, rc=rc, output=o)
    live.wait_until("old pods gone", lambda: not [r for r in snapshot_quiet() if r["name"].startswith(("nca-old", "nca-_crons-jold"))], 60, 2)
    client("slow")
    snapshot("after slow deployed")


def snapshot_quiet():
    rows = []
    for m in MACH:
        for line in live.mx(m, "sh", "-c", 'docker ps -a --format "{{.Names}}"').splitlines():
            rows.append({"machine": m, "name": line})
    return rows


def phase_remove():
    emit("LIST", label="before remove", secrets=secret_state())
    b1, _ = backup("B1")
    _, con1 = sqlite_of(b1, "B1")
    c1 = ciphertext(con1, "s")
    assert c1, "B1 has no ciphertext for s"
    sealed_rows("B1", con1, "s")
    sealed_rows("B1", con1, "keep")
    before = fetch_state("before")
    search_state("live state before remove", before, c1)
    snapshot("before remove")
    emit("REMOVE_START", load_average=uptime())
    # The app is removed first: its container then runs on (stop_timeout 90 s, PID 1 ignores SIGTERM). The secret is
    # removed as soon as the cluster accepts it; every refusal is logged with the state of the container.
    _, o = nca("m1", "app", "remove", "slow")
    t_app = time.monotonic()
    emit("APP_REMOVE", app="slow", output=o)
    n = 0
    while True:
        n += 1
        rc, o = nca("m1", "secret", "remove", "s", check=False)
        t0 = time.monotonic()
        if rc == 0:
            emit("REMOVE", attempt=n, seconds_after_app_removal=round(t0 - t_app, 1), rc=rc, output=o)
            break
        emit("REMOVE_REFUSED", attempt=n, seconds_after_app_removal=round(t0 - t_app, 1), rc=rc, output=o,
             slow_container=probe("nca-slow-main-0"))
        if t0 - t_app > 150:
            return 1
        time.sleep(3)
    calls = poll(t0, ("s", "keep"))
    report_timing("CLI remove through m1", calls, "s", "keep")
    emit("SLOW_CONTAINER_AFTER_REMOVE", **probe("nca-slow-main-0"))
    emit("TIMING_LOAD", load_average=uptime())
    b2, _ = backup("B2")
    d2, con2 = sqlite_of(b2, "B2")
    sealed_rows("B2", con2, "s")
    sealed_rows("B2", con2, "keep")
    d1 = b1[:-64]
    file_counts("B1 file", "B1.db", b1, c1)
    file_counts("B2 file", "B2.db", b2, c1)
    emit("TABLE_COUNTS", B1={t: con1.execute(f"select count(*) from {t}").fetchone()[0]
                             for t in ("secret", "secret_version", "secret_version_floor", "secret_meta", "pinned_secret")},
         B2={t: con2.execute(f"select count(*) from {t}").fetchone()[0]
             for t in ("secret", "secret_version", "secret_version_floor", "secret_meta", "pinned_secret")})
    after = fetch_state("after")
    search_state("live state after remove", after, c1)
    snapshot("after remove")


def isolated_machine(idx):
    """A plain Docker machine of this prefix on its own internal network (no route to anything else)."""
    net, c, ip = f"{P}-iso{idx}", f"{P}-r{idx}", f"172.30.{int(live.SUBNET.split('.')[-1]) + idx - 1}"
    subnet = f"{ip}.0/24"
    sh = lambda *a, **k: subprocess.run(a, capture_output=True, text=True, **k)
    r = sh("docker", "network", "create", "--internal", "--subnet", subnet, "--gateway", f"{ip}.1", net)
    assert r.returncode == 0, r.stderr
    mods = ["-v", "/lib/modules:/lib/modules:ro"] if os.path.isdir("/lib/modules") else []
    r = sh("docker", "run", "-d", "--name", c, "--hostname", f"r{idx}", "--privileged", "--cgroupns=private",
           "--cpus", "1", "--memory", "2g", "--network", net, "--ip", f"{ip}.11", "--tmpfs", "/run", "--tmpfs", "/run/lock",
           "--tmpfs", "/tmp", "-v", f"{c}-docker:/var/lib/docker", *mods, MACHINE_IMAGE)
    assert r.returncode == 0, r.stderr
    live.wait_until("systemd boot", lambda: sh("docker", "exec", c, "systemctl", "is-active", "--quiet", "multi-user.target").returncode == 0, 90, 2)
    sh("docker", "cp", NCA_BIN, f"{c}:/usr/local/bin/nca")
    r = sh("docker", "exec", c, "nca", "install")
    assert r.returncode == 0, r.stderr
    live.wait_until("nca socket", lambda: sh("docker", "exec", c, "test", "-S", "/run/nca/nca.sock").returncode == 0, 60, 2)
    return c, net, f"{ip}.11"


def drop_machine(c, net):
    subprocess.run(["docker", "rm", "-f", c], capture_output=True)
    subprocess.run(["docker", "volume", "rm", f"{c}-docker"], capture_output=True)
    subprocess.run(["docker", "network", "rm", net], capture_output=True)


def tcp(frm, host, port=7400):
    return subprocess.run(["docker", "exec", frm, "timeout", "4", "bash", "-c", f"exec 3<>/dev/tcp/{host}/{port}"],
                          capture_output=True).returncode


def restore_one(idx, label, asha):
    c, net, ip = isolated_machine(idx)
    try:
        emit("RESTORE_MACHINE", label=label, container=c, network=net, ip=ip, load_average=uptime(),
             networks_of_the_machine=sorted(json.loads(subprocess.run(
                 ["docker", "inspect", c, "--format", "{{json .NetworkSettings.Networks}}"], capture_output=True, text=True).stdout)),
             network_internal=subprocess.run(["docker", "network", "inspect", net, "--format", "{{.Internal}}"],
                                             capture_output=True, text=True).stdout.strip(),
             binary_sha256=subprocess.run(["docker", "exec", c, "sha256sum", "/usr/local/bin/nca"],
                                          capture_output=True, text=True).stdout.split()[0])
        for name in (f"{label}.db", f"{label}-authority.json"):
            subprocess.run(["docker", "cp", f"{WORK}/{name}", f"{c}:/root/{name}"], check=True, capture_output=True)
        r = subprocess.run(["docker", "exec", c, "nca", "--json", "init", "--name", f"{P}-restored-{label.lower()}", "--advertise", f"{ip}:7400",
                            "--restore", f"/root/{label}.db", "--restore-authority", f"/root/{label}-authority.json",
                            "--restore-authority-sha256", asha], capture_output=True, text=True)
        keys = None
        try:
            keys = sorted(json.loads(r.stdout))
        except ValueError:
            pass
        emit("RESTORE_INIT", label=label, rc=r.returncode, result_keys=keys, stderr_tail=r.stderr.strip()[-300:])
        if r.returncode:
            return None

        def serving():
            return subprocess.run(["docker", "exec", c, "nca", "--json", "secret", "list"], capture_output=True).returncode == 0
        live.wait_until("restored daemon", serving, 90, 2)
        rc, lst = nca_on(c, "secret", "list")
        listed = {i.get("name", i.get("id")): i.get("version") for i in lst["items"]}
        _, ms = nca_on(c, "machines")
        _, st = nca_on(c, "cluster", "status")
        emit("RESTORED_LIST", label=label, secrets=listed, s_listed="s" in listed, keep_listed="keep" in listed,
             machines=[m.get("id") for m in ms["items"]] if isinstance(ms, dict) else ms,
             cluster_status_keys=sorted(st) if isinstance(st, dict) else st)
        emit("ISOLATION", label=label, restored_to_live_m1_tcp7400_exit=tcp(c, "172.31.242.11"),
             live_m1_to_restored_tcp7400_exit=tcp(f"{P}-m1", ip), live_m1_to_restored_tcp7400_control_self_exit=tcp(f"{P}-m1", "172.31.242.12"))
        return listed
    finally:
        drop_machine(c, net)


def nca_on(container, *args):
    r = subprocess.run(["docker", "exec", container, "nca", "--json", *args], capture_output=True, text=True, timeout=120)
    try:
        return r.returncode, json.loads(r.stdout)
    except ValueError:
        return r.returncode, r.stdout.strip()


def phase_restore():
    a1 = sha(open(f"{WORK}/B1-authority.json", "rb").read())
    a2 = sha(open(f"{WORK}/B2-authority.json", "rb").read())
    emit("AUTHORITIES", A1_sha256=a1, A2_sha256=a2, same=a1 == a2)
    l1 = restore_one(1, "B1", a1)
    l2 = restore_one(2, "B2", a2)
    emit("RESTORE_CHECK", B1_lists_s=bool(l1 and "s" in l1), B2_lists_s=bool(l2 and "s" in l2),
         B1_lists_keep=bool(l1 and "keep" in l1), B2_lists_keep=bool(l2 and "keep" in l2),
         passed=bool(l1 and l2 and "s" in l1 and "s" not in l2))


def phase_reset():
    rc, o = nca("m1", "secret", "set", "s", "--value-stdin", input=V["s2"])
    emit("SET again", name="s", rc=rc, output=o)
    emit("LIST", label="after set again", secrets=secret_state())
    client("fresh")
    snapshot("after fresh deployed")
    b3, _ = backup("B3")
    d3, con3 = sqlite_of(b3, "B3")
    sealed_rows("B3", con3, "s")
    c1 = ciphertext(sqlite_of(open(f"{WORK}/B1.db", "rb").read(), "B1")[1], "s")
    c3 = ciphertext(con3, "s")
    emit("NEW_SECRET", new_ciphertext_differs_from_B1=c3 != c1, B3_holds_B1_ciphertext=count(b3, c1) > 0)


def phase_sdk():
    rc, o = nca("m1", "secret", "set", "s-sdk", "--value-stdin", input=V["sdk"])
    emit("SET", name="s-sdk", rc=rc, output=o)
    emit("LIST", label="before sdk remove", secrets=secret_state())
    emit("REMOVE_START", load_average=uptime())
    p = subprocess.Popen([LIVE, "client", "m2", "python3", "-", "sdk-remove", "s-sdk"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, text=True)
    p.stdin.write(open(os.path.join(HERE, "client.py")).read())
    p.stdin.close()
    t0 = None
    for line in p.stdout:
        print("CLIENT " + line.rstrip(), flush=True)
        if "REMOVE_RETURNED" in line:
            t0 = time.monotonic()
            break
    assert t0, "the SDK call did not return"
    calls = poll(t0, ("s-sdk", "keep"))
    p.wait()
    report_timing("SDK remove", calls, "s-sdk", "keep")
    rc, o = nca("m1", "secret", "remove", "s", check=False)
    emit("REMOVE_REFERENCED", name="s", rc=rc, output=o, still_listed="s" in names("m1"))
    # The sealed record of the removed first `s` in the live machines' files, a few minutes after the removal
    # (the slow container may still be stopping).
    c1 = ciphertext(sqlite_of(open(f"{WORK}/B1.db", "rb").read(), "B1")[1], "s")
    search_state("live state at the end", fetch_state("late"), c1)
    emit("SLOW_CONTAINER_AT_END", **probe("nca-slow-main-0"))


def phase_slowend():
    """Waits for the container of the removed app `slow` to stop (its stop_timeout is 90 s) and records when."""
    t = time.monotonic()
    while time.monotonic() - t < 150:
        row = probe("nca-slow-main-0")
        if row.get("status") != "running":
            break
        time.sleep(2)
    emit("SLOW_CONTAINER_END", waited_s=round(time.monotonic() - t, 1), **row)
    emit("LIST", label="at the end", secrets=secret_state())


def phase_control():
    """The file search finds a planted sealed record and nothing else; a never-removed secret is reported present."""
    raw = open(f"{WORK}/B1.db", "rb").read()
    _, con1 = sqlite_of(raw, "B1")
    c1 = ciphertext(con1, "s")
    planted = os.urandom(300) + c1 + os.urandom(300)
    emit("CONTROL_SEARCH", planted_found=count(planted, c1), random_found=count(os.urandom(100000), c1),
         truncated_ciphertext_found=count(planted, c1[:-1] + bytes([c1[-1] ^ 1])))
    # The list check on the secret that was never removed: it must say "still listed", not "absent".
    calls = {m: [(0.0, 0.1, {"keep": "keep" in names(m)}), (0.2, 0.3, {"keep": "keep" in names(m)})] for m in CTRL}
    emit("CONTROL_LIST_CHECK", secret="keep", absent_within_5s=absent_within(calls, "keep"),
         check_passed=all(absent_within(calls, "keep").values()))


def leak_check():
    bad = []
    for d, _, fs in os.walk(OUT):
        for f in fs:
            data = open(os.path.join(d, f), "rb").read()
            if any(v.encode() in data or v.encode().hex().encode() in data for v in LABEL):
                bad.append(os.path.join(d, f))
    print("LEAK_CHECK " + json.dumps({"files_with_a_value": bad}))
    return 1 if bad else 0


if __name__ == "__main__":
    phase = sys.argv[1]
    fn = {"setup": phase_setup, "stall": phase_stall, "swap": phase_swap, "remove": phase_remove, "restore": phase_restore, "reset": phase_reset,
          "sdk": phase_sdk, "slowend": phase_slowend, "control": phase_control, "leak-check": leak_check}[phase]
    sys.exit(fn() or 0)
