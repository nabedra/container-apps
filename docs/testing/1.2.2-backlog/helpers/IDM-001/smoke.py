#!/usr/bin/env python3
"""IDM-001 (`nca install` run twice changes nothing) on one machine with real systemd: a GitHub-hosted
Ubuntu runner, or a fixture machine container (SMOKE_EXEC="docker exec -i <container>").

    smoke.py [product|control|worker]

EXPECTATIONS, FIXED BEFORE THE RUN (nothing is loosened afterwards)

Machine and cluster items read before and after every install (`snap`):
  F1 config: sha-256, mode, owner:group of /etc/nca/config.json. Equal before and after every install.
     Also read, not required: inode, size, mtime (an install that does not rewrite the file keeps them).
  F2 timer: after the fresh install one timer of config.json is edited (`housekeeping_interval`, +1 s,
     in the file's own duration form); after `nca init` / `nca join` a second one (`resync_interval`, +1 s).
     The edited values are read back from the file after every install and must equal the edit.
  F3 unit: sha-256, mode, owner:group of /etc/systemd/system/nca.service equal; `systemctl list-unit-files
     'nca*'` lists exactly one line, `nca.service`, and the same line before and after; the files named nca*
     under /etc/systemd, /usr/lib/systemd and /run/systemd are the same list before and after; the
     multi-user.target.wants link is the same.
  F4 daemon process: MainPID, process start time (field 22 of /proc/PID/stat, clock ticks since boot),
     InvocationID, NRestarts and ExecMainStartTimestampMonotonic of `systemctl show nca` equal. The unit is
     active (running).
  F5 enrolled machine (after init or join): identity of local.db: cluster_id, machine_id, install_id, block,
     advertise equal; sha-256 of the certificate and key material (cert.pem, key.pem, ca.pem, ca.key, worker_ca.pem,
     worker_ca.key, data_key, worker_secret_cache_key: the keys the machine holds, the same set before and after) equal
     and the SHA-256 fingerprint of the DER of cert.pem equal; every other identity key (leases, rosters, hashes)
     equal except the keys the daemon itself changed in the control window with no install (a lease that the daemon
     renews with time, a key it creates when the first paged read arrives); the TLS certificate the machine presents on port
     7400 equal (fingerprint); every file under /var/lib/nca/tls/ (names, modes, sha-256) equal when the
     directory exists, and its absence is recorded when it does not; every other *.pem/*.crt/*.key file under
     /var/lib/nca is listed and compared.
  F6 containers: all containers of the machine's Docker (`docker ps -a`): full id, name, status, StartedAt,
     Pid, RestartCount equal as sets; none added, none missing. The app has 2 running instances (label
     nca.alloc) before and after. The proxy helper containers are in the same comparison.
  F7 cluster: `nca machines` ids/state/role/address equal and the same count; the `machine` rows of state.db
     (controller) equal; `nca cluster status` cluster_id, voter_ids equal; apps list and the pods of the app
     (id, state, ready, machine) equal.
  F8 events: the complete list of cluster events (`nca events`, id, type, app, machine, timestamp) and the
     machine's own daemon events (`nca events --daemon`) are read before and after. CONTROL: one window of
     the same length W with no install (before the first of the install windows). Rule: the multiset of event
     types added in each install window must be contained in the multiset added in the control window (so
     it must be empty when the control window is empty); the event ids before the window are unchanged.
     W = SMOKE_QUIET seconds (default 90: the daemon's own periodic work is 60 s: resync_interval,
     housekeeping_interval, reschedule_delay).
  F9 exit code of every install is 0; its stdout and stderr are recorded exactly.
Installs: 1 fresh; 2 second (step 2 of the record, before init); init (or join), one app with 2 instances;
3 third (step 3) after a quiet period and a control window; 4 fourth (the same checks); 5 with the daemon
stopped by the operator (`nca stop`): the documents say only that install "writes and starts the systemd
unit", so everything about it is RECORDED and nothing judged except what is listed under F-all below.
F-all for install 5: recorded, not required.
Mode `control`: the build whose install rewrites config.json with defaults: only installs 1 and 2 run; the
control is met when step 2's config checks (F1, F2) FAIL and step 1's checks pass.
Mode `worker`: the machine is a worker of a cluster whose controller is SMOKE_CTRL_EXEC (the same series).

Environment: SMOKE_OUT, SMOKE_EXEC (command prefix of the machine, default none: sudo on this host),
SMOKE_CTRL_EXEC (worker mode), SMOKE_IP / SMOKE_CTRL_IP, SMOKE_IMAGE (default nginx:stable-alpine),
SMOKE_QUIET (W), SMOKE_SETTLE (seconds after the app is ready, default 30).
Nothing secret is stored: `nca init` and `nca machine invite` answers are parsed in memory; the API key is
masked for Actions at once and dropped; every printed line is scrubbed of key-shaped strings.
"""

from __future__ import annotations

import builtins
import collections
import hashlib
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import time
from pathlib import Path

