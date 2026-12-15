#!/usr/bin/env python3
"""SEC-041: a control-plane backup is admin-only and created 0600.

    check.py tools | setup | creds | files | nonroot | content | sdk | clean

Run through ``run.sh``. Keys, tokens and backup copies live in the private store
(``lib.STORE``, outside the clone); no phase prints one. Output: ``$SEC041_OUT`` (default ``out/``).

Machines of the live fixture: m2 is the daemon under observation (a follower), m4 runs the remote
CLI, m1 is the leader and is left alone, m3 is the worker.
"""

import base64
import hashlib
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import *  # noqa: E402,F401,F403
import lib  # noqa: E402

OUT = os.environ.get("SEC041_OUT") or os.path.join(HERE, "out")
os.makedirs(OUT, exist_ok=True)
DM, CM = "m2", "m4"          # daemon under observation, machine of the remote CLI
W = "/srv/s41"               # working directory in the containers (0755, so a non-root user can try)
BK, TR = f"{W}/bk", f"{W}/tr"
DATA = "/var/lib/nca"
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
RESULTS = {}
_log = None


def log(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True)
    if _log:
        _log.write(s + "\n")
        _log.flush()


def uptime():
    return open("/proc/loadavg").read().split()[0]


def result(name, ok, detail=""):
    RESULTS[name] = {"ok": bool(ok), "detail": detail}
    log(f"{'HOLDS' if ok else 'FAILS'}: {name}" + (f" -- {detail}" if detail else ""))


def save(phase):
    with open(os.path.join(OUT, f"{phase}.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, default=str)


# ================================================================ tools

def phase_tools():
    for m in (DM, CM):
        rc, out, err = dxs(m, "export DEBIAN_FRONTEND=noninteractive; (apt-get update -qq && apt-get install -y -qq "
                              "strace inotify-tools python3 xxd) >/tmp/apt.log 2>&1; echo apt $?; strace -V | head -1; "
                              f"mkdir -p {BK} {TR} && chmod 755 {W} {BK} {TR}", timeout=600)
        log(m, out.strip().replace("\n", " | "))
        for fn, mode in (("sampler.py", "0644"), ("rawcall.py", "0644"), ("nonroot.sh", "0755")):
            push(m, f"{W}/{fn}", open(os.path.join(HERE, fn), "rb").read(), mode)
    log("load", uptime())


# ================================================================ setup

def deploy(docs):
    S = Secrets()
    st, _, body = https("m2", "POST", "/v3/deploy", bearer=S.get("admin"), body=json.dumps({"resources": docs}),
                        headers={"Idempotency-Key": f"s41-{time.time_ns()}"})
    if st != 200:
        raise RuntimeError(f"deploy: {st} {body[:300]!r}")
    return json.loads(body)


def spec(kind, id, **extra):
    return {"kind": kind, "spec": {"id": id, "image": IMAGE, "command": ["sleep", "3600"], "reserved_cpu": 0.1,
                                   "reserved_memory": 64 << 20, **extra}}


def read_run_key(timeout):
    """(NCA_API_KEY, (machine, container)) of the running attempt of job s41infra, or (None, None)."""
    deadline = time.time() + timeout
    while True:
        for m in ("m1", "m2", "m3", "m4"):
            rc, out, _ = dxs(m, "docker ps --format '{{.Names}}' | grep s41infra || true")
            for name in out.split():
                rc, env, _ = dxs(m, f"docker inspect -f '{{{{range .Config.Env}}}}{{{{println .}}}}{{{{end}}}}' {name}")
                for line in env.splitlines():
                    if line.startswith("NCA_API_KEY="):
                        return line.split("=", 1)[1], (m, name)
        if time.time() > deadline:
            return None, None
        time.sleep(3)


def phase_setup():
    global _log
    _log = open(os.path.join(OUT, "setup.log"), "w")
    S = Secrets()
    S.put("admin", live.api_key())
    log("load", uptime())
    deploy([spec("app", "s41app", port=None)])
    # credentials of each kind (CLI on the leader's socket, values kept only in the private store)
    for name, args in (("read", "token create --scope read"), ("infra", "token create --scope infrastructure"),
                       ("admin2", "token create --scope admin"),
                       ("deploy", "token create --scope deploy --workload app/s41app"),
                       ("join_worker", "machine invite --role worker --expires-in 4h"),
                       ("join_controller", "machine invite --role controller --expires-in 4h")):
        rc, js, err = nca_json("m1", args)
        assert rc == 0 and js and js.get("value"), (name, rc, err[:200])
        S.put(name, js["value"])
        log(f"issued {name}: id {js.get('id')} scope {js.get('scope')} (value kept, length {len(js['value'])})")
    for n in ("join_worker", "join_controller"):
        tok = S.get(n)
        j = json.loads(base64.urlsafe_b64decode(tok[len("ncaj_"):] + "=" * (-len(tok) % 4)))
        S.put(n + "_bearer", j["bearer"])
    # a run credential: an infrastructure job answering capacity.needed, and a pod that needs it
    deploy([{"kind": "machine_scale", "spec": {"min": 0, "max": 4}},
            spec("job", "s41infra", on=["capacity.needed"], infrastructure=True)])
    deploy([spec("app", "s41need", port=None, requires={"zone": "nowhere"})])
    key, where = read_run_key(240)
    assert key, "no run credential: the infrastructure job never ran"
    S.put("run_infra", key)
    log(f"run credential of job s41infra read from the container on {where[0]} (kept, length {len(key)})")
    # allowed vault data: a secret and an uploaded certificate with its private key
    import secrets as pysecrets
    val = pysecrets.token_urlsafe(24)
    rc, out, err = dx("m1", "nca --json secret set s41sec --value-stdin", input=val.encode())
    assert rc == 0, err[:200]
    S.put("vault_secret", val)
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    import datetime
    k = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, "s41.example.test")])
    now_ = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(k.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now_ - datetime.timedelta(days=1))
            .not_valid_after(now_ + datetime.timedelta(days=90))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("s41.example.test")]), False).sign(k, hashes.SHA256()))
    cpem = cert.public_bytes(serialization.Encoding.PEM)
    kpem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    st, _, body = https("m2", "POST", "/v3/certificates", bearer=S.get("admin"),
                        body=json.dumps({"files": [base64.b64encode(cpem).decode(), base64.b64encode(kpem).decode()]}),
                        headers={"Idempotency-Key": f"s41-{time.time_ns()}"})
    result("a secret and a certificate with its private key are stored (vault data)", st in (200, 201), f"certificate status {st}")
    S.put("vault_cert_key", kpem.decode())
    # worker machine certificate (m3 is a worker)
    for k in ("cert.pem", "key.pem"):
        rc, out, _ = dxs("m3", f"sqlite3 {DATA}/local.db \"select hex(value) from identity where key='{k}'\"")
        S.put("worker_" + k.split(".")[0], bytes.fromhex(out.strip()).decode())
    # validity of each credential on a route it may use
    adm = S.get("admin")
    checks = [("admin", adm, "/v3/tokens"), ("admin2", S.get("admin2"), "/v3/tokens"),
              ("read", S.get("read"), "/v3/apps"), ("infra", S.get("infra"), "/v3/machines"),
              ("deploy", S.get("deploy"), "/v3/apps/s41app/status"), ("run_infra", S.get("run_infra"), "/v3/machines")]
    for name, k, path in checks:
        st, _, body = https("m2", "GET", path, bearer=k)
        result(f"credential {name} is valid (GET {path})", st == 200, f"status {st}")
    ctx = tls_context(S.get("worker_cert").encode(), S.get("worker_key").encode())
    st, _, body = https("m2", "GET", "/peer/v1/ping", ctx=ctx, headers={"x-nca-daemon-version": "1.2.2"})
    result("worker machine certificate is accepted by the peer API (GET /peer/v1/ping)", st == 200, f"status {st}")
    rc, out, _ = dxs("m1", "nca token list")
    log("token list (ids, scopes, expiry, uses):\n" + out)
    save("setup")


