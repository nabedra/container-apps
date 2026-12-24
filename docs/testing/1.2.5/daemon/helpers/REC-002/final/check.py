#!/usr/bin/env python3
"""REC-002 on 1.2.5: a replaced `nca` binary keeps workloads and state.

    check.py OUT_DIR --patch-bin PATH [--steps 1,2]

Runs on the WSL host against a cluster already up (`helpers/shared/cluster.sh up --controllers 3
--workers 0`). Needs FIX_PREFIX, FIX_SUBNET, FIX_WORK and NCA_FIXTURE_IMAGE (run.sh sets them).
What every item means and what "equal" is: ../EXPECTED.md and EXPECTED.md beside this file, both
written before the first run. Exit 1 when a required check fails.

This is the check of the commit that ships: a copy of ../check.py. What differs: the depth of the
paths, the reading of the voter group and of `sm_applied` (the shipping commit records both in
raft.db only at a snapshot or an open), and one reported line that names the differing fields of the
cached view.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../../.."))
sys.path.insert(0, os.path.join(ROOT, "sdk/python/src"))
sys.path.insert(0, os.path.join(HERE, "../../shared"))

from nabedra_container_apps import App, Cluster  # noqa: E402
from clients import Direct  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--patch-bin", required=True)
ap.add_argument("--steps", default="1,2")
ARGS = ap.parse_args()
OUT = ARGS.out
STEPS = [s for s in ARGS.steps.split(",") if s]

PREFIX = os.environ["FIX_PREFIX"]
SUBNET = os.environ["FIX_SUBNET"]
WORK = os.environ["FIX_WORK"]
IMG = os.environ["NCA_FIXTURE_IMAGE"]
PRODUCT_BIN = os.path.join(WORK, "nca")
MACHINES = ["m1", "m2", "m3"]
HTTPD = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
PATCH_LINE = "nca daemon starting (patch build)"
MOVING = {
    "event", "idempotency", "applied", "state_meta", "raft_meta", "update_check", "usage_report",
    "usage_meter", "usage_machine", "usage_run", "usage_volume", "usage_volume_bytes", "pod_detail",
    "machine_view_loaded", "stop_gate", "rollout_traffic_hold", "lifecycle_app", "lifecycle_revision",
    "lifecycle_target", "lifecycle_new_slot", "machine_suspicion", "route_ready_receipt",
    "pod_start_receipt", "pod_restart_receipt", "machine_idle_episode", "machine_vacate",
    "drain_episode", "shortage", "webhook_cursor", "webhook_claim", "webhook_delivery",
    "webhook_dead_letter", "observed_volume", "job_mount_configuration", "cell_drain",
    "machine_drain_receipt", "pod_scale_clock",
}
NOT_EMPTY = ("revision_v2", "app_decl", "machine", "allocation", "cron_protocol", "secret")
LOAD_LIMIT = 8.0
LOAD_WAIT = 30 * 60

RESULTS = {"checks": [], "timeline": [], "snapshots": {}, "timings": []}
T0 = time.monotonic()
KEY = open(os.path.join(WORK, "api_key")).read().strip()
CLIENTS = {}
APPS = {}
MID = {}          # "m1" -> machine id
KEYSHAPE = re.compile(r"nca_v1\.[A-Za-z0-9_.=-]+|ncaj_[A-Za-z0-9_=.-]+|ncal_[A-Za-z0-9_-]+")


def scrub(text):
    return KEYSHAPE.sub("<redacted>", str(text).replace(KEY, "<api key>"))


def load():
    return float(open("/proc/loadavg").read().split()[0])


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(text):
    print(scrub(f"[{time.strftime('%H:%M:%S')} +{time.monotonic() - T0:7.1f}s load {load():.2f}] {text}"), flush=True)


def brief(value):
    return json.dumps(value, default=str)[:600]


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"name": name, "ok": bool(ok), "required": required, "t": time.time(), **data})
    detail = " ".join(f"{k}={brief(v)}" for k, v in data.items())
    print(scrub(f"CHECK [{'req' if required else 'info'}] {name}: {'PASS' if ok else 'FAIL'} {detail}".rstrip()), flush=True)
    return bool(ok)


def note(name, **data):
    RESULTS["timeline"].append({"name": name, "t": time.time(), "uptime": uptime(), **data})
    say(f"NOTE {name} " + " ".join(f"{k}={brief(v)}" for k, v in data.items()))


def digest(value):
    return sha(json.dumps(value, sort_keys=True, default=str))


def for_file(snapshot):
    """What the results file keeps of a reading: the cached view as one hash per part (the file
    goes into a public repository; the comparisons themselves use the whole view)."""
    machines = {}
    for m, d in snapshot["machines"].items():
        view = d.get("view")
        if view:
            d = {**d, "view": {"cursor": view["cursor"], "confirmed_at": view["confirmed_at"],
                               "endpoints_at": view["body"].get("endpoints_at"),
                               "body_sha256_by_part": {k: digest(v) for k, v in view["body"].items()},
                               "endpoints_sha256": digest(view["endpoints"]), "endpoints": len(view["endpoints"])}}
        machines[m] = d
    return {**snapshot, "machines": machines}


def save():
    out = {**RESULTS, "snapshots": {tag: for_file(s) for tag, s in RESULTS["snapshots"].items()}}
    with open(os.path.join(OUT, "results.json"), "w") as f:
        f.write(scrub(json.dumps(out, default=str)))


def wait_load(what):
    start = time.monotonic()
    while load() >= LOAD_LIMIT and time.monotonic() - start < LOAD_WAIT:
        time.sleep(30)
    waited = round(time.monotonic() - start)
    note(f"load gate before {what}", waited_s=waited, below_limit=load() < LOAD_LIMIT, uptime_now=uptime())


def ip_of(m):
    return f"{SUBNET}.{10 + int(m[1:])}"


def container(m):
    return f"{PREFIX}-{m}"


def dx(m, *cmd, timeout=120, input=None, binary=False):
    r = subprocess.run(["docker", "exec", "-i", container(m), *cmd], input=input, capture_output=True,
                       text=not binary, errors=None if binary else "replace", timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def timed(m, *cmd, timeout=120):
    t = time.monotonic()
    rc, so, se = dx(m, *cmd, timeout=timeout)
    return {"rc": rc, "out": scrub(so.strip()[:400]), "err": scrub(se.strip()[:400]), "seconds": round(time.monotonic() - t, 3)}


def sha(b):
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


def client(m, timeout="8s"):
    k = (threading.get_ident(), m, timeout)
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{ip_of(m)}:7400", api_key=KEY, timeout=timeout)
    return CLIENTS[k]


def api(fn, timeout="8s"):
    err = None
    for m in MACHINES:
        try:
            return fn(client(m, timeout))
        except Exception as e:  # noqa: BLE001
            err = e
    raise err


def plain(o):
    if isinstance(o, (str, int, float, bool)) or o is None:
        return o
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, timedelta):
        return o.total_seconds()
    if isinstance(o, (list, tuple, set, frozenset)):
        return [plain(x) for x in o]
    if isinstance(o, dict):
        return {str(k): plain(v) for k, v in o.items()}
    if hasattr(o, "to_dict"):
        extra = {k: plain(getattr(o, k)) for k in ("version", "incarnation", "paused") if hasattr(o, k)}
        return {"to_dict": plain(o.to_dict()), **extra}
    if dataclasses.is_dataclass(o):
        return {f.name: plain(getattr(o, f.name)) for f in dataclasses.fields(o)}
    if hasattr(o, "value"):
        return plain(o.value)
    return repr(o)


# ------------------------------------------------------------------------------------ collection

SCRIPT = r"""
echo '##CONTAINERS'; ids=$(docker ps -a -q --no-trunc 2>/dev/null); [ -z "$ids" ] || docker inspect $ids
echo '##UNIT'; systemctl show nca -p MainPID -p ActiveState -p SubState -p NRestarts -p ExecMainStartTimestampMonotonic
pid=$(systemctl show nca -p MainPID --value); [ "$pid" != 0 ] && echo "exe_inode $(stat -L -c %i /proc/$pid/exe 2>/dev/null) $(readlink /proc/$pid/exe 2>/dev/null)"
echo "binary_inode $(stat -c %i /usr/local/bin/nca)"
sha256sum /usr/local/bin/nca /etc/systemd/system/nca.service /etc/nca/config.json
echo '##UNITS'; systemctl list-units --all --no-legend 'nca*' | awk '{print $1, $2, $3, $4}'
echo '##END'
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