OUT = Path(os.environ.get("SMOKE_OUT") or "/tmp/idm001-smoke-out")
MODE = sys.argv[1] if len(sys.argv) > 1 else "product"
W = int(os.environ.get("SMOKE_QUIET", "90"))
SETTLE = int(os.environ.get("SMOKE_SETTLE", "30"))
IMAGE = os.environ.get("SMOKE_IMAGE", "nginx:stable-alpine")
SECRET = re.compile(r"nca_v1\.[A-Za-z0-9_-]{8,}|nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{8,}")
_replace: list[tuple[str, str]] = []
_print = builtins.print
T0 = time.monotonic()
RESULTS: dict = {"checks": [], "installs": [], "snapshots": {}, "notes": []}


def scrub(text: str) -> str:
    for secret, shown in _replace:
        text = text.replace(secret, shown)
    return SECRET.sub("<redacted>", text)


LOGFILE = None


def safe_print(*args, **kw):
    """Every line is scrubbed, then goes to stdout and to $SMOKE_OUT/smoke.log (the file is written here, not by tee:
    the `::add-mask::` command for Actions must reach stdout only)."""
    kw.setdefault("flush", True)
    lines = [scrub(str(a)) for a in args]
    _print(*lines, **kw)
    if LOGFILE is not None:
        LOGFILE.write(" ".join(lines) + "\n")
        LOGFILE.flush()


builtins.print = safe_print


def load() -> str:
    return open("/proc/loadavg").read().split()[0]


def say(text: str):
    print(f"[{time.monotonic() - T0:7.1f}s load {load()}] {text}")


def check(name: str, ok: bool, required: bool = True, **data) -> bool:
    RESULTS["checks"].append({"name": name, "ok": bool(ok), "required": required, "t": time.time(), **data})
    detail = " ".join(f"{k}={json.dumps(v, default=str)[:400]}" for k, v in data.items())
    print(f"CHECK [{'req' if required else 'info'}] {name}: {'PASS' if ok else 'FAIL'} {detail}".rstrip())
    return bool(ok)


def save():
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "results.json").write_text(scrub(json.dumps(RESULTS, default=str, indent=1)))


class Machine:
    def __init__(self, name: str, exec_prefix: str, ip: str):
        self.name = name
        self.prefix = shlex.split(exec_prefix)
        self.sudo = [] if self.prefix else ["sudo"]
        self.ip = ip

    def run(self, cmd, timeout=120, input=None):
        argv = [*self.prefix, *self.sudo, *cmd]
        r = subprocess.run(argv, input=input, capture_output=True, text=True, errors="replace", timeout=timeout)
        return r.returncode, r.stdout, r.stderr

    def sh(self, script, timeout=120, input=None):
        return self.run(["sh", "-c", script], timeout=timeout, input=input)

    def nca_json(self, *args, timeout=120):
        rc, so, se = self.run(["nca", "--json", *args], timeout=timeout)
        if rc != 0:
            return {"error": (se.strip() or so.strip())[:300], "rc": rc}
        try:
            return json.loads(so) if so.strip() else {}
        except ValueError:
            return {"error": "not json: " + so[:100]}


def sha(b) -> str:
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


PLAIN_KEYS = ("machine_id", "install_id", "cluster_id", "block", "advertise", "data_format")


# --------------------------------------------------------------------------------------- reading

FILES = r"""
for f in /etc/systemd/system/nca.service /etc/nca/config.json; do
  if [ -e "$f" ]; then echo "file $f $(stat -c '%a %U:%G inode=%i size=%s mtime=%.9Y' "$f") sha256=$(sha256sum < "$f" | cut -c1-64)"; else echo "file $f MISSING"; fi
done
echo "wants $(readlink /etc/systemd/system/multi-user.target.wants/nca.service)"
systemctl list-unit-files 'nca*' --no-legend --no-pager | sed 's/^/unitfile /'
echo "enabled $(systemctl is-enabled nca 2>&1)"
find /etc/systemd /usr/lib/systemd /run/systemd -name 'nca*' 2>/dev/null | sort | sed 's/^/found /'
find /etc/nca -printf 'etcnca %p %m %u:%g\n' 2>/dev/null | sort
"""

UNIT = r"""
systemctl show nca -p MainPID -p NRestarts -p ActiveState -p SubState -p InvocationID -p ExecMainStartTimestampMonotonic -p ActiveEnterTimestampMonotonic -p FragmentPath
pid=$(systemctl show nca -p MainPID --value)
if [ -n "$pid" ] && [ "$pid" != 0 ]; then
  echo "starttime_ticks=$(sed 's/.*) //' /proc/$pid/stat | cut -d' ' -f20)"
  echo "exe=$(readlink /proc/$pid/exe)"
  echo "started=$(ps -o lstart= -p $pid 2>/dev/null)"
fi
echo "clk_tck=$(getconf CLK_TCK)"
"""