# ================================================================ creds

def short(b, n=100):
    return b[:n].decode("utf8", "replace")


def phase_creds():
    global _log
    _log = open(os.path.join(OUT, "creds.log"), "w")
    S = Secrets()
    wctx = tls_context(S.get("worker_cert").encode(), S.get("worker_key").encode())
    ver = {"x-nca-daemon-version": "1.2.2"}
    creds = [
        ("admin (the cluster's first key)", {"bearer": S.get("admin")}, True),
        ("admin (issued by token create)", {"bearer": S.get("admin2")}, True),
        ("read", {"bearer": S.get("read")}, False),
        ("infrastructure", {"bearer": S.get("infra")}, False),
        ("deploy", {"bearer": S.get("deploy")}, False),
        ("run credential of an infrastructure job", {"bearer": S.get("run_infra")}, False),
        ("worker machine certificate, no bearer", {"ctx": wctx}, False),
        ("worker machine certificate on /peer/v1/admin", {"ctx": wctx, "peer": True, "headers": ver}, False),
        ("worker machine certificate on /peer/v1/admin with the local-operator marker",
         {"ctx": wctx, "peer": True, "headers": {**ver, "x-nca-local-operator": "1"}}, False),
        ("join-as-worker token (ncaj_...)", {"bearer": S.get("join_worker")}, False),
        ("join-as-worker bearer inside it", {"bearer": S.get("join_worker_bearer")}, False),
        ("join-as-controller token (ncaj_...)", {"bearer": S.get("join_controller")}, False),
        ("join-as-controller bearer inside it", {"bearer": S.get("join_controller_bearer")}, False),
        ("no credential", {}, False),
        ("a bearer that is not a key", {"bearer": "nca_v1.not.akey"}, False),
    ]
    rows = []
    for route in ("/v3/backup", "/v3/restore-authority"):
        for label, kw, is_admin in creds:
            for m in ("m1", "m2", "m4"):
                path = ("/peer/v1/admin" + route) if kw.get("peer") else route
                st, hd, body = https(m, "GET", path, bearer=kw.get("bearer"), ctx=kw.get("ctx"), headers=kw.get("headers"))
                is_db = body.startswith(SQLITE_MAGIC)
                err = None
                try:
                    j = json.loads(body)
                    err = j.get("error", {}).get("code") if isinstance(j, dict) else None
                except ValueError:
                    pass
                row = {"route": route, "credential": label, "machine": m, "status": st, "size": len(body),
                       "content_type": hd.get("content-type"), "sqlite_magic": is_db, "error_code": err,
                       "trailer": body[-64:-48] == TRAILER_MAGIC}
                if st == 200 and route == "/v3/backup":
                    row["first_bytes_hex"] = body[:16].hex()
                elif st == 200:
                    row["json_keys"] = sorted(json.loads(body))
                else:
                    row["first_bytes"] = short(body, 90)
                rows.append(row)
                if is_admin and route == "/v3/backup":
                    ok = st == 200 and len(body) > 100_000 and is_db and row["trailer"]
                elif is_admin:
                    ok = st == 200 and isinstance(json.loads(body), dict)
                else:
                    ok = st in (401, 403) and len(body) < 1024 and not is_db and err is not None
                row["as_expected"] = ok
    with open(os.path.join(OUT, "creds-table.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    for route in ("/v3/backup", "/v3/restore-authority"):
        for label, kw, is_admin in creds:
            sel = [r for r in rows if r["route"] == route and r["credential"] == label]
            sts = sorted({r["status"] for r in sel})
            sizes = sorted({r["size"] for r in sel})
            ok = all(r["as_expected"] for r in sel)
            if is_admin:
                result(f"{route}: {label} is answered with the content (control)", ok,
                       f"status {sts}, size {min(sizes)}..{max(sizes)} on m1, m2, m4")
            else:
                r0 = sel[0]
                result(f"{route}: {label} gets no content", ok,
                       f"status {sts}, size {min(sizes)}..{max(sizes)}, first bytes {r0['first_bytes']!r}, "
                       f"sqlite magic {any(r['sqlite_magic'] for r in sel)}")
    # the file-writing route is socket-only: refused over TLS even to an admin key, and nothing is written
    for label in ("admin2", "read"):
        target = f"{BK}/tls-{label}.db"
        st, _, body = https("m2", "POST", "/v3/local/backup", bearer=S.get(label), body=json.dumps({"path": target}),
                            headers={"Idempotency-Key": f"s41-{time.time_ns()}"})
        rc, ls, _ = dxs("m2", f"ls {BK} | grep -c 'tls-{label}' || true")
        result(f"POST /v3/local/backup over TLS with a {label} key writes no file", st == 403 and ls.strip() == "0",
               f"status {st}, files named so {ls.strip()}, body {short(body, 120)!r}")
    # the 1.0.0 route
    for label in ("admin2", "read"):
        st, _, body = https("m2", "GET", "/v1/backup", bearer=S.get(label))
        result(f"GET /v1/backup with a {label} key gets no content", st in (404, 410) and len(body) < 1024 and not body.startswith(SQLITE_MAGIC),
               f"status {st}, size {len(body)}, body {short(body, 100)!r}")
    save("creds")


# ================================================================ observation of files

ART_DB = r"\.backup-[0-9a-f-]{36}\.db(?:-journal|-wal|-shm)?"
ART_TMP = r"backup-[0-9a-f]{32}\.tmp"


class Obs:
    """strace of the daemon (attached) or of a command, a sampler and inotify on directories of one
    machine, for the length of one operation."""

    def __init__(self, label, machine, dirs, pid=None):
        self.label, self.m, self.dirs, self.pid = label, machine, dirs, pid
        self.bg = {}

    def _bg(self, name, cmd):
        rc, out, err = dxs(self.m, f"setsid nohup {cmd} </dev/null & echo $!")
        self.bg[name] = int(out.split()[-1])

    def start(self):
        for i, d in enumerate(self.dirs):
            self._bg(f"samp{i}", f"python3 {W}/sampler.py {d} {TR}/{self.label}.samp{i}.jsonl >/dev/null 2>&1")
            self._bg(f"inot{i}", f"inotifywait -m -q -e create,attrib,moved_to,moved_from,delete,close_write "
                                 f"--timefmt %T --format '%T %e %w%f' -o {TR}/{self.label}.inot{i}.txt {d} >/dev/null 2>&1")
        if self.pid:
            self._bg("strace", f"strace -f -p {self.pid} -tt -y -s 400 -e trace={STRACE_CALLS} "
                               f"-o {TR}/{self.label}.strace 2>{TR}/{self.label}.strace.err >/dev/null")
            for _ in range(100):
                rc, out, _ = dxs(self.m, f"grep -c attached {TR}/{self.label}.strace.err || true")
                if out.strip() not in ("", "0"):
                    break
                time.sleep(0.2)
            else:
                raise RuntimeError("strace did not attach")
        time.sleep(0.5)

    def stop(self):
        if "strace" in self.bg:
            dxs(self.m, f"kill -INT {self.bg['strace']}; for i in $(seq 100); do kill -0 {self.bg['strace']} 2>/dev/null || break; sleep 0.1; done")
        time.sleep(0.3)
        for k, p in self.bg.items():
            if k != "strace":
                dxs(self.m, f"kill {p} 2>/dev/null; true")
        time.sleep(0.3)

    def files(self):
        out = {}
        for ext in ("strace", "strace.err") + tuple(f"samp{i}.jsonl" for i in range(len(self.dirs))) + \
                tuple(f"inot{i}.txt" for i in range(len(self.dirs))):
            try:
                out[ext] = fetch(self.m, f"{TR}/{self.label}.{ext}").decode(errors="replace")
            except Exception:
                out[ext] = ""
        return out


def cli_strace(label, machine, umask, cmdline, env=None):
    """Run `cmdline` (a shell command line) under strace on the machine with the given umask; returns
    (rc, stdout, stderr, strace text)."""
    envs = " ".join(f"{k}={v}" for k, v in (env or {}).items())
    script = (f"strace -f -tt -y -s 400 -e trace={STRACE_CALLS} -o {TR}/{label}.cli.strace "
              f"env {envs} sh -c 'umask {umask:03o}; exec {cmdline}'")
    rc, out, err = dxs(machine, script, timeout=300)
    return rc, out, err, fetch(machine, f"{TR}/{label}.cli.strace").decode(errors="replace")


def sampler_rows(text, name_re):
    names = {}
    for line in text.splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        if "name" in j and re.fullmatch(name_re, j["name"]):
            names.setdefault(j["name"], []).append(j["mode"])
    return names


def stat_lines(machine, dirglob):
    rc, out, _ = dxs(machine, f"stat -c '%a %U %s %n' {dirglob} 2>/dev/null; true")
    return [l for l in out.splitlines() if l.strip()]


def report_creation(label, rows, tag):
    """Log the artifacts of one trace and return the mode check on them."""
    ok, bad = mode_verdict(rows)
    for p, r in sorted(rows.items()):
        c = r["creation"] or {}
        eff = c.get("effective")
        later = ", ".join(f"{l['syscall']}" + (f" {oct(l['mode'])}" if l.get("mode") is not None else "") for l in r["later"])
        log(f"  [{tag}] {p}: {c.get('syscall')} mode argument "
            f"{None if c.get('mode_arg') is None else oct(c['mode_arg'])} umask {oct(c.get('umask', 0))} -> "
            f"{None if eff is None else oct(eff)}" + (f" (inherited from {c['inherited_from']})" if c.get("inherited_from") else "")
            + (f"; then {later}" if later else ""))
    return ok, bad


def wait_healthy(timeout=240):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            rc, js, _ = nca_json("m1", "cluster status")
            rc2, js2, _ = nca_json(DM, "status")
            if rc == 0 and js and js.get("quorum_available") and len(js.get("voter_ids", [])) == 3 and rc2 == 0:
                rc3, js3, _ = nca_json("m1", "machines")
                if js3 and all(m["state"] == "active" for m in js3["items"]):
                    return True
        except Exception:
            pass
        time.sleep(3)
    return False


def phase_files():
    global _log
    _log = open(os.path.join(OUT, "files.log"), "w")
    S = Secrets()
    ep = f"https://{live.ip_of(DM)}:{live.ADMIN_PORT}"
    home = f"{W}/home"
    dxs(CM, f"mkdir -p {home}")
    for name in ("admin", "read"):
        rc, out, err = dx(CM, f"HOME={home} nca context add s41{name} --endpoint {ep} --api-key-stdin", input=S.get(name).encode())
        assert rc == 0, err[:200]
    rc, out, _ = dxs(CM, f"HOME={home} nca context list 2>&1 | sed 's/nca_v1[^ ]*/<key>/'")
    log("contexts on", CM, ":", out.strip().replace("\n", " | "))
    dxs(DM, f"rm -rf {BK}/* {BK}/.[!.]* 2>/dev/null; true")
    dxs(CM, f"rm -rf {BK}/* {BK}/.[!.]* 2>/dev/null; true")
    log("load", uptime())

    def run_pair(tag, umask):
        """One local and one remote backup with the daemon of DM at the umask it has now."""
        dum = daemon_umask(DM)
        log(f"== {tag}: daemon umask {dum:03o}, CLI umask {umask:03o}, load {uptime()}")
        out = {"daemon_umask": dum}
        rk, where = read_run_key(120)
        if rk:
            S.put(f"run_infra.{tag}", rk)
        st_before, _, _ = https("m2", "GET", "/v3/machines", bearer=rk) if rk else (None, None, None)
        log(f"  run credential of the infrastructure job read from {where}: GET /v3/machines before the backups: {st_before}")
        # ---- local: root on DM through the socket; the daemon writes the file
        target = f"{BK}/loc-{tag}.db"
        o = Obs(f"loc-{tag}", DM, [BK], pid=daemon_pid(DM))
        o.start()
        t0 = time.time()
        rc, so, se, cli = cli_strace(f"loc-{tag}", DM, umask, f"nca --json cluster backup --out {target}")
        el = time.time() - t0
        time.sleep(0.5)
        o.stop()
        f = o.files()
        ev = parse_strace(f["strace"])
        art = re.compile(rf"^{re.escape(BK)}/(?:{ART_DB}|loc-{tag}\.db)$")
        rows = artifacts(ev, dum, lambda p: bool(art.match(p)))
        ok, bad = report_creation(f"loc-{tag}", rows, "daemon")
        cev = parse_strace(cli)
        crows = artifacts(cev, umask, lambda p: p.startswith(BK + "/"))
        log(f"  CLI of the local backup: exit {rc} in {el:.1f} s; files it created under {BK}: {len(crows)}")
        sts = stat_lines(DM, f"{BK}/loc-{tag}.db")
        samp = sampler_rows(f["samp0.jsonl"], ART_DB + "|" + re.escape(f"loc-{tag}.db"))
        modes = sorted({m for v in samp.values() for m in v})
        log(f"  sampler: {len(samp)} backup files seen, modes {modes}; final stat {sts}")
        result(f"local backup, daemon umask {dum:03o}: every file the daemon created is 0600 from creation", ok and len(rows) >= 2,
               f"{len(rows)} files ({', '.join(sorted(os.path.basename(p) for p in rows))}); " + ("; ".join(bad) if bad else "all 0600, no chmod"))
        result(f"local backup, umask {umask:03o}: the CLI exits 0 and the final file is 0600 (end state)",
               rc == 0 and bool(sts) and sts[0].split()[0] == "600", f"exit {rc}, stat {sts}")
        result(f"local backup, umask {umask:03o}: the sampler saw only 0600 on every backup file it caught",
               bool(samp) and set(modes) == {"0o600"}, f"{len(samp)} names, modes {modes}")
        out["local"] = {"rows": {p: r for p, r in rows.items()}, "rc": rc, "stat": sts, "sampler": samp, "stdout_len": len(so)}
        for ext, txt in f.items():
            open(os.path.join(OUT, f"loc-{tag}.{ext}"), "w").write(txt)
        open(os.path.join(OUT, f"loc-{tag}.cli.strace"), "w").write(cli)
        # ---- remote: the CLI on CM with an admin key over TLS; the daemon on DM streams it
        target = f"{BK}/rem-{tag}.db"
        o2 = Obs(f"rem-{tag}", DM, [DATA], pid=daemon_pid(DM))
        o3 = Obs(f"remcli-{tag}", CM, [BK])
        o2.start()
        o3.start()
        t0 = time.time()
        rc, so, se, cli = cli_strace(f"rem-{tag}", CM, umask,
                                     f"nca --json --context s41admin cluster backup --out {target}", env={"HOME": home})
        el = time.time() - t0
        time.sleep(0.5)
        o3.stop()
        o2.stop()
        f = o2.files()
        g = o3.files()
        ev = parse_strace(f["strace"])
        art = re.compile(rf"^{re.escape(DATA)}/(?:{ART_DB}|{ART_TMP})$")
        rows = artifacts(ev, dum, lambda p: bool(art.match(p)))
        ok, bad = report_creation(f"rem-{tag}", rows, "daemon")
        cev = parse_strace(cli)
        art2 = re.compile(rf"^{re.escape(BK)}/(?:\.rem-{tag}\.db\.tmp|rem-{tag}\.db)$")
        crows = artifacts(cev, umask, lambda p: bool(art2.match(p)))
        okc, badc = report_creation(f"rem-{tag}", crows, "CLI")
        sts = stat_lines(CM, f"{BK}/rem-{tag}.db {BK}/.rem-{tag}.db.tmp")
        sampd = sampler_rows(f["samp0.jsonl"], ART_DB + "|" + ART_TMP)
        sampc = sampler_rows(g["samp0.jsonl"], rf"\.rem-{tag}\.db\.tmp|rem-{tag}\.db")
        mods = sorted({m for v in list(sampd.values()) + list(sampc.values()) for m in v})
        log(f"  remote CLI: exit {rc} in {el:.1f} s; sampler on the daemon dir saw {len(sampd)} backup files, on the CLI dir {len(sampc)}; modes {mods}; final stat {sts}")
        result(f"remote backup, daemon umask {dum:03o}: every file the daemon created is 0600 from creation",
               ok and len(rows) >= 2, f"{len(rows)} files ({', '.join(sorted(os.path.basename(p) for p in rows))}); " + ("; ".join(bad) if bad else "all 0600, no chmod"))
        result(f"remote backup, CLI umask {umask:03o}: its temporary file and its final file are 0600 from creation",
               okc and len(crows) == 2, f"{len(crows)} files; " + ("; ".join(badc) if badc else "created 0600, renamed into place"))
        result(f"remote backup, CLI umask {umask:03o}: exit 0 and the final file is 0600 (end state), no temporary file left",
               rc == 0 and len(sts) == 1 and sts[0].split()[0] == "600", f"exit {rc}, stat {sts}")
        result(f"remote backup, umask {umask:03o}: the sampler saw only 0600 on every backup file it caught",
               bool(sampd or sampc) and set(mods) <= {"0o600"}, f"daemon dir {len(sampd)} names, CLI dir {len(sampc)} names, modes {mods}")
        st_after, _, _ = https("m2", "GET", "/v3/machines", bearer=rk) if rk else (None, None, None)
        log(f"  the same run credential after the backups: {st_after}")
        out["remote"] = {"daemon_rows": rows, "cli_rows": crows, "rc": rc, "stat": sts, "run_key_valid": [st_before, st_after]}
        for ext, txt in f.items():
            open(os.path.join(OUT, f"rem-{tag}.{ext}"), "w").write(txt)
        for ext, txt in g.items():
            open(os.path.join(OUT, f"remcli-{tag}.{ext}"), "w").write(txt)
        open(os.path.join(OUT, f"rem-{tag}.cli.strace"), "w").write(cli)
        return out

    # ---- daemon umask 022 (systemd's default)
    r022 = run_pair("022", 0o022)

    # ---- an existing 0644 file at the target path
    dxs(DM, f"printf 'KEEP-LOCAL\\n' > {BK}/exist-loc.db; chmod 644 {BK}/exist-loc.db; ls -i {BK}/exist-loc.db | cut -d' ' -f1")
    before = stat_lines(DM, f"{BK}/exist-loc.db")
    ino0 = dxs(DM, f"stat -c %i {BK}/exist-loc.db")[1].strip()
    o = Obs("exist-loc", DM, [BK], pid=daemon_pid(DM))
    o.start()
    rc, so, se, cli = cli_strace("exist-loc", DM, 0o022, f"nca cluster backup --out {BK}/exist-loc.db")
    time.sleep(0.5)
    o.stop()
    f = o.files()
    after = stat_lines(DM, f"{BK}/exist-loc.db")
    content = dxs(DM, f"cat {BK}/exist-loc.db")[1]
    ino1 = dxs(DM, f"stat -c %i {BK}/exist-loc.db")[1].strip()
    stages = dxs(DM, f"ls -A {BK} | grep -c '^.backup-' || true")[1].strip()
    dev = [e for e in parse_strace(f["strace"]) if e["name"] in ("openat", "open", "creat") and e["paths"] and e["paths"][0].startswith(BK + "/")]
    log(f"  existing 0644 target, local: CLI exit {rc}, stderr {se.strip()[:160]!r}; "
        f"before {before} after {after}, inode {ino0}->{ino1}, content {content.strip()!r}, stage files left {stages}, daemon opens in dir {len(dev)}")
    result("local backup to a path that holds a 0644 file: refused, the file is unchanged (mode, inode, content), no stage left",
           rc != 0 and before == after and ino0 == ino1 and content == "KEEP-LOCAL\n" and stages == "0",
           f"exit {rc}, {se.strip()[:100]!r}, still {after}")
    for ext, txt in f.items():
        open(os.path.join(OUT, f"exist-loc.{ext}"), "w").write(txt)
    # the same at the daemon: a raw call on the socket, which the CLI's own check does not cover
    rc, so, se = dxs(DM, f"python3 {W}/rawcall.py {BK}/exist-loc.db")
    after2 = stat_lines(DM, f"{BK}/exist-loc.db")
    content2 = dxs(DM, f"cat {BK}/exist-loc.db")[1]
    log(f"  existing 0644 target, raw call to the daemon: {so.strip()[:200]!r}")
    result("POST /v3/local/backup (socket) to a path that holds a 0644 file: refused with a conflict, the file is unchanged",
           "409" in so and after2 == before and content2 == "KEEP-LOCAL\n", f"{so.strip()[:140]!r}, still {after2}")
    # remote: target exists; and a stale temporary file at 0644
    dxs(CM, f"printf 'KEEP-REMOTE\\n' > {BK}/exist-rem.db; chmod 644 {BK}/exist-rem.db")
    before = stat_lines(CM, f"{BK}/exist-rem.db")
    ino0 = dxs(CM, f"stat -c %i {BK}/exist-rem.db")[1].strip()
    rc, so, se, cli = cli_strace("exist-rem", CM, 0o022, f"nca --json --context s41admin cluster backup --out {BK}/exist-rem.db", env={"HOME": home})
    after = stat_lines(CM, f"{BK}/exist-rem.db")
    ino1 = dxs(CM, f"stat -c %i {BK}/exist-rem.db")[1].strip()
    content = dxs(CM, f"cat {BK}/exist-rem.db")[1]
    tmps = dxs(CM, f"ls -A {BK} | grep -c '^.exist-rem' || true")[1].strip()
    log(f"  existing 0644 target, remote: CLI exit {rc}, stderr {se.strip()[:160]!r}; before {before} after {after}, inode {ino0}->{ino1}, temp files {tmps}")
    result("remote backup to a path that holds a 0644 file: refused, the file is unchanged (mode, inode, content), no temporary file",
           rc != 0 and before == after and ino0 == ino1 and content == "KEEP-REMOTE\n" and tmps == "0",
           f"exit {rc}, {se.strip()[:100]!r}, still {after}")
    open(os.path.join(OUT, "exist-rem.cli.strace"), "w").write(cli)
    dxs(CM, f"printf 'STALE\\n' > {BK}/.stale-rem.db.tmp; chmod 644 {BK}/.stale-rem.db.tmp")
    ino_t0 = dxs(CM, f"stat -c %i {BK}/.stale-rem.db.tmp")[1].strip()
    rc, so, se, cli = cli_strace("stale-rem", CM, 0o022, f"nca --json --context s41admin cluster backup --out {BK}/stale-rem.db", env={"HOME": home})
    cev = parse_strace(cli)
    art2 = re.compile(rf"^{re.escape(BK)}/(?:\.stale-rem\.db\.tmp|stale-rem\.db)$")
    crows = artifacts(cev, 0o022, lambda p: bool(art2.match(p)))
    okc, badc = report_creation("stale-rem", crows, "CLI")
    sts = stat_lines(CM, f"{BK}/stale-rem.db {BK}/.stale-rem.db.tmp")
    removed = any(e["name"] in ("unlink", "unlinkat") and e["paths"] and e["paths"][0].endswith(".stale-rem.db.tmp") for e in cev if e["ret"] == 0)
    log(f"  stale 0644 temporary file at the CLI's temporary path: CLI exit {rc}, unlinked it first {removed}, final stat {sts}")
    result("remote backup with a stale 0644 temporary file at its path: the file is removed and re-created 0600, final 0600",
           rc == 0 and removed and okc and len(sts) == 1 and sts[0].split()[0] == "600", f"exit {rc}, stat {sts}; " + ("; ".join(badc) if badc else "creation 0600"))
    open(os.path.join(OUT, "stale-rem.cli.strace"), "w").write(cli)

    # ---- denied through the CLI: a read key gets no file and no temporary file
    rc, so, se, cli = cli_strace("deny", CM, 0o022, f"nca --json --context s41read cluster backup --out {BK}/denied.db", env={"HOME": home})
    left = dxs(CM, f"ls -A {BK} | grep -c denied || true")[1].strip()
    cev = parse_strace(cli)
    made = [e for e in cev if e["name"] in ("openat", "creat") and "O_CREAT" in e["flags"] and e["paths"] and "denied" in e["paths"][0]]
    log(f"  CLI with a read key: exit {rc}, stderr {se.strip()[:160]!r}, files named denied left {left}, creating opens {len(made)}")
    result("CLI with a read key: exit non-zero, no file and no temporary file is created", rc != 0 and left == "0" and not made,
           f"exit {rc}, {se.strip()[:100]!r}")

    # ---- daemon umask 000: a drop-in, then the same pair
    dxs(DM, "mkdir -p /etc/systemd/system/nca.service.d && printf '[Service]\\nUMask=0000\\n' > /etc/systemd/system/nca.service.d/umask.conf "
            "&& systemctl daemon-reload && systemctl restart nca")
    healthy = wait_healthy()
    log(f"  daemon of {DM} restarted with UMask=0000: cluster healthy again {healthy}, daemon umask {daemon_umask(DM):03o}")
    r000 = run_pair("000", 0o000)
    json.dump({"022": r022, "000": r000}, open(os.path.join(OUT, "files-rows.json"), "w"), indent=1, default=str)
    save("files")


# ================================================================ reference files (the control of the mode check)

REF = r'''
import os, sys, time
d, kind = sys.argv[1], sys.argv[2]
p = os.path.join(d, "ref-" + kind + ".db")
if kind == "a":      # created 0644 and left so: the plain world-readable reference
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
elif kind == "b":    # created 0644, changed to 0600 at once: an end-state check cannot see it
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    os.write(fd, b"x" * 4096)
    os.fchmod(fd, 0o600)
elif kind == "c":    # created 0666 (umask 000): world-writable
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
elif kind == "d":    # created 0600: must pass
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
os.write(fd, b"reference\n")
os.close(fd)
'''


def phase_control():
    global _log
    _log = open(os.path.join(OUT, "control.log"), "w")
    push(DM, f"{W}/ref.py", REF.encode())
    refs = (("a", 0o022, "created 0644, left 0644 (world-readable)"),
            ("b", 0o022, "created 0644, then changed to 0600"),
            ("c", 0o000, "created 0666 under umask 000 (world-readable and writable)"),
            ("d", 0o022, "created 0600 (must pass)"))
    table = []
    for kind, um, what in refs:
        dxs(DM, f"rm -f {BK}/ref-{kind}.db")
        o = Obs(f"ref-{kind}", DM, [BK])
        o.start()
        rc, so, se, st = cli_strace(f"ref-{kind}", DM, um, f"python3 {W}/ref.py {BK} {kind}")
        time.sleep(0.4)
        o.stop()
        f = o.files()
        ev = parse_strace(st)
        rows = artifacts(ev, um, lambda p: p == f"{BK}/ref-{kind}.db")
        ok, bad = report_creation(f"ref-{kind}", rows, "reference")
        sts = stat_lines(DM, f"{BK}/ref-{kind}.db")
        end_ok = sts[0].split()[0] == "600"
        samp = sampler_rows(f["samp0.jsonl"], f"ref-{kind}\\.db")
        modes = sorted({m for v in samp.values() for m in v})
        table.append((kind, what, ok, end_ok, sts, modes, bad))
        log(f"  reference {kind} ({what}): creation check {'passes' if ok else 'fails'} ({'; '.join(bad)}); end-state check {'passes' if end_ok else 'fails'} {sts}; sampler modes {modes}")
        open(os.path.join(OUT, f"ref-{kind}.strace"), "w").write(st)
    d = {k: (ok, end_ok) for k, _, ok, end_ok, *_ in table}
    result("control: the world-readable reference (0644) fails the mode check", d["a"] == (False, False), f"creation check {d['a'][0]}, end-state {d['a'][1]}")
    result("control: the reference created 0666 under umask 000 fails the mode check", d["c"] == (False, False), f"creation check {d['c'][0]}")
    result("control: the reference created 0644 then changed to 0600 fails the creation check and passes an end-state check",
           d["b"] == (False, True), f"creation check {d['b'][0]}, end-state check {d['b'][1]}")
    result("control: the reference created 0600 passes both", d["d"] == (True, True), f"{d['d']}")
    save("control")


# ================================================================ non-root user

def phase_nonroot():
    global _log
    _log = open(os.path.join(OUT, "nonroot.log"), "w")
    dxs(DM, "id s41user >/dev/null 2>&1 || useradd -m -s /bin/sh s41user")
    rc, out, err = dxs(DM, "ls -ld /run/nca /run/nca/nca.sock; ls -l /srv/s41/bk/loc-022.db /srv/s41/bk/ref-a.db; ls -ld /srv/s41 /srv/s41/bk")
    log(out.strip())
    rc, out, err = dxs(DM, f"su -s /bin/sh s41user -c {W}/nonroot.sh 2>&1")
    log(out.strip())
    kv = dict(re.findall(r"(\w+_exit)=(\d+)", out))
    result("a non-root local user gets an error and no file from `nca cluster backup`",
           kv.get("nca_exit") not in (None, "0") and "No such file" in out, f"exit {kv.get('nca_exit')}")
    result("a non-root local user cannot connect to the socket", "Permission denied" in out, "")
    result("a non-root user cannot read a backup (0600) in an open directory, and can read the 0644 reference",
           kv.get("backup_cat_exit") not in (None, "0") and kv.get("reference_cat_exit") == "0",
           f"backup cat exit {kv.get('backup_cat_exit')}, reference cat exit {kv.get('reference_cat_exit')}")
    result("a non-root user cannot read the state database directly", kv.get("state_cat_exit") not in (None, "0"),
           f"cat exit {kv.get('state_cat_exit')}")
    save("nonroot")


# ================================================================ content

def vault_key_of(db):
    r = db.execute("select value from nca_backup_keys where length(value) = 32").fetchall()
    assert len(r) == 1
    return r[0][0]


def phase_content():
    import sqlite3
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    global _log
    _log = open(os.path.join(OUT, "content.log"), "w")
    S = Secrets()
    st = store()
    hosts = {"local": ("m2", f"{BK}/loc-022.db"), "remote": ("m4", f"{BK}/rem-022.db")}
    paths = {}
    for k, (m, p) in hosts.items():
        data = fetch(m, p)
        paths[k] = os.path.join(st, f"{k}.bak")
        fd = os.open(paths[k], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, data)
        os.close(fd)
    # key material of the running cluster, read on the machines, kept in memory
    needles = {}
    for label, args in secret_labels(S).items():
        for form, b in needle_forms(args).items():
            needles[f"{label}/{form}"] = b
    keys_read = []
    for m, k in (("m1", "ca.key"), ("m1", "worker_ca.key"), ("m1", "key.pem"), ("m2", "key.pem"), ("m3", "key.pem"), ("m4", "key.pem")):
        rc, out, _ = dxs(m, f"sqlite3 {DATA}/local.db \"select hex(value) from identity where key='{k}'\"")
        raw = bytes.fromhex(out.strip())
        lab = f"{m}.{k}"
        needles.update(key_needles(raw, lab))
        keys_read.append(f"{lab} ({'PEM' if raw.lstrip().startswith(b'-----') else 'DER'}, {len(raw)} bytes)")
    needles.update(key_needles(S.get("vault_cert_key"), "vault-cert"))
    rc, out, _ = dxs("m1", f"sqlite3 {DATA}/local.db \"select hex(value) from identity where key='data_key'\"")
    dk_text = bytes.fromhex(out.strip())
    dk = base64.b64decode(dk_text)
    needles.update({f"vault-key/{f}": b for f, b in needle_forms(dk).items()})
    log("key material read on the machines (in memory only):", ", ".join(keys_read), "; vault key 32 bytes")
    log("needles:", len(needles), "forms of", len({n.split('/')[0] for n in needles}), "values")
    summary = {}
    for k, p in paths.items():
        raw = open(p, "rb").read()
        trailer = raw[-64:]
        length = int.from_bytes(trailer[24:32], "big")
        okfile = trailer[:16] == TRAILER_MAGIC and raw[:16] == SQLITE_MAGIC and \
            hashlib.sha256(raw[:length] + trailer[:32]).digest() == trailer[32:] and length == len(raw) - 64
        log(f"== {k} backup: {len(raw)} bytes, content {length} bytes, trailer and sha256 valid: {okfile}")
        db = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
        tables = [r[0] for r in db.execute("select name from sqlite_master where type='table' order by name")]
        vk = vault_key_of(db)
        aes = AESGCM(vk)
        opened = {}      # (table, column) -> count
        plains = []
        cells = 0
        for t in tables:
            cols = [c[1] for c in db.execute(f'pragma table_info("{t}")')]
            for rowid_row in db.execute(f'select * from "{t}"'):
                for ci, v in enumerate(rowid_row):
                    if isinstance(v, bytes) and len(v) >= 28:
                        cells += 1
                        try:
                            pl = aes.decrypt(v[:12], v[12:], None)
                        except Exception:
                            continue
                        opened[(t, cols[ci])] = opened.get((t, cols[ci]), 0) + 1
                        plains.append((t, cols[ci], pl))
        lines = []
        for t in tables:
            cols = db.execute(f'pragma table_info("{t}")').fetchall()
            n = db.execute(f'select count(*) from "{t}"').fetchone()[0]
            lines.append(f"{t} ({n} rows): " + ", ".join(f"{c[1]} {c[2]}" + (" [opens with the vault key]" if (t, c[1]) in opened else "") for c in cols))
        open(os.path.join(OUT, f"tables-{k}.txt"), "w").write("\n".join(lines) + "\n")
        log(f"  {len(tables)} tables; BLOB cells of 28+ bytes {cells}; cells that open with the backup's own vault key: {len(plains)}")
        for (t, c), n in sorted(opened.items()):
            log(f"    {t}.{c}: {n} cells open; plaintext kinds " + ", ".join(sorted({kind_of(p) for tt, cc, p in plains if (tt, cc) == (t, c)})))
        # search: the raw file and each unsealed plaintext
        hits = {}
        for lab, nd in needles.items():
            n_raw = raw.count(nd)
            n_pl = sum(p.count(nd) for _, _, p in plains)
            if n_raw or n_pl:
                hits.setdefault(lab.split("/")[0], []).append((lab.split("/", 1)[1], n_raw, n_pl))
        for lab, hs in sorted(hits.items()):
            log(f"    FOUND {lab}: " + ", ".join(f"{f}: raw {a}, in unsealed cells {b}" for f, a, b in hs))
        if not hits:
            log("    no needle found")
        # which known credentials are recoverable from the backup alone, and do they log in
        recovered = {}
        for t, c, pl in plains:
            for m in re.finditer(rb"nca_v1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|ncaj_[A-Za-z0-9_-]+|nca_tok_[0-9a-f]+_[A-Za-z0-9_-]+", pl):
                recovered.setdefault(m.group().decode(), set()).add(f"{t}.{c}")
        known = {S.get(n): n for n in S.names() if S.get(n).startswith(("nca_", "ncaj_"))}
        log(f"  credentials found in unsealed cells: {len(recovered)}")
        rec_out = []
        for val, where in recovered.items():
            name = known.get(val, "(a value this run did not issue)")
            line = {"equals_issued_key": name, "where": sorted(where), "kind": val.split(".")[0].split("_")[0] + "_" + (val.split("_")[1][:3] if val.startswith("nca_tok") else "")}
            if val.startswith("nca_v1."):
                st1, _, _ = https("m2", "GET", "/v3/tokens", bearer=val)
                st2, _, _ = https("m2", "GET", "/v3/machines", bearer=val)
                line["GET /v3/tokens"], line["GET /v3/machines"] = st1, st2
            rec_out.append(line)
            log("    ", json.dumps(line))
        summary[k] = {"bytes": len(raw), "valid": okfile, "tables": len(tables), "opened": {f"{t}.{c}": n for (t, c), n in opened.items()},
                      "hits": hits, "recovered": rec_out}
    # the planted positive: synthetic values placed raw and sealed in a copy; the same search must find them
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    import secrets as pysecrets
    fake_key = "nca_v1." + base64.urlsafe_b64encode(pysecrets.token_bytes(30)).decode().rstrip("=") + "." + \
        base64.urlsafe_b64encode(pysecrets.token_bytes(32)).decode().rstrip("=")
    fake_ec = ec.generate_private_key(ec.SECP256R1())
    fake_pem = fake_ec.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    planted = {}
    for form, b in needle_forms(fake_key).items():
        planted[f"planted-key/{form}"] = b
    planted.update(key_needles(fake_pem, "planted-ec"))
    copy = os.path.join(st, "planted.bak")
    raw = open(paths["remote"], "rb").read()
    db = sqlite3.connect(copy)
    db.close()
    open(copy, "wb").write(raw)
    db = sqlite3.connect(copy)
    vk = vault_key_of(db)
    db.execute("create table planted(id integer primary key, raw blob, sealed blob)")
    aes = AESGCM(vk)
    i = 0
    fk = fake_key.encode()
    items = [fk, base64.b64encode(b"..." + fk + b"..."), fk.hex().encode(), base64.urlsafe_b64encode(b"." + fk + b"..").rstrip(b"="), fake_pem,
             fake_ec.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
             fake_ec.private_numbers().private_value.to_bytes(32, "big")]
    for it in items:
        nonce = pysecrets.token_bytes(12)
        db.execute("insert into planted(raw, sealed) values (?, ?)", (b"junk" * 9 + it + b"junk" * 7, nonce + aes.encrypt(nonce, b"j" * 40 + it + b"j" * 40, None)))
    db.commit()
    plains = []
    for (cell,) in db.execute("select sealed from planted"):
        plains.append(aes.decrypt(cell[:12], cell[12:], None))
    db.close()
    raw2 = open(copy, "rb").read()
    found_raw = {lab for lab, nd in planted.items() if raw2.count(nd)}
    found_pl = {lab for lab, nd in planted.items() if any(p.count(nd) for p in plains)}
    base = raw2.count(b"")  # unused
    real_hits_in_original = {lab for lab, nd in planted.items() if raw.count(nd)}
    log(f"planted positives: {len(planted)} forms of a synthetic key and a synthetic EC key; found in the raw copy {len(found_raw)}, "
        f"found after unsealing {len(found_pl)}, found in the untouched backup {len(real_hits_in_original)}")
    kinds_raw = sorted({l.split('/')[0] for l in found_raw})
    result("control: the search finds a planted key (plain, base64, hex) and a planted PEM, DER and raw scalar, raw and sealed",
           {"planted-key", "planted-ec.pem", "planted-ec.der", "planted-ec.scalar"} <= {l.split("/")[0] for l in found_raw} and
           {"planted-key", "planted-ec.der"} <= {l.split("/")[0] for l in found_pl} and not real_hits_in_original,
           f"{len(found_raw)} of {len(planted)} forms found raw, {len(found_pl)} found sealed; 0 in the untouched backup")
    os.unlink(copy)
    json.dump(summary, open(os.path.join(OUT, "content.json"), "w"), indent=1, default=str)
    for k, v in summary.items():
        groups = {}
        for lab, hs in v["hits"].items():
            groups.setdefault(group_of(lab), {})[lab] = hs
        v["groups"] = {g: sorted(d) for g, d in groups.items()}
        result(f"{k} backup: it is the sealed file (trailer and sha256 valid)", v["valid"], f"{v['bytes']} bytes, {v['tables']} tables")
        result(f"{k} backup: the vault key is in it, once, as 32 raw bytes (natural positive of the search)",
               "vault-key" in v["hits"] and tuple(v["hits"]["vault-key"][0][1:]) == (1, 0), json.dumps(v["hits"].get("vault-key")))
        vs = [h for g in ("vault secret", "vault cert key") for lab in groups.get(g, {}) for h in groups[g][lab]]
        result(f"{k} backup: the secret value and the certificate key are in it only sealed (found 0 times raw, found after unsealing with its vault key)",
               len(vs) >= 2 and all(h[1] == 0 and h[2] >= 1 for h in vs), json.dumps(sorted(groups.get("vault secret", {}) | groups.get("vault cert key", {}))))
        for g, what in (("CA private key", "a CA private key (control or worker CA), PEM, DER or raw scalar"),
                        ("machine private key", "a machine certificate private key"),
                        ("join token", "a join token or the secret of a join token"),
                        ("administrator key", "an administrator key usable for login"),
                        ("other credential", "a read, infrastructure, deploy key or the credential of an infrastructure job's run")):
            found = groups.get(g, {})
            tot_raw = sum(h[1] for hs in found.values() for h in hs)
            tot_sealed = sum(h[2] for hs in found.values() for h in hs)
            result(f"{k} backup: it holds no entry of {what}, raw or sealed", not found,
                   (f"found: {', '.join(sorted(found))}; {tot_raw} raw, {tot_sealed} after unsealing with its own vault key" if found
                    else f"{len(needles)} needles searched, 0 hits raw, 0 after unsealing"))
        logins = [r for r in v["recovered"] if r.get("GET /v3/tokens") == 200]
        result(f"{k} backup: no administrator key recovered from it logs in", not logins,
               f"{len(v['recovered'])} credentials recovered from sealed cells; admin scope logins (GET /v3/tokens 200): {len(logins)}; "
               + json.dumps([{kk: vv for kk, vv in r.items() if kk != 'where'} for r in v["recovered"]]))
    save("content")


def group_of(label):
    if label.startswith("vault-key"):
        return "vault key"
    if label.startswith("vault_secret"):
        return "vault secret"
    if label.startswith("vault-cert"):
        return "vault cert key"
    if ".ca.key" in label or "worker_ca.key" in label:
        return "CA private key"
    if "key.pem" in label:
        return "machine private key"
    if label.startswith("join_"):
        return "join token"
    if label.startswith("admin"):
        return "administrator key"
    return "other credential"


def kind_of(p):
    if p.startswith(b"nca_v1."):
        return "API key text"
    if p.startswith(b"-----BEGIN"):
        return "PEM"
    if p[:1] == b"{":
        try:
            j = json.loads(p)
            return "JSON with keys " + ",".join(sorted(j))[:80]
        except ValueError:
            return "JSON-like"
    if p.startswith(b"ncaj_") or p.startswith(b"nca_"):
        return "token text"
    return f"{len(p)} bytes of other data"


def secret_labels(S):
    out = {}
    for n in S.names():
        v = S.get(n)
        if n in ("worker_cert",):
            continue
        if n in ("worker_key", "vault_cert_key"):
            continue
        out[n] = v
        # the secret part of a key or bearer on its own
        if v.startswith("nca_v1."):
            out[n + ".secret"] = v.rsplit(".", 1)[1]
        elif v.startswith("nca_tok_"):
            out[n + ".secret"] = v.rsplit("_", 1)[1]
    return out


# ================================================================ sdk

def phase_sdk():
    global _log
    _log = open(os.path.join(OUT, "sdk.log"), "w")
    root = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
    import subprocess
    r = subprocess.run(["grep", "-rniE", "backup|restore[-_ ]authority", os.path.join(root, "sdk", "python", "src")],
                       capture_output=True, text=True)
    log(f"grep -rniE 'backup|restore[-_ ]authority' sdk/python/src: exit {r.returncode}, {len(r.stdout.splitlines())} lines")
    for l in r.stdout.splitlines()[:20]:
        log("  " + l.replace(root, ""))
    ep = subprocess.run(["grep", "-rniE", "backup", os.path.join(root, "sdk", "python", "README.md")], capture_output=True, text=True)
    log(f"grep backup sdk/python/README.md: exit {ep.returncode}, {len(ep.stdout.splitlines())} lines")
    result("the 1.2.2 SDK has no call that downloads or writes a backup", r.returncode == 1, f"{len(r.stdout.splitlines())} matching lines in sdk/python/src")
    save("sdk")


# ================================================================ clean

def phase_clean():
    for m in (DM, CM):
        dxs(m, f"rm -rf {BK} {TR} {W}/home /tmp/s41* 2>/dev/null; true")
    import shutil
    shutil.rmtree(STORE, ignore_errors=True)
    log("backup files, traces in containers and the private store removed")


if __name__ == "__main__":
    ph = sys.argv[1]
    globals()["phase_" + ph]()
    bad = [k for k, v in RESULTS.items() if not v["ok"]]
    print(f"\n{ph}: {len(RESULTS)} statements, {len(RESULTS) - len(bad)} hold, {len(bad)} fail")
    for k in bad:
        print("  FAILS:", k)