def database(m, name, tmp):
    """A consistent copy of a database of the machine (SQLite backup through a read-only handle),
    opened on the host. None when the machine has no such file."""
    rc, _, se = dx(m, "sh", "-c",
                   f"[ -f /var/lib/nca/{name} ] || exit 3; rm -f /tmp/rec002.db; "
                   f"sqlite3 -cmd '.timeout 10000' -readonly /var/lib/nca/{name} \".backup '/tmp/rec002.db'\"")
    if rc == 3:
        return None
    if rc:
        raise RuntimeError(f"{m} {name}: backup failed {rc} {se.strip()[:200]}")
    rc, data, se = dx(m, "sh", "-c", "cat /tmp/rec002.db; rm -f /tmp/rec002.db", binary=True)
    if rc:
        raise RuntimeError(f"{m} {name}: copy failed {rc}")
    path = os.path.join(tmp, f"{m}-{name}")
    with open(path, "wb") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(data)
    return sqlite3.connect(path)


def rows_of(db, table):
    cur = db.execute(f'SELECT * FROM "{table}"')
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def norm(value):
    """A column value as something JSON holds; blobs as their SHA-256."""
    if isinstance(value, bytes):
        return "blob:" + sha(value)
    return value


def read_state(m, tmp, d):
    db = database(m, "state.db", tmp)
    if db is None:
        return
    tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    state = {}
    for t in tables:
        rows = rows_of(db, t)
        if t.startswith("secret"):
            rows = [r for r in rows if not str(r.get("name", "")).startswith("probe-")]
        if t == "machine":
            for r in rows:
                r.pop("changed_at", None)
                r["info"] = json.loads(r["info"])
        if t == "allocation":
            for r in rows:
                r.pop("status", None)
                r.pop("changed_at", None)
        encoded = sorted(json.dumps({k: norm(v) for k, v in r.items()}, sort_keys=True) for r in rows)
        # Values of the state store that are not for a results file (hashes of keys, sealed
        # blobs, specs) are kept as one SHA-256 per row.
        if t == "machine":
            state[t] = [json.loads(e) for e in encoded]
            for row in state[t]:
                row["token"] = sha(row["token"]) if row.get("token") else row.get("token")
        else:
            state[t] = [sha(e) for e in encoded]
        if t == "state_meta":
            d["state_format"] = [r["value"] for r in rows if r["key"] == "state_format"]
        if t == "applied":
            d["state_applied"] = [r["log_idx"] for r in rows]
    d["state"] = state
    db.close()


def read_raft(m, tmp, d):
    db = database(m, "raft.db", tmp)
    if db is None:
        return
    d["log"] = []
    d["log_membership"] = None
    for i, term, entry in db.execute("SELECT idx, term, entry FROM log ORDER BY idx"):
        d["log"].append((i, term, sha(entry)))
        payload = json.loads(entry).get("payload")
        if isinstance(payload, dict) and "Membership" in payload:
            d["log_membership"] = {"index": i, "membership": payload["Membership"]}
    meta = {}
    for key, value in db.execute("SELECT key, value FROM meta"):
        raw = value if isinstance(value, bytes) else str(value).encode()
        try:
            meta[key] = json.loads(raw)
        except ValueError:
            meta[key] = {"sha256": sha(raw), "len": len(raw)}
    d["raft_meta"] = meta
    db.close()


def read_local(m, tmp, d):
    db = database(m, "local.db", tmp)
    identity = {k: (v if isinstance(v, bytes) else str(v).encode()) for k, v in db.execute("SELECT key, value FROM identity")}
    out = {k: identity[k].decode() if k in identity else None
           for k in ("machine_id", "install_id", "cluster_id", "block", "advertise", "data_format")}
    if "cert.pem" in identity:
        r = subprocess.run(["openssl", "x509", "-noout", "-fingerprint", "-sha256"], input=identity["cert.pem"].decode(),
                           capture_output=True, text=True)
        out["cert_fingerprint"] = r.stdout.strip().split("=", 1)[-1] if r.returncode == 0 else f"error: {r.stderr.strip()}"
    else:
        out["cert_fingerprint"] = None
    for k in ("key.pem", "ca.pem", "worker_ca.pem", "cert.pem"):
        out[k + "_sha256"] = sha(identity[k]) if k in identity else None
    out["keys"] = sorted(identity)
    out["all_sha256"] = {k: sha(v) for k, v in identity.items()}
    d["identity"] = out
    row = db.execute("SELECT cursor, confirmed_at, body FROM view").fetchone()
    if row:
        endpoints = {k: json.loads(b) for k, b in db.execute("SELECT key, body FROM view_endpoint")}
        d["view"] = {"cursor": row[0], "confirmed_at": row[1], "body": json.loads(row[2]), "endpoints": endpoints}
    db.close()