TLS = r"""
if [ -d /var/lib/nca/tls ]; then
  echo "tlsdir present"
  find /var/lib/nca/tls -printf 'tlsentry %p %y %m %u:%g\n' | sort
  find /var/lib/nca/tls -type f -exec sha256sum {} + | sort -k2 | sed 's/^/tlsfile /'
else
  echo "tlsdir ABSENT"
fi
find /var/lib/nca -maxdepth 4 -type f \( -name '*.pem' -o -name '*.crt' -o -name '*.key' -o -name '*.cert' \) -exec sha256sum {} + 2>/dev/null | sort -k2 | sed 's/^/pemlike /'
find /var/lib/nca -maxdepth 1 -printf 'datadir %f %y %m\n' | sort
"""

DBS = r"""
if [ -f /var/lib/nca/local.db ]; then
  echo '##TABLES'; sqlite3 -cmd '.timeout 5000' -readonly /var/lib/nca/local.db "select name from sqlite_master where type='table' order by 1"
  echo '##IDENT'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/local.db "select key, hex(value) from identity order by 1"
fi
if [ -f /var/lib/nca/state.db ]; then
  echo '##MACHINEROWS'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select id, install_id, state, joined, block from machine order by id"
fi
if [ -f /var/lib/nca/raft.db ]; then
  echo '##RAFT'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/raft.db "select count(*), ifnull(max(idx),0) from log"
fi
echo '##END'
"""

CONTAINERS = r"""
ids=$(docker ps -a -q --no-trunc 2>/dev/null)
[ -z "$ids" ] || docker inspect --format '{{.Id}}|{{.Name}}|{{.State.Status}}|{{.State.StartedAt}}|{{.State.Pid}}|{{.RestartCount}}|{{index .Config.Labels "nca.alloc"}}' $ids | sort
"""


def sections(text):
    out, cur = {}, None
    for line in text.splitlines():
        if line.startswith("##"):
            cur = line[2:]
            out[cur] = []
        elif cur:
            out[cur].append(line)
    return out


def read_files(m: Machine) -> dict:
    rc, so, se = m.sh(FILES)
    d = {"rc": rc, "unitfile": [], "found": [], "etcnca": [], "file": {}}
    for line in so.splitlines():
        if line.startswith("file "):
            _, path, rest = line.split(" ", 2)
            d["file"][path] = rest
        elif line.startswith("unitfile "):
            d["unitfile"].append(line[9:].split())
        elif line.startswith("found "):
            d["found"].append(line[6:])
        elif line.startswith("etcnca "):
            d["etcnca"].append(line[7:])
        elif line.startswith("wants ") or line.startswith("enabled "):
            k, v = line.split(" ", 1)
            d[k] = v
    return d


def read_unit(m: Machine) -> dict:
    rc, so, se = m.sh(UNIT)
    d = {}
    for line in so.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            d[k] = v
    return d


def read_tls(m: Machine) -> dict:
    rc, so, se = m.sh(TLS)
    d = {"tlsdir": [], "tlsentry": [], "tlsfile": [], "pemlike": [], "datadir": []}
    for line in so.splitlines():
        if line.startswith("tlsdir "):
            d["tlsdir"] = line[7:]
        else:
            k, _, v = line.partition(" ")
            if k in d:
                d[k].append(v)
    return d


def der_fingerprint(pem: str):
    try:
        return sha(ssl.PEM_cert_to_DER_cert(pem))
    except Exception as e:  # noqa: BLE001
        return f"error: {type(e).__name__}"


def presented_fingerprint(ip: str):
    try:
        pem = ssl.get_server_certificate((ip, 7400), timeout=10)
        return der_fingerprint(pem)
    except Exception as e:  # noqa: BLE001
        return f"error: {type(e).__name__}: {str(e)[:80]}"


def read_dbs(m: Machine) -> dict:
    rc, so, se = m.sh(DBS)
    sec = sections(so)
    d = {"rc": rc, "tables": [x for x in sec.get("TABLES", []) if x]}
    ident = {}
    for line in sec.get("IDENT", []):
        if "|" in line:
            k, h = line.split("|", 1)
            ident[k] = bytes.fromhex(h)
    idd = {}
    for k, v in ident.items():
        if k in PLAIN_KEYS:
            idd[k] = v.decode(errors="replace")
        else:
            idd[k + "_sha256"] = sha(v)
    if "cert.pem" in ident:
        idd["cert.pem_der_sha256"] = der_fingerprint(ident["cert.pem"].decode(errors="replace"))
    d["identity"] = idd
    d["machine_rows"] = [x for x in sec.get("MACHINEROWS", []) if x]
    d["raft_log"] = [x for x in sec.get("RAFT", []) if x]
    return d


def read_containers(m: Machine) -> list:
    rc, so, se = m.sh(CONTAINERS, timeout=180)
    rows = []
    for line in so.splitlines():
        p = line.split("|")
        if len(p) >= 7:
            rows.append({"id": p[0], "name": p[1].lstrip("/"), "status": p[2], "started_at": p[3], "pid": p[4],
                         "restarts": p[5], "alloc": "" if p[6] == "<no value>" else p[6]})
    return sorted(rows, key=lambda r: r["id"])


def read_events(ctrl: Machine, daemon_of: Machine | None = None) -> dict:
    """Cluster events through the controller; the machine's own daemon events through its own socket."""
    def lst(m, *a):
        d = m.nca_json("events", *a)
        if "error" in d:
            return {"error": d["error"]}
        return [{k: e.get(k) for k in ("id", "type", "app_id", "machine_id", "timestamp")} for e in d.get("items", [])]
    out = {"cluster": lst(ctrl)}
    if daemon_of is not None:
        out["daemon"] = lst(daemon_of, "--daemon")
    return out


def read_cluster(ctrl: Machine, app: str | None) -> dict:
    d = {}
    ms = ctrl.nca_json("machines")
    d["machines"] = ms if "error" in ms else sorted(
        ({k: x.get(k) for k in ("id", "state", "role", "address", "ingress")} for x in ms.get("items", [])),
        key=lambda x: str(x["id"]))
    st = ctrl.nca_json("cluster", "status")
    d["status"] = st if "error" in st else {k: st.get(k) for k in ("id", "name", "voter_ids", "leader_id", "machine_count", "app_count", "pod_count", "revision")}
    if app:
        pods = ctrl.nca_json("app", "pods", app)
        d["pods"] = pods if "error" in pods else sorted(
            ({k: p.get(k) for k in ("id", "state", "ready", "machine_id")} for p in pods.get("items", [])),
            key=lambda x: str(x["id"]))
    return d


def snap(tag: str, m: Machine, ctrl: Machine, app: str | None, enrolled: bool, events: bool = True) -> dict:
    t0 = time.time()
    s = {"tag": tag, "t": t0, "load": load(), "files": read_files(m), "unit": read_unit(m), "tls": read_tls(m),
         "dbs": read_dbs(m), "containers": read_containers(m)}
    if enrolled:
        s["presented"] = presented_fingerprint(m.ip)
        s["cluster"] = read_cluster(ctrl, app)
        if events:
            s["events"] = read_events(ctrl, m)
    RESULTS["snapshots"][tag] = s
    return s


# ------------------------------------------------------------------------------------ comparisons

def file_fields(s: dict, path: str) -> dict:
    """mode, owner, sha256 (required) and inode, size, mtime (reported) of one file line."""
    line = s["files"]["file"].get(path, "MISSING")
    m = re.match(r"(\S+) (\S+) inode=(\S+) size=(\S+) mtime=(\S+) sha256=(\S+)", line)
    if not m:
        return {"line": line}
    return {"mode": m[1], "owner": m[2], "sha256": m[6], "inode": m[3], "size": m[4], "mtime": m[5]}


def timers(s: dict, m: Machine, keys) -> dict:
    rc, so, se = m.run(["cat", "/etc/nca/config.json"])
    try:
        cfg = json.loads(so)
    except ValueError:
        return {"error": "config.json is not JSON"}
    return {k: cfg.get(k) for k in keys}


def types_of(events: list) -> collections.Counter:
    return collections.Counter(e["type"] for e in events) if isinstance(events, list) else collections.Counter()


def new_events(before, after):
    if not isinstance(before, list) or not isinstance(after, list):
        return None
    old = {e["id"] for e in before}
    return [e for e in after if e["id"] not in old]


MATERIAL = {k + "_sha256" for k in ("cert.pem", "key.pem", "ca.pem", "ca.key", "worker_ca.pem", "worker_ca.key", "data_key",
                                    "worker_secret_cache_key")}