def presented_fingerprint(m):
    s = subprocess.run(["openssl", "s_client", "-connect", f"{ip_of(m)}:7400"], input="", capture_output=True, text=True, timeout=15)
    r = subprocess.run(["openssl", "x509", "-noout", "-fingerprint", "-sha256"], input=s.stdout, capture_output=True, text=True)
    return r.stdout.strip().split("=", 1)[-1] if r.returncode == 0 else f"error: {r.stderr.strip()[:80]}"


def nca_machines(m):
    rc, so, se = dx(m, "nca", "--json", "machines", timeout=40)
    if rc:
        return {"error": scrub(se.strip()[:200]), "rc": rc}
    return {"ids": sorted(x["id"] for x in json.loads(so)["items"])}


def collect_machine(m, tmp):
    d = {"t": time.time()}
    rc, so, se = dx(m, "sh", "-s", input=SCRIPT, timeout=180)
    sec = sections(so)
    rows = []
    for c in json.loads("\n".join(sec.get("CONTAINERS", [])) or "[]"):
        labels = c["Config"].get("Labels") or {}
        rows.append({"id": c["Id"], "name": c["Name"].lstrip("/"), "kind": "workload" if "nca.alloc" in labels else "helper",
                     "alloc": labels.get("nca.alloc"), "status": c["State"]["Status"], "started_at": c["State"]["StartedAt"],
                     "pid": c["State"]["Pid"], "restarts": c["RestartCount"]})
    d["containers"] = sorted(rows, key=lambda r: r["id"])
    unit = {}
    for line in sec.get("UNIT", []):
        if line.startswith("exe_inode"):
            unit["exe"] = line
        elif line.startswith("binary_inode"):
            unit["binary_inode"] = line.split()[1]
        elif "  " in line:
            h, p = line.split("  ", 1)
            unit["sha256 " + p.strip()] = h
        elif "=" in line:
            k, v = line.split("=", 1)
            unit[k] = v
    d["unit"] = unit
    d["units"] = sec.get("UNITS", [])
    read_local(m, tmp, d)
    read_raft(m, tmp, d)
    read_state(m, tmp, d)
    d["tls_presented"] = presented_fingerprint(m)
    d["nca_machines"] = nca_machines(m)
    return d


def collect_cluster():
    def read(c):
        apps = sorted(c.apps.list(), key=lambda a: a.id)
        out = {"apps": [plain(a) for a in apps], "history": {}, "pods": {}}
        for a in apps:
            out["history"][a.id] = [plain(r) for r in c.apps.history(a.id)]
            out["pods"][a.id] = sorted(({"id": p.id, "app_id": p.app_id, "slot": p.slot, "machine_id": p.machine_id,
                                         "generation": p.generation, "image": p.image, "state": plain(p.state),
                                         "ready": p.ready, "addresses": sorted(p.addresses)} for p in c.apps.pods(a.id)),
                                       key=lambda p: p["id"])
        machines = []
        for mm in c.machines.list():
            machines.append({"id": mm.id, "address": mm.address, "role": mm.role, "ingress": mm.ingress, "labels": mm.labels,
                             "architecture": mm.architecture, "state": plain(mm.state), "resources": plain(mm.resources),
                             "last_seen": plain(mm.last_seen), "raft_role": plain(mm.raft_role), "daemon_version": mm.daemon_version})
        out["machines"] = sorted(machines, key=lambda x: x["id"])
        st = c.status()
        out["status"] = {"leader_id": st.leader_id, "voter_ids": sorted(st.voter_ids), "quorum": st.quorum_available,
                         "revision": st.revision, "machine_count": st.machine_count, "app_count": st.app_count,
                         "pod_count": st.pod_count}
        return out

    d = api(read)
    d["raw"], d["by_controller"] = {}, {}
    for m in MACHINES:
        try:
            direct = Direct(os.path.join(WORK, "api_key"), [ip_of(m)])
            listed = direct.json("GET", "/v3/apps")
            histories = {a.id: direct.json("GET", f"/v3/apps/{a.id}/history") for a in client(m).apps.list()}
            d["raw"][m] = {"apps": listed, "history": histories}
            d["by_controller"][m] = {"apps": sha(json.dumps(listed, sort_keys=True)),
                                     "history": sha(json.dumps(histories, sort_keys=True))}
        except Exception as e:  # noqa: BLE001
            d["by_controller"][m] = {"error": scrub(f"{type(e).__name__}: {e}")[:200]}
    return d


def collect_all(tag, cluster=True):
    snap = {"tag": tag, "t": time.time(), "uptime": uptime(), "machines": {}}
    with tempfile.TemporaryDirectory() as tmp:
        for m in MACHINES:
            try:
                snap["machines"][m] = collect_machine(m, tmp)
            except Exception as e:  # noqa: BLE001
                snap["machines"][m] = {"error": scrub(f"{type(e).__name__}: {e}")[:300]}
    if cluster:
        try:
            snap["cluster"] = collect_cluster()
        except Exception as e:  # noqa: BLE001
            snap["cluster"] = {"error": scrub(f"{type(e).__name__}: {e}")[:300]}
    RESULTS["snapshots"][tag] = snap
    save()
    return snap


# ------------------------------------------------------------------------------------ comparison

def wl(d, kind):
    return sorted((r["id"], r["started_at"], r["pid"], r["restarts"], r["status"]) for r in d.get("containers", []) if r["kind"] == kind)


def strip(o, path, drop):
    if isinstance(o, dict):
        return {k: strip(v, f"{path}.{k}" if path else k, drop) for k, v in o.items() if (f"{path}.{k}" if path else k) not in drop}
    return o


def get_path(o, path):
    for p in path.split("."):
        if not isinstance(o, dict) or p not in o:
            return None
        o = o[p]
    return o


def differences(before, after, path=""):
    """The dotted paths at which two parsed bodies differ, with both values."""
    if isinstance(before, dict) and isinstance(after, dict):
        out = []
        for k in sorted(set(before) | set(after)):
            out += differences(before.get(k), after.get(k), f"{path}.{k}" if path else k)
        return out
    return [] if before == after else [[path, brief(before)[:80], brief(after)[:80]]]


def terms_of(log):
    return [t for i, (_, t, _) in enumerate(log) if i == 0 or log[i - 1][1] != t]


def compare_machine(m, mb, ma, tag, step, leader_changed, ck):
    wb, wa = wl(mb, "workload"), wl(ma, "workload")
    ck(f"{m}: 1 workload containers equal in id, StartedAt, pid, restarts, state", wb == wa and len(wb) > 0,
       before=len(wb), after=len(wa), missing=[x[0][:12] for x in wb if x not in wa], added=[x[0][:12] for x in wa if x not in wb])
    hb, ha = wl(mb, "helper"), wl(ma, "helper")
    check(f"{tag}: {m}: 1 helper containers equal (reported apart)", hb == ha, required=False,
          names=[r["name"] for r in mb["containers"] if r["kind"] == "helper"], changed=[x[0][:12] for x in hb if x not in ha])

    ib, ia = mb["identity"], ma["identity"]
    for k in ("machine_id", "install_id", "cluster_id"):
        ck(f"{m}: 2 {k} equal", bool(ib.get(k)) and ib.get(k) == ia.get(k), before=ib.get(k), after=ia.get(k))
    nb, na = mb["nca_machines"], ma["nca_machines"]
    ck(f"{m}: 2 `nca machines` shows the same ids", "ids" in nb and nb.get("ids") == na.get("ids") and len(na.get("ids", [])) == 3,
       before=nb, after=na)
    ck(f"{m}: 3 machine certificate fingerprint equal",
       ib.get("cert_fingerprint") == ia.get("cert_fingerprint") and ib.get("cert_fingerprint") and not ib["cert_fingerprint"].startswith("error"),
       before=ib.get("cert_fingerprint"), after=ia.get("cert_fingerprint"))
    for k in ("key.pem", "ca.pem", "worker_ca.pem"):
        ck(f"{m}: 3 {k} sha-256 equal", ib.get(k + "_sha256") == ia.get(k + "_sha256") and ib.get(k + "_sha256") is not None)
    check(f"{tag}: {m}: 3 every identity row of local.db equal (reported)", ib["all_sha256"] == ia["all_sha256"], required=False,
          differing=sorted(k for k in set(ib["all_sha256"]) | set(ia["all_sha256"]) if ib["all_sha256"].get(k) != ia["all_sha256"].get(k)))
    ck(f"{m}: 4 identity block equal", bool(ib.get("block")) and ib.get("block") == ia.get("block"), before=ib.get("block"), after=ia.get("block"))
    ck(f"{m}: 8 local.db data_format 5 both times", ib.get("data_format") == ia.get("data_format") == "5",
       before=ib.get("data_format"), after=ia.get("data_format"))
    pb, pa = mb.get("tls_presented"), ma.get("tls_presented")
    joins = pb == ib.get("cert_fingerprint")
    check(f"{tag}: {m}: 3 certificate presented on 7400 equal", pb == pa, required=joins, before=pb, after=pa, equals_cert_pem_before=joins)

    vb, va = mb.get("view"), ma.get("view")
    if not vb or not va:
        ck(f"{m}: 5 cached view present", False, before=bool(vb), after=bool(va))
    else:
        drop = {"cursor", "endpoints_at", "sections_hash", "reach_hash"}
        if leader_changed:
            drop.add("extra.leader")
        if step == 2:
            drop.add("record.info.daemon_version")
        sb, sa = strip(vb["body"], "", drop), strip(va["body"], "", drop)
        ck(f"{m}: 5 cached view body equal outside the named paths", sb == sa,
           differing_top_level_parts=sorted(k for k in set(sb) | set(sa) if sb.get(k) != sa.get(k)))
        if sb != sa:
            check(f"{tag}: {m}: 5 fields of the cached view that differ (reported)", True, required=False,
                  fields=differences(sb, sa))
        ck(f"{m}: 5 cached view endpoints (view_endpoint) equal", vb["endpoints"] == va["endpoints"],
           before=len(vb["endpoints"]), after=len(va["endpoints"]))
        ck(f"{m}: 5 view cursor, endpoints_at and confirmed_at not lower",
           va["cursor"] >= vb["cursor"] and (va["body"].get("endpoints_at") or 0) >= (vb["body"].get("endpoints_at") or 0)
           and (va["confirmed_at"] or 0) >= (vb["confirmed_at"] or 0),
           cursor=[vb["cursor"], va["cursor"]], endpoints_at=[vb["body"].get("endpoints_at"), va["body"].get("endpoints_at")],
           confirmed_at=[vb["confirmed_at"], va["confirmed_at"]])
        if step == 2:
            check(f"{tag}: {m}: view record daemon_version (reported)", True, required=False,
                  before=get_path(vb["body"], "record.info.daemon_version"), after=get_path(va["body"], "record.info.daemon_version"))

    lb, la = mb.get("log", []), ma.get("log", [])
    purged = ((ma.get("raft_meta", {}).get("purged") or {}).get("index")) if isinstance(ma.get("raft_meta", {}).get("purged"), dict) else None
    later = {i: (t, h) for i, t, h in la}
    first_after = la[0][0] if la else None
    missing = [i for i, t, h in lb if first_after is not None and i >= first_after and later.get(i) != (t, h)]
    gone = [i for i, _, _ in lb if first_after is None or i < first_after]
    ck(f"{m}: 7 log entries of before present with the same term and bytes",
       bool(lb) and bool(la) and not missing and la[-1][0] >= lb[-1][0] and (not gone or (purged is not None and max(gone) <= purged)),
       before_range=[lb[0][0], lb[-1][0]] if lb else None, after_range=[la[0][0], la[-1][0]] if la else None,
       differing=missing[:10], purged_entries=len(gone), purged_index=purged)
    tb, ta = terms_of(lb), terms_of(la)
    ck(f"{m}: 7 term history before is a prefix of the one after", ta[:len(tb)] == tb and ta == sorted(ta) if not gone else ta == sorted(ta),
       before=tb, after=ta)
    kb, ka = mb.get("raft_meta", {}), ma.get("raft_meta", {})
    # The voter group is the last membership entry of the log. `sm_membership` is written only at a
    # snapshot or an open, so it may be absent before; where it is recorded it must name that group.
    lm_b = (mb.get("log_membership") or {}).get("membership")
    lm_a = (ma.get("log_membership") or {}).get("membership")
    ck(f"{m}: 7 voter group (last membership entry of the log) equal", lm_b == lm_a and lm_b is not None, before=lm_b, after=lm_a)
    mem_b = (kb.get("sm_membership") or {}).get("membership")
    mem_a = (ka.get("sm_membership") or {}).get("membership")
    ck(f"{m}: 7 voter group (sm_membership, where recorded) equal",
       (mem_b is None or (mem_b == lm_b and mem_a == mem_b)) and (mem_a is None or mem_a == lm_a), before=mem_b, after=mem_a)
    x, y = (kb.get("committed") or {}).get("index"), (ka.get("committed") or {}).get("index")
    ck(f"{m}: 7 committed index not lower", x is not None and y is not None and y >= x, before=x, after=y)
    # `sm_applied` is a settled position, at or behind what is applied: it may never go back, and it
    # may not name an entry the log does not have. The applied position itself is item 8.
    x, y = (kb.get("sm_applied") or {}).get("index"), (ka.get("sm_applied") or {}).get("index")
    ck(f"{m}: 7 sm_applied index, where recorded, not lower and within the log",
       (x is None or (y is not None and y >= x)) and (y is None or (bool(la) and y <= la[-1][0])),
       before=x, after=y, log_end=la[-1][0] if la else None)

    stb, sta = mb.get("state", {}), ma.get("state", {})
    ck(f"{m}: 8 every state.db table of before exists after", bool(stb) and set(stb) <= set(sta),
       tables_before=len(stb), tables_after=len(sta), gone=sorted(set(stb) - set(sta)))
    ck(f"{m}: 8 state.db tables that must be filled are not empty", all(stb.get(t) and sta.get(t) for t in NOT_EMPTY),
       rows={t: [len(stb.get(t, [])), len(sta.get(t, []))] for t in NOT_EMPTY})

    def comparable(table, rows):
        if table == "machine" and step == 2:
            return [{**r, "info": {k: v for k, v in r["info"].items() if k != "daemon_version"}} for r in rows]
        return rows

    differing = sorted(t for t in set(stb) | set(sta) if t not in MOVING and comparable(t, stb.get(t, [])) != comparable(t, sta.get(t, [])))
    ck(f"{m}: 8 state.db tables that do not move are equal row by row", bool(stb) and not differing,
       compared=len([t for t in stb if t not in MOVING]),
       filled={t: len(r) for t, r in stb.items() if r and t not in MOVING}, differing=differing,
       detail={t: {"before": stb.get(t), "after": sta.get(t)} for t in differing if t == "machine"})
    check(f"{tag}: {m}: 8 moving tables that changed (reported)", True, required=False,
          changed=sorted(t for t in set(stb) | set(sta) if t in MOVING and stb.get(t, []) != sta.get(t, [])))
    for t in ("event", "idempotency"):
        lost = len(set(stb.get(t, [])) - set(sta.get(t, [])))
        ck(f"{m}: 8 every {t} row of before is still there", lost == 0, before=len(stb.get(t, [])), after=len(sta.get(t, [])), lost=lost)
    ab, aa = mb.get("state_applied", []), ma.get("state_applied", [])
    ck(f"{m}: 8 state.db applied index not lower", bool(ab) and bool(aa) and aa[0] >= ab[0], before=ab, after=aa)
    ck(f"{m}: 8 state_format 5 both times", mb.get("state_format") == ma.get("state_format") == [5],
       before=mb.get("state_format"), after=ma.get("state_format"))
    blocks_b = {r["id"]: r.get("block") for r in stb.get("machine", [])}
    blocks_a = {r["id"]: r.get("block") for r in sta.get("machine", [])}
    ck(f"{m}: 4 machine.block in state.db equal", len(blocks_b) == 3 and blocks_b == blocks_a, before=blocks_b, after=blocks_a)