def compare(tag: str, b: dict, a: dict, m: Machine, expect_timers: dict, enrolled: bool, req: bool = True,
            ctrl_events_control: dict | None = None, volatile: frozenset | set = frozenset()):
    """The F1..F8 comparisons of one install, snapshots b (before) and a (after)."""
    cb, ca = file_fields(b, "/etc/nca/config.json"), file_fields(a, "/etc/nca/config.json")
    check(f"{tag}: config.json sha-256, mode and owner unchanged (F1)",
          all(cb.get(k) == ca.get(k) and cb.get(k) is not None for k in ("sha256", "mode", "owner")), req,
          before={k: cb.get(k) for k in ("mode", "owner", "sha256")}, after={k: ca.get(k) for k in ("mode", "owner", "sha256")})
    check(f"{tag}: config.json inode, size and mtime unchanged (F1, reported)",
          all(cb.get(k) == ca.get(k) for k in ("inode", "size", "mtime")), False,
          before={k: cb.get(k) for k in ("inode", "size", "mtime")}, after={k: ca.get(k) for k in ("inode", "size", "mtime")})
    tm = timers(a, m, list(expect_timers))
    check(f"{tag}: the operator's timer edits are still in config.json (F2)", tm == expect_timers, req, expected=expect_timers, found=tm)
    ub, ua = file_fields(b, "/etc/systemd/system/nca.service"), file_fields(a, "/etc/systemd/system/nca.service")
    check(f"{tag}: nca.service sha-256, mode and owner unchanged (F3)",
          all(ub.get(k) == ua.get(k) and ub.get(k) is not None for k in ("sha256", "mode", "owner")), req,
          before={k: ub.get(k) for k in ("mode", "owner", "sha256")}, after={k: ua.get(k) for k in ("mode", "owner", "sha256")})
    check(f"{tag}: nca.service inode and mtime unchanged (F3, reported)", all(ub.get(k) == ua.get(k) for k in ("inode", "mtime")), False,
          before={k: ub.get(k) for k in ("inode", "mtime")}, after={k: ua.get(k) for k in ("inode", "mtime")})
    fb, fa = b["files"], a["files"]
    one = len(fa["unitfile"]) == 1 and fa["unitfile"][0][0] == "nca.service"
    check(f"{tag}: `systemctl list-unit-files 'nca*'` lists one unit, nca.service, as before (F3)",
          one and fa["unitfile"] == fb["unitfile"] and fa["found"] == fb["found"] and fa.get("wants") == fb.get("wants"), req,
          unitfile_after=fa["unitfile"], found_after=fa["found"], found_before=fb["found"], wants=fa.get("wants"))
    check(f"{tag}: files of /etc/nca unchanged in name, mode and owner (F1, reported)", fa["etcnca"] == fb["etcnca"], False,
          before=fb["etcnca"], after=fa["etcnca"])
    kb, ka = b["unit"], a["unit"]
    keys = ("MainPID", "starttime_ticks", "InvocationID", "NRestarts", "ExecMainStartTimestampMonotonic")
    check(f"{tag}: the daemon was not restarted: main PID, start time, invocation, restarts equal (F4)",
          all(kb.get(k) == ka.get(k) and kb.get(k) not in (None, "", "0") for k in keys[:3]) and all(kb.get(k) == ka.get(k) for k in keys), req,
          before={k: kb.get(k) for k in (*keys, "started")}, after={k: ka.get(k) for k in (*keys, "started")})
    check(f"{tag}: the unit is active (running) (F4)", ka.get("ActiveState") == "active" and ka.get("SubState") == "running", req,
          state=[ka.get("ActiveState"), ka.get("SubState")])
    if not enrolled:
        return
    ib, ia = b["dbs"]["identity"], a["dbs"]["identity"]
    plain = {k: (ib.get(k), ia.get(k)) for k in PLAIN_KEYS}
    check(f"{tag}: cluster id, machine id, install id, address block, advertise address unchanged (F5)",
          all(x[0] == x[1] and x[0] for k, x in plain.items() if k != "advertise") and ib.get("advertise") == ia.get("advertise"), req, values=plain)
    hashes = {k: (ib.get(k), ia.get(k)) for k in set(ib) | set(ia) if k.endswith("_sha256")}
    material = {k: v for k, v in hashes.items() if k in MATERIAL}   # a worker holds no ca.key or worker_ca.key: the keys present are compared
    check(f"{tag}: certificates, CA and keys in local.db (cert.pem, key.pem, ca.pem, ca.key, worker_ca.pem, worker_ca.key, data_key, "
          f"worker_secret_cache_key; and the DER fingerprint of cert.pem) unchanged by hash, the same keys present (F5)",
          {"cert.pem_sha256", "key.pem_sha256", "ca.pem_sha256"} <= set(material)
          and all(x[0] == x[1] and x[0] for x in material.values())
          and ib.get("cert.pem_der_sha256") == ia.get("cert.pem_der_sha256") and not str(ia.get("cert.pem_der_sha256")).startswith("error"), req,
          cert_der_sha256=(ib.get("cert.pem_der_sha256"), ia.get("cert.pem_der_sha256")), material_keys=sorted(material))
    others = {k: x for k, x in hashes.items() if k not in MATERIAL and k not in volatile}
    check(f"{tag}: every other value of the identity table of local.db unchanged, except the keys the daemon itself changed in the control window (F5)",
          all(x[0] == x[1] for x in others.values()), req, keys_compared=sorted(others), excluded_as_time_caused=sorted(volatile),
          changed=sorted(k for k, x in others.items() if x[0] != x[1]))
    check(f"{tag}: the certificate presented on port 7400 unchanged (F5)", b["presented"] == a["presented"] and not str(a["presented"]).startswith("error"), req,
          before=b["presented"], after=a["presented"])
    tb, ta = b["tls"], a["tls"]
    check(f"{tag}: /var/lib/nca/tls and every other pem/crt/key file unchanged (F5)", all(tb[k] == ta[k] for k in ("tlsdir", "tlsentry", "tlsfile", "pemlike")), req,
          tlsdir=ta["tlsdir"], tlsfiles=len(ta["tlsfile"]), pemlike=ta["pemlike"])
    cob, coa = b["containers"], a["containers"]
    work = [c for c in coa if c["alloc"]]
    check(f"{tag}: containers (id, name, status, StartedAt, Pid, RestartCount) unchanged, none added or missing (F6)", cob == coa, req,
          count_before=len(cob), count_after=len(coa), added=[c["name"] for c in coa if c["id"] not in {x["id"] for x in cob}],
          missing=[c["name"] for c in cob if c["id"] not in {x["id"] for x in coa}])
    check(f"{tag}: the app still has 2 running instances (F6)", len([c for c in work if c["status"] == "running"]) == 2 and len(work) == 2, req,
          instances=[(c["name"], c["status"], c["started_at"]) for c in work])
    clb, cla = b.get("cluster", {}), a.get("cluster", {})
    check(f"{tag}: machines (ids, state, role, address), their count, the machine rows of state.db and the raft voters unchanged (F7)",
          clb.get("machines") == cla.get("machines") and b["dbs"]["machine_rows"] == a["dbs"]["machine_rows"]
          and clb.get("status") == cla.get("status") and "error" not in str(cla.get("machines"))[:20], req,
          machines=cla.get("machines"), rows=a["dbs"]["machine_rows"], status=cla.get("status"))
    check(f"{tag}: apps and pods (id, state, ready, machine) unchanged (F7)", clb.get("pods") == cla.get("pods"), req, pods=cla.get("pods"))
    check(f"{tag}: raft log (count, last index), reported", b["dbs"]["raft_log"] == a["dbs"]["raft_log"], False,
          before=b["dbs"]["raft_log"], after=a["dbs"]["raft_log"])
    eb, ea = b.get("events", {}), a.get("events", {})
    for scope in ("cluster", "daemon"):
        added = new_events(eb.get(scope), ea.get(scope))
        t_new = types_of(added or [])
        allowed = types_of(ctrl_events_control.get(scope, [])) if ctrl_events_control else collections.Counter()
        unchanged = (isinstance(eb.get(scope), list) and isinstance(ea.get(scope), list)
                     and {e["id"] for e in eb[scope]} <= {e["id"] for e in ea[scope]})
        check(f"{tag}: {scope} events: before {len(eb.get(scope) or [])}, after {len(ea.get(scope) or [])}; types added within the control window's (F8)",
              added is not None and unchanged and not (t_new - allowed), req, added=added, control_types=dict(allowed),
              before_ids=[e["id"] for e in (eb.get(scope) or [])][-5:])


# ------------------------------------------------------------------------------------- actions

def install(m: Machine, n: int, note: str = "") -> dict:
    t = time.monotonic()
    rc, so, se = m.run(["nca", "install"], timeout=180)
    rec = {"n": n, "note": note, "rc": rc, "stdout": so, "stderr": se, "seconds": round(time.monotonic() - t, 2), "load": load()}
    RESULTS["installs"].append(rec)
    print(f"INSTALL {n} {note}: exit {rc} in {rec['seconds']} s; stdout={json.dumps(so)} stderr={json.dumps(se)}")
    return rec


def edit_timer(m: Machine, key: str) -> dict:
    rc, so, se = m.run(["cat", "/etc/nca/config.json"])
    cfg = json.loads(so)
    old = cfg[key]
    if isinstance(old, dict):
        cfg[key] = {**old, "secs": old["secs"] + 1}
    else:
        cfg[key] = old + 1
    text = json.dumps(cfg, indent=2, ensure_ascii=False)
    rc, so, se = m.sh("cat > /etc/nca/config.json", input=text)
    print(f"EDIT {key}: {old} -> {cfg[key]} (written in place, rc {rc})")
    return {key: cfg[key]}


def wait_for(desc: str, fn, timeout=300, every=3):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            r = fn()
            if r:
                return r
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    print(f"TIMEOUT waiting for {desc}")
    return None


def socket_up(m: Machine) -> bool:
    return m.sh("test -S /run/nca/nca.sock")[0] == 0


def deploy_app(ctrl: Machine, app: str, scale: int, requires: dict | None = None):
    spec = {"id": app, "image": IMAGE, "scale": scale, "health": "/"}
    if "busybox" in IMAGE:
        spec.update(command=["sh", "-c", "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"], port=8080)
    else:
        spec["port"] = 80
    if requires:
        spec["requires"] = requires
    body = json.dumps({"resources": [{"kind": "app", "spec": spec}]})
    rc, so, se = ctrl.sh("cat > /tmp/idm001-app.json", input=body)
    rc, so, se = ctrl.run(["nca", "--json", "deploy", "-f", "/tmp/idm001-app.json", "--wait", "5m"], timeout=360)
    print(f"deploy {app} scale {scale}: exit {rc} {(se or so)[:200]!r}")
    return rc == 0


def pods_ready(ctrl: Machine, app: str, n: int) -> bool:
    d = ctrl.nca_json("app", "pods", app)
    items = d.get("items", []) if isinstance(d, dict) else []
    return len(items) == n and all(p.get("ready") and p.get("state") == "ready" for p in items)


def key_to_secret(text: str):
    """Mask an API key for Actions and keep it out of every printed line."""
    _replace.append((text, "<secret>"))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        _print(f"::add-mask::{text}", flush=True)