def compare(b, a, tag, step, cluster=True):
    """Every item of EXPECTED.md, `b` before and `a` after."""
    ok_all = True

    def ck(name, ok, **kw):
        nonlocal ok_all
        ok_all &= bool(ok)
        check(f"{tag}: {name}", ok, **kw)

    cl_b, cl_a = b.get("cluster", {}), a.get("cluster", {})
    leader_changed = (cl_b.get("status") or {}).get("leader_id") != (cl_a.get("status") or {}).get("leader_id")
    for m in MACHINES:
        mb, ma = b["machines"].get(m, {}), a["machines"].get(m, {})
        if "error" in mb or "error" in ma or "containers" not in ma or "containers" not in mb:
            ck(f"{m}: both readings were made", False, before=mb.get("error"), after=ma.get("error"))
            continue
        try:
            compare_machine(m, mb, ma, tag, step, leader_changed, ck)
        except Exception as e:  # noqa: BLE001
            ck(f"{m}: comparison ran to its end", False, error=f"{type(e).__name__}: {e}")
    if not cluster:
        return ok_all
    if "error" in cl_b or "error" in cl_a or "apps" not in cl_b or "apps" not in cl_a:
        ck("6 cluster reads through the SDK", False, before=cl_b.get("error"), after=cl_a.get("error"))
        return ok_all
    ck("6 apps.list() identical", cl_b["apps"] == cl_a["apps"] and len(cl_a["apps"]) == 5,
       apps=[x["to_dict"].get("id") for x in cl_a["apps"]], versions=[x.get("version") for x in cl_a["apps"]])
    hist = {k: cl_b["history"].get(k) == cl_a["history"].get(k) for k in set(cl_b["history"]) | set(cl_a["history"])}
    ck("6 apps.history(app_id) identical for every app", len(hist) == 5 and all(hist.values()),
       revisions={k: len(v) for k, v in cl_a["history"].items()}, unequal=[k for k, v in hist.items() if not v])
    raw_b, raw_a = cl_b.get("raw", {}), cl_a.get("raw", {})
    ck("6 raw JSON of GET /v3/apps and of every history identical", len(raw_a) == 3 and raw_b == raw_a, controllers=sorted(raw_a))
    ck("6 the same apps and history through each controller",
       len({json.dumps(v, sort_keys=True) for v in cl_a["by_controller"].values()}) == 1
       and not any("error" in v for v in cl_a["by_controller"].values()), by_controller=cl_a["by_controller"])
    ck("6 apps.pods (id, slot, machine, generation, image, state, ready, addresses) equal", cl_b["pods"] == cl_a["pods"],
       pods=sum(len(v) for v in cl_a["pods"].values()))
    ck("4 pod addresses equal",
       {k: [p["addresses"] for p in v] for k, v in cl_b["pods"].items()} == {k: [p["addresses"] for p in v] for k, v in cl_a["pods"].items()})
    names = ("id", "address", "role", "ingress", "labels", "architecture", "state", "resources")
    mb_ = [{k: x[k] for k in names} for x in cl_b["machines"]]
    ma_ = [{k: x[k] for k in names} for x in cl_a["machines"]]
    ck("2 machines.list() ids equal", [x["id"] for x in mb_] == [x["id"] for x in ma_] and len(mb_) == 3, ids=[x["id"] for x in ma_])
    ck("6 machines.list() fields equal", mb_ == ma_)
    lsb = {x["id"]: x["last_seen"] for x in cl_b["machines"]}
    lsa = {x["id"]: x["last_seen"] for x in cl_a["machines"]}
    ck("6 last_seen not lower", all((lsa.get(k) or "") >= (lsb[k] or "") for k in lsb))
    dvb = {x["id"]: x["daemon_version"] for x in cl_b["machines"]}
    dva = {x["id"]: x["daemon_version"] for x in cl_a["machines"]}
    if step == 1:
        ck("6 daemon_version of every machine equal in step 1", dvb == dva, before=dvb, after=dva)
    else:
        check(f"{tag}: 6 daemon_version after step 2 (reported)", set(dva.values()) == {"1.2.6"}, required=False, before=dvb, after=dva)
    sb_, sa_ = cl_b["status"], cl_a["status"]
    ck("7 voter_ids equal", sb_["voter_ids"] == sa_["voter_ids"] and len(sb_["voter_ids"]) == 3, before=sb_["voter_ids"], after=sa_["voter_ids"])
    ck("7 quorum available, revision not lower", sa_["quorum"] and sa_["revision"] >= sb_["revision"],
       before=sb_["revision"], after=sa_["revision"], leader=[sb_["leader_id"], sa_["leader_id"]])
    return ok_all