def route_ip() -> str:
    route = subprocess.run(["ip", "-4", "route", "get", "1.1.1.1"], capture_output=True, text=True).stdout.split()
    ip = route[route.index("src") + 1]
    _replace.append((ip, "<runner-ip>"))
    return ip


# ----------------------------------------------------------------------------------------- series

def series(m: Machine, ctrl: Machine, mode: str, role: str) -> bool:
    """installs 1..5 of the specification on machine m; `role` is init (m is ctrl) or join (m is a worker)."""
    app = "web"
    # ---- step 1: fresh install, edit one timer, record
    r1 = install(m, 1, "fresh")
    check("install 1 (fresh) exits 0 (F9)", r1["rc"] == 0, stderr=r1["stderr"][:200])
    wait_for("socket", lambda: socket_up(m), 60, 1)
    exp = edit_timer(m, "housekeeping_interval")
    s1 = snap("s1-after-edit", m, ctrl, None, False)
    check("step 1: the unit is active and one nca unit exists after the fresh install",
          s1["unit"].get("ActiveState") == "active" and len(s1["files"]["unitfile"]) == 1, True, unit=s1["unit"], unitfile=s1["files"]["unitfile"])
    # ---- step 2: second install
    r2 = install(m, 2, "second, before init/join, after a timer edit")
    check("step 2: install 2 exits 0 (F9)", r2["rc"] == 0, stderr=r2["stderr"][:200])
    time.sleep(5)
    s2 = snap("s2-after-install2", m, ctrl, None, False)
    compare("step 2 (install 2)", s1, s2, m, exp, False)
    if mode == "control":
        return True
    # ---- enrol
    if role == "init":
        rc, so, se = m.run(["nca", "--json", "init", "--name", "idm001", "--advertise", f"{m.ip}:7400"], timeout=300)
        if rc != 0:
            check("nca init succeeds", False, stderr=se[:300])
            return False
        try:
            key_to_secret(json.loads(so)["api_key"])
        except Exception:  # noqa: BLE001
            pass
        print(f"init ok (answer not stored: it holds the API key)")
    else:
        rc, so, se = ctrl.run(["nca", "--json", "machine", "invite", "--role", "worker"], timeout=120)
        try:
            token = json.loads(so)["value"]
        except Exception:  # noqa: BLE001
            check("an invitation token for a worker", False, stderr=se[:200])
            return False
        key_to_secret(token)
        rc, so, se = m.run(["nca", "--json", "join", "--peer", f"{ctrl.ip}:7400", "--token-stdin", "--advertise", f"{m.ip}:7400"],
                           timeout=300, input=token + "\n")
        if rc != 0:
            check("nca join succeeds", False, stderr=se[:300])
            return False
        print("join ok (answer not stored)")
    wait_for("machine active", lambda: any(x.get("id") and x.get("state") == "active" for x in (ctrl.nca_json("machines").get("items") or [])), 180)
    # the config edit made before enrolment: is it still there after init / join (reported)
    after_enrol = timers(None, m, ["housekeeping_interval"])
    check(f"the timer edit of step 1 survived `nca {role}` (reported, not about install)", after_enrol == exp, False, expected=exp, found=after_enrol)
    # ---- one app with 2 running instances
    if role == "init":
        ok = deploy_app(ctrl, app, 2)
        check("one app deployed, 2 instances ready", ok and wait_for("2 pods", lambda: pods_ready(ctrl, app, 2), 300) is True)
    else:
        mid = next((x["id"] for x in ctrl.nca_json("machines").get("items", []) if x.get("address", "").startswith(m.ip)), None)
        ctrl.run(["nca", "machine", "label", str(mid), "idm001=worker"])
        ok = deploy_app(ctrl, "webw", 2, {"idm001": "worker"})
        app = "webw"
        check("one app with 2 instances pinned to the worker deployed, ready", ok and wait_for("2 pods", lambda: pods_ready(ctrl, app, 2), 300) is True)
    exp2 = {**exp, **edit_timer(m, "resync_interval")}
    say(f"settle {SETTLE} s after the app is ready")
    time.sleep(SETTLE)
    # ---- control window: no install
    c0 = snap("c0-control-start", m, ctrl, app, True)
    time.sleep(W)
    c1 = snap("c1-control-end", m, ctrl, app, True)
    ctl = {sc: new_events(c0["events"][sc], c1["events"][sc]) or [] for sc in ("cluster", "daemon")}
    print(f"CONTROL window {W} s (no install): cluster events added {len(ctl['cluster'])} {dict(types_of(ctl['cluster']))}; "
          f"daemon events added {len(ctl['daemon'])} {dict(types_of(ctl['daemon']))}; events before {len(c0['events']['cluster'])}")
    vol = {k for k in set(c0["dbs"]["identity"]) | set(c1["dbs"]["identity"])
           if c0["dbs"]["identity"].get(k) != c1["dbs"]["identity"].get(k)} - {"cert.pem_der_sha256"} - MATERIAL
    RESULTS["control_window"] = {"seconds": W, "added": ctl, "load_start": c0["load"], "load_end": c1["load"], "identity_keys_changed_by_the_daemon": sorted(vol)}
    print(f"CONTROL identity keys of local.db that the daemon changed by itself: {sorted(vol)}")
    compare("control window (no install)", c0, c1, m, exp2, True, ctrl_events_control=None, req=False)
    # ---- installs 3 and 4
    prev = c1
    for n, step in ((3, "step 3"), (4, "install 4 (a later run)")):
        r = install(m, n, "after init/join and one app")
        check(f"{step}: install {n} exits 0 (F9)", r["rc"] == 0, stderr=r["stderr"][:200])
        time.sleep(W)
        cur = snap(f"s{n}-after-install{n}", m, ctrl, app, True)
        compare(f"{step} (install {n})", prev, cur, m, exp2, True, ctrl_events_control=ctl, volatile=vol)
        prev = cur
    # ---- install 5: the daemon stopped by the operator (recorded)
    rs = m.run(["nca", "stop"], timeout=120)
    print(f"operator `nca stop`: exit {rs[0]} {rs[1].strip()!r} {rs[2].strip()!r}")
    time.sleep(3)
    st = snap("s5-stopped", m, ctrl, app, False)
    r5 = install(m, 5, "with the daemon stopped by the operator")
    wait_for("socket after install 5", lambda: socket_up(m), 60, 1)
    time.sleep(W)
    s5 = snap("s5-after-install5", m, ctrl, app, True)
    print("INSTALL 5 recorded: exit", r5["rc"], "main PID before/after", st["unit"].get("MainPID"), s5["unit"].get("MainPID"),
          "ActiveState before/after", st["unit"].get("ActiveState"), s5["unit"].get("ActiveState"))
    before5 = {**prev, "files": st["files"], "unit": st["unit"], "containers": st["containers"], "dbs": st["dbs"], "tls": st["tls"]}
    compare("install 5, daemon stopped before it (recorded)", before5, s5, m, exp2, True, req=False, volatile=vol)
    check("install 5 (daemon stopped): exit code", r5["rc"] == 0, False, rc=r5["rc"])
    check("install 5 (daemon stopped): the daemon is running again afterwards", s5["unit"].get("ActiveState") == "active", False)
    return True