# ------------------------------------------------------------------------------------ cluster actions

def healthy(apps_expected):
    def f(c):
        ms = c.machines.list()
        st = c.status()
        if len(ms) != 3 or any(plain(m.state) != "active" for m in ms) or len(st.voter_ids) != 3 or not st.quorum_available or not st.leader_id:
            return False
        for a, n in apps_expected.items():
            ps = c.apps.pods(a)
            if len(ps) != n or not all(p.ready and plain(p.state) == "ready" for p in ps):
                return False
        return True
    return api(f)


def wait_healthy(apps_expected, limit=180):
    t = time.monotonic()
    while time.monotonic() - t < limit:
        try:
            if healthy(apps_expected):
                return time.monotonic() - t
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return None


def precondition(tag):
    def f(c):
        inv = {v: k for k, v in MID.items()}
        out = {m: 0 for m in MACHINES}
        for a in APPS:
            for p in c.apps.pods(a):
                if p.ready and plain(p.state) == "ready" and p.machine_id in inv:
                    out[inv[p.machine_id]] += 1
        return out
    ready = api(f)
    check(f"{tag}: each machine has at least 3 Ready instances immediately before", all(v >= 3 for v in ready.values()), ready=ready)


def place_binary(m, source):
    """A new file (new inode) with the bytes of `source` over /usr/local/bin/nca."""
    r = subprocess.run(["docker", "cp", source, f"{container(m)}:/usr/local/bin/.nca.rec002"], capture_output=True, text=True)
    if r.returncode:
        return {"error": r.stderr.strip()}
    rc, so, se = dx(m, "sh", "-c",
                    "chmod 755 /usr/local/bin/.nca.rec002; chown root:root /usr/local/bin/.nca.rec002; "
                    "echo before $(stat -c %i /usr/local/bin/nca) $(sha256sum < /usr/local/bin/nca | cut -c1-64); "
                    "mv -f /usr/local/bin/.nca.rec002 /usr/local/bin/nca; "
                    "echo after $(stat -c %i /usr/local/bin/nca) $(sha256sum < /usr/local/bin/nca | cut -c1-64); nca version")
    return {"out": so.strip().splitlines(), "rc": rc, "err": se.strip()[:200]}


def status_running(m):
    rc, so, _ = dx(m, "nca", "--json", "status", timeout=20)
    if rc:
        return False
    try:
        d = json.loads(so)
        return d.get("daemon") == "running" and bool(d["local"].get("cluster_id"))
    except Exception:  # noqa: BLE001
        return False


def wait_running(m, t0, limit=60):
    while time.monotonic() - t0 < limit:
        try:
            if status_running(m):
                return time.monotonic() - t0
        except subprocess.TimeoutExpired:
            pass
        time.sleep(0.2)
    return None


def write_loop(tag, via, t0, results, limit=60.0):
    n = 0
    while time.monotonic() - t0 < limit:
        n += 1
        t_try = time.monotonic()
        try:
            client(via, "4s").secrets.set(f"probe-{tag}-{via}-{n}", "probe")
            results[via] = {"ok": True, "seconds_from_command": round(time.monotonic() - t0, 3), "attempts": n, "load": load()}
            return
        except Exception as e:  # noqa: BLE001
            results.setdefault(f"{via}_errors", []).append((round(t_try - t0, 2), scrub(f"{type(e).__name__}: {e}")[:160]))
        time.sleep(0.25)
    results[via] = {"ok": False, "attempts": n, "load": load()}


def journal(m, since, limit=14):
    _, so, _ = dx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso", "--utc", "--since", since + " UTC", timeout=60)
    lines = [ln for ln in so.splitlines()
             if any(k in ln for k in ("nca daemon", "stopping", "Stopping", "Stopped", "Started", "error:", "status=", "ERROR"))]
    return [scrub(x)[:300] for x in lines[:limit]]


def now_utc(m):
    return dx(m, "date", "-u", "+%Y-%m-%d %H:%M:%S")[1].strip()


def version_on(m):
    return dx(m, "nca", "version")[1].strip()


def host_facts():
    out = {}
    for m in MACHINES:
        rc, so, _ = dx(m, "sh", "-c",
                       "echo pid1=$(ps -p 1 -o comm=); systemctl --version | head -1; echo system=$(systemctl is-system-running); "
                       "echo virt=$(systemd-detect-virt 2>/dev/null); . /etc/os-release; echo os=$PRETTY_NAME; uname -r; "
                       "docker version --format 'docker server {{.Server.Version}}'")
        out[m] = so.strip().splitlines()
    return out


# ------------------------------------------------------------------------------------ the run

def app(name, scale, requires=None):
    return App(name, image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1,
               reserved_memory="32Mi", scale=scale, requires=requires or {})


def setup():
    rc, so, se = dx("m1", "nca", "--json", "machines")
    for x in json.loads(so)["items"]:
        MID["m%d" % (int(x["address"].rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10)] = x["id"]
    check("setup: three machines, ids read from `nca machines`", sorted(MID) == MACHINES, ids=MID)
    for m in MACHINES:
        rc, so, se = dx("m1", "nca", "machine", "label", MID[m], f"rec002={m}")
        check(f"setup: machine {m} labelled rec002={m}", rc == 0, out=scrub((so + se).strip()[:150]))
    c = client("m1", "30s")
    c.secrets.set("seed", "seed-value")
    d = c.deploy(*[app(f"pin-{m}", 3, {"rec002": m}) for m in MACHINES], app("web", 4), app("api", 2))
    note("deployed", deployment=str(d.id))
    APPS.update({f"pin-{m}": 3 for m in MACHINES})
    APPS.update({"web": 4, "api": 2})
    check("setup: first deploy ready", wait_healthy(APPS, 300) is not None)
    c.deploy(app("web", 5))
    c.deploy(app("web", 6))
    c.deploy(app("api", 3))
    APPS.update({"web": 6, "api": 3})
    check("setup: later revisions ready", wait_healthy(APPS, 300) is not None)


def step1(W):
    base = collect_all("s1-start")
    leader = {v: k for k, v in MID.items()}[api(lambda c: c.status()).leader_id]
    order = [m for m in MACHINES if m != leader] + [leader]
    note("step 1 order", order=order, leader=leader)
    for m in order:
        other = [x for x in MACHINES if x != m][0]
        wait_load(f"step 1 restart of {m}")
        before = collect_all(f"s1-{m}-before")
        precondition(f"step 1 {m}")
        ub = before["machines"][m]["unit"]
        placed = place_binary(m, PRODUCT_BIN)
        out = placed.get("out", [])
        check(f"step 1 {m}: the reinstalled binary is a new file (new inode) with the same bytes",
              len(out) >= 3 and out[0].split()[1] != out[1].split()[1] and out[0].split()[2] == out[1].split()[2], placed=out)
        mid = dx(m, "sh", "-c", "p=$(systemctl show nca -P MainPID); echo $p $(readlink /proc/$p/exe)")[1].strip()
        check(f"step 1 {m}: before the restart the old process still runs, from the replaced file (reported)",
              mid.split()[0] == ub.get("MainPID") and "(deleted)" in mid, required=False, pid_and_exe=mid)
        since = now_utc(m)
        results = {}
        up0, l0 = uptime(), load()
        t0 = time.monotonic()
        restart = timed(m, "nca", "restart")
        returned = time.monotonic() - t0
        threads = [threading.Thread(target=write_loop, args=(f"s1-{m}", via, t0, results)) for via in (other, m)]
        for th in threads:
            th.start()
        running = wait_running(m, t0)
        for th in threads:
            th.join()
        up1 = uptime()
        note(f"step 1 {m} restart", restart=restart, returned_after_s=round(returned, 3), running_after_s=running and round(running, 2),
             writes=results, uptime_start=up0, uptime_end=up1)
        RESULTS["timings"].append({"step": 1, "machine": m, "restart": restart, "return_s": returned, "running_s": running,
                                   "writes": results, "uptime_start": up0, "uptime_end": up1, "W": W})
        check(f"step 1 {m}: nca restart exits 0 and nca status reports the daemon running with the cluster id",
              restart["rc"] == 0 and running is not None, restart=restart, running_after_s=running and round(running, 2), uptime=up0)
        for via in (other, m):
            r = results.get(via, {})
            check(f"step 1 {m}: 9 a write through {via} succeeds within the leader wait {W} s of the restart command",
                  r.get("ok") and r["seconds_from_command"] <= W, seconds_from_command=r.get("seconds_from_command"),
                  attempts=r.get("attempts"), load_start=l0, load_end=r.get("load"), errors=results.get(f"{via}_errors", [])[:3])
        healed = wait_healthy(APPS)
        check(f"step 1 {m}: cluster healthy again (3 machines active, 3 voters, every pod ready)", healed is not None,
              seconds=healed and round(healed, 1))
        time.sleep(10)
        after = collect_all(f"s1-{m}-after")
        ua = after["machines"][m]["unit"]
        check(f"step 1 {m}: nca restart follows the new binary (new pid, exe is the new inode, not deleted)",
              ua.get("MainPID") != ub.get("MainPID") and ua.get("exe", "").split()[1:2] == [ua.get("binary_inode")]
              and "(deleted)" not in ua.get("exe", "") and ua.get("binary_inode") != ub.get("binary_inode"),
              pid=[ub.get("MainPID"), ua.get("MainPID")], inode=[ub.get("binary_inode"), ua.get("binary_inode")], exe=ua.get("exe"))
        note(f"step 1 {m} journal", lines=journal(m, since))
        compare(before, after, f"step 1 {m}", 1)
    final = collect_all("s1-end")
    compare(base, final, "step 1 as a whole", 1)


def step2(W):
    wait_load("step 2 (stop all)")
    before = collect_all("s2-before")
    precondition("step 2")
    results = {}
    threads = [threading.Thread(target=lambda m=m: results.__setitem__(m, timed(m, "nca", "stop"))) for m in MACHINES]
    t = time.monotonic()
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    note("step 2 stop all", stops=results, seconds=round(time.monotonic() - t, 2))
    time.sleep(3)
    active = {m: dx(m, "systemctl", "is-active", "nca")[1].strip() for m in MACHINES}
    check("step 2: every daemon is stopped before the install", all(v == "inactive" for v in active.values()), states=active)
    stopped = collect_all("s2-stopped", cluster=False)
    same = {m: wl(stopped["machines"][m], "workload") == wl(before["machines"][m], "workload")
            and len(wl(before["machines"][m], "workload")) > 0 for m in MACHINES}
    check("step 2: workload containers keep running while all daemons are stopped", all(same.values()), per_machine=same)
    placed = {m: place_binary(m, ARGS.patch_bin) for m in MACHINES}
    note("step 2 placed", placed=placed)
    check("step 2: the patch build is a new file on all three and `nca version` says 1.2.6",
          all(len(p.get("out", [])) >= 3 and p["out"][0].split()[1] != p["out"][1].split()[1] and p["out"][-1].startswith("nca 1.2.6")
              for p in placed.values()), placed={m: p.get("out") for m, p in placed.items()})
    wait_load("step 2 (start all)")
    since = now_utc("m1")
    started, writes = {}, {}
    up0, l0 = uptime(), load()
    t0 = time.monotonic()
    starts = [threading.Thread(target=lambda m=m: started.__setitem__(m, timed(m, "nca", "start"))) for m in MACHINES]
    for th in starts:
        th.start()
    writers = [threading.Thread(target=write_loop, args=("s2", m, t0, writes)) for m in MACHINES]
    for th in writers:
        th.start()
    for th in starts:
        th.join()
    returned = time.monotonic() - t0
    running = {}
    waiters = [threading.Thread(target=lambda m=m: running.__setitem__(m, wait_running(m, t0))) for m in MACHINES]
    for th in waiters:
        th.start()
    for th in waiters + writers:
        th.join()
    up1 = uptime()
    note("step 2 start all", starts=started, returned_after_s=round(returned, 3),
         running_after_s={k: v and round(v, 2) for k, v in running.items()}, writes=writes, uptime_start=up0, uptime_end=up1)
    RESULTS["timings"].append({"step": 2, "starts": started, "return_s": returned, "running_s": running, "writes": writes,
                               "uptime_start": up0, "uptime_end": up1, "W": W})
    check("step 2: nca start exits 0 on all three and every daemon reports running with the cluster id",
          all(r["rc"] == 0 for r in started.values()) and all(running.get(m) is not None for m in MACHINES),
          running_after_s={k: v and round(v, 2) for k, v in running.items()}, uptime=up0)
    for via in MACHINES:
        r = writes.get(via, {})
        check(f"step 2: 9 a write through {via} succeeds within the leader wait {W} s of the first start command",
              r.get("ok") and r["seconds_from_command"] <= W, seconds_from_command=r.get("seconds_from_command"),
              attempts=r.get("attempts"), load_start=l0, load_end=r.get("load"), errors=writes.get(f"{via}_errors", [])[:3])
    healed = wait_healthy(APPS)
    check("step 2: cluster healthy again (3 machines active, 3 voters, every pod ready)", healed is not None,
          seconds=healed and round(healed, 1))
    time.sleep(10)
    after = collect_all("s2-after")
    versions = {m: version_on(m) for m in MACHINES}
    check("step 2: every machine runs the patch build (version 1.2.6, daemon from the new inode)",
          all(v.startswith("nca 1.2.6") for v in versions.values())
          and all(after["machines"][m].get("unit", {}).get("exe", "").split()[1:2] == [after["machines"][m]["unit"].get("binary_inode")]
                  for m in MACHINES), versions=versions, exe={m: after["machines"][m].get("unit", {}).get("exe") for m in MACHINES})
    lines = {m: journal(m, since) for m in MACHINES}
    note("step 2 journal", lines=lines)
    check("step 2: the changed log line is in the journal of every machine, with version 1.2.6",
          all(any(PATCH_LINE in x and "1.2.6" in x for x in lines[m]) for m in MACHINES),
          lines={m: [x for x in v if "starting" in x][:1] for m, v in lines.items()})
    compare(before, after, "step 2", 2)
    # The readings made while every daemon was stopped hold no API answers: machines only.
    compare(stopped, after, "step 2 (read while stopped, against after)", 2, cluster=False)


def main():
    os.makedirs(OUT, exist_ok=True)
    RESULTS["meta"] = {"prefix": PREFIX, "product_sha256": sha(open(PRODUCT_BIN, "rb").read()),
                       "patch_bin": ARGS.patch_bin, "patch_sha256": sha(open(ARGS.patch_bin, "rb").read()), "steps": STEPS,
                       "uptime_start": uptime()}
    note("run start", meta=RESULTS["meta"])
    RESULTS["host"] = host_facts()
    note("the machines", facts=RESULTS["host"], nca={m: version_on(m) for m in MACHINES})
    cfg = json.loads(dx("m1", "cat", "/etc/nca/config.json")[1])
    W = max(cfg["propose_timeout"]["secs"], 2 * cfg["election_timeout_max"]["secs"])
    note("leader wait from /etc/nca/config.json", propose_timeout=cfg["propose_timeout"],
         election_timeout_max=cfg["election_timeout_max"], W=W)
    try:
        setup()
        b0 = collect_all("baseline-a")
        time.sleep(15)
        b1 = collect_all("baseline-b")
        compare(b0, b1, "baseline (no change, 15 s apart)", 1)
        if "1" in STEPS:
            try:
                step1(W)
            except Exception as e:  # noqa: BLE001
                import traceback
                print(scrub(traceback.format_exc()), flush=True)
                check("step 1 ran to its end", False, error=scrub(f"{type(e).__name__}: {e}"))
        if "2" in STEPS:
            try:
                step2(W)
            except Exception as e:  # noqa: BLE001
                import traceback
                print(scrub(traceback.format_exc()), flush=True)
                check("step 2 ran to its end", False, error=scrub(f"{type(e).__name__}: {e}"))
    finally:
        RESULTS["meta"]["uptime_end"] = uptime()
        required = [x for x in RESULTS["checks"] if x["required"]]
        bad = [x for x in required if not x["ok"]]
        print(f"SUMMARY required checks failing {len(bad)} of {len(required)}")
        for x in bad:
            print(scrub(f"  FAIL {x['name']}"))
        print(f"uptime at the end: {uptime()}")
        save()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