def main() -> int:
    global LOGFILE
    OUT.mkdir(parents=True, exist_ok=True)
    LOGFILE = open(OUT / "smoke.log", "w")
    mode = MODE
    if mode == "worker":
        ctrl = Machine("ctrl", os.environ["SMOKE_CTRL_EXEC"], os.environ["SMOKE_CTRL_IP"])
        m = Machine("worker", os.environ["SMOKE_EXEC"], os.environ["SMOKE_IP"])
        role = "join"
    else:
        ip = os.environ.get("SMOKE_IP") or route_ip()
        m = Machine("m", os.environ.get("SMOKE_EXEC", ""), ip)
        ctrl, role = m, "init"
    print("== host", mode)
    for cmd in ("uname -r", "systemctl --version | head -1", "systemctl is-system-running", "ps -p 1 -o comm=", "command -v wg nft ip sqlite3 docker; docker version --format 'server {{.Server.Version}}'",
                "sha256sum /usr/local/bin/nca; nca --version; ls -l /etc/nca /etc/systemd/system/nca.service 2>&1 | head -3"):
        rc, so, se = m.sh(cmd)
        print(f"$ {cmd} -> exit {rc}\n{so.rstrip()}{se.rstrip()}")
    print(f"load at start {load()}; W={W}s settle={SETTLE}s image={IMAGE}")
    try:
        series(m, ctrl, mode, role)
    except Exception:  # noqa: BLE001
        import traceback
        print("HARNESS ERROR: " + "".join(traceback.format_exc()))
        save()
        return 3
    RESULTS["load_end"] = load()
    save()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    n = sum(1 for x in RESULTS["checks"] if x["required"])
    print(f"SUMMARY required checks failing {len(bad)} of {n}; load at end {load()}")
    for x in bad:
        print("  FAIL", x["name"])
    if mode == "control":
        step1 = [x for x in RESULTS["checks"] if x["name"].startswith(("install 1", "step 1"))]
        step2_cfg = [x for x in RESULTS["checks"] if x["name"].startswith("step 2 (install 2)") and ("config.json sha-256" in x["name"] or "timer edits" in x["name"])]
        met = all(x["ok"] for x in step1) and bool(step2_cfg) and not any(x["ok"] for x in step2_cfg)
        print(f"CONTROL step 1 passes: {all(x['ok'] for x in step1)}; step 2 config checks failing: "
              f"{[x['name'] for x in step2_cfg if not x['ok']]}")
        print("CONTROL " + ("MET: the build that rewrites config.json fails step 2" if met else "NOT MET"))
        return 0 if met else 1
    print("RESULT " + ("PASS" if not bad else "FAIL"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
