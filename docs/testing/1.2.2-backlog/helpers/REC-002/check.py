#!/usr/bin/env python3
"""REC-002 live check: a replaced `nca` binary keeps workloads and state.

    check.py OUT_DIR [--steps 1,2] [--patch-bin PATH] [--no-deploy]

Cluster: `live prepare && live enroll` (4 machines: controllers m1 m2 m4, worker m3), product binary
~/nca123/rel/nca-b1112ce3. Run on the WSL host, standard library plus the SDK of this clone.

EXPECTATIONS, FIXED BEFORE THE RUN (the comparison of every item; nothing is loosened afterwards)

Items, read on every machine before and after each step (`collect_machine`) and from the SDK
(`collect_cluster`):
  I1 workload containers: the containers of the machine's own Docker that carry the label
     `nca.alloc`. Equal as sets of (full container id, State.StartedAt, State.Pid, RestartCount,
     State.Status). No container added, none missing. By design nothing changes.
  I1h helper containers (`nca-caddy`, `nca-caddy-dns`, anything else without `nca.alloc`): the same
     tuple comparison, reported apart (not part of the criterion).
  I2 machine ids: identity `machine_id` of the machine's local.db equal; the ids of `machines.list()`
     equal as sets; `install_id` and `cluster_id` equal.
  I3 machine certificate: sha-256 fingerprint of the DER of local.db identity `cert.pem` equal; also
     sha-256 of `key.pem`, `ca.pem`, `worker_ca.pem` equal (hashes only, never printed in full).
     The certificate a controller presents on 7400 is read as well; it joins the criterion only when
     it equals `cert.pem` at the baseline, otherwise it is reported apart.
  I4 address block: identity `block` equal; `machine.block` in state.db equal (controllers); the
     `addresses` of every pod equal.
  I5 cached view (local.db table `view`): `body` parsed as JSON equal in every part except the paths
     named here: `cursor` and `endpoints_at` (must not be lower, they move with committed events),
     `extra.leader` (may change only when the cluster's leader changed), `sections_hash` and
     `reach_hash` (derived hashes; may change only when `extra.leader` changed), and
     `record.info.daemon_version` (changes by design in step 2 only: 1.2.2 to 1.2.3). The column
     `confirmed_at` (time a voter last confirmed the view) must not be lower. Every other part,
     `machine`, `settings`, `record` (rest), `allocations`, `secrets`, `endpoints`, `connections`,
     `routes`, `peers`, `extra` (rest), is equal.
  I6 `apps.list()` (every field, `plain()` of each App with its version) equal; `apps.history(id)` of
     every app (every Revision in full, `plain()`) equal; `apps.pods(id)`: id, app_id, slot,
     machine_id, generation, image, state, ready, addresses equal (cpu_usage, memory_usage and
     created_at are read as well but not compared: usage moves, and the others are equal by the rest);
     `machines.list()`: id, address, role, ingress, labels, architecture, state, resources
     (capacity, allocatable, allocated, available) equal. Expected to change by design and compared as
     named: `last_seen` (not lower), `raft_role` (any), `daemon_version` (equal in step 1, 1.2.3 on
     all four machines in step 2, when the machine record carries it).
  I7 log and state (controllers, read with `sqlite3 -readonly` in the machine): raft.db `log`
     (idx, term, sha-256 of entry): every entry up to the last index before the step is present with
     the same term and bytes (prefix equal); terms never decrease with idx; the list of distinct
     terms before is a prefix of the list after (terms may be added: an election after a restart);
     meta `sm_membership` membership (the voter group) equal; meta `committed` and `sm_applied`
     indexes not lower; `status.voter_ids` equal as sets. state.db: sha-256 over the rows of
     `resource`, `revision_v2` (the history of every app), `app_decl`, `cluster_config`,
     `cron_protocol`, `machine` (id, install_id, state, joined, block) and `allocation` (instance,
     machine, generation, state, cpu_milli, memory_bytes, digest, ip, allocated_at) equal,
     `state_meta.state_format` equal (3), the `applied` index not lower. The probe writes of this check are secrets
     (`rec002-*`): they appear only in new log entries, in `revision` of the cluster status (not
     lower) and in no compared table.
  I8 a write: `secrets.set("rec002-<tag>-<n>", "probe")`, repeated every 0.25 s with a 4 s client
     timeout until it is answered, from the moment the daemon command is issued (the stricter clock;
     the clock from the return of the command is reported too). W is the leader wait of the daemon's
     configuration: max(propose_timeout, 2 * election_timeout_max) read from /etc/nca/config.json
     (10 s). Step 1: through another controller, and through the restarted machine itself when it is
     a controller. Step 2: through each of the three controllers, from the first `nca start`; every
     one of the three must succeed within W.
  Every timing is printed with the host's load average.

Each machine has at least 3 Ready instances immediately before each step (checked on `apps.pods`).
Step 1, per machine, one at a time (non-leader controllers, the worker, the leader last): a new file
(new inode) with the same bytes replaces /usr/local/bin/nca (`cp` to a temporary name and `mv -f`, as
`cargo install` does), `nca install`, then `nca restart`.
Step 2: `nca stop` on all four, the patch build placed as a new file on all four, then `nca start` on
all four at once. `nca install` is not run in step 2: it starts the unit by itself (see
daemon/src/install.rs `install_async`), which would not be "start all" after the placement; it
changes nothing else when the unit text is the same (the unit text only names the binary path).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--steps", default="1,2")
ap.add_argument("--patch-bin", default=os.path.expanduser("~/nca123/rel/mut-REC-002-patch"))
ap.add_argument("--no-deploy", action="store_true")
ARGS = ap.parse_args()
OUT = ARGS.out
STEPS = [s for s in ARGS.steps.split(",") if s]
PRODUCT_BIN = os.environ.get("NCA_BIN", os.path.expanduser("~/nca123/rel/nca-b1112ce3"))

MACHINES = ["m1", "m2", "m3", "m4"]
N_MACHINES = 4   # smoke.py sets 1 for a single machine
N_VOTERS = 3
CTRL = ["m1", "m2", "m4"]
MID = {m: f"{int(m[1:]):016d}" for m in MACHINES}
REG = f"{live.SUBNET}.29:5000"
IMG = f"{REG}/live/busybox:stable"
HTTPD = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
DATA = "/var/lib/nca"
RESULTS = {"checks": [], "timeline": [], "snapshots": {}, "timings": []}
T0 = time.monotonic()
KEY = None
CLIENTS = {}
HASHED = ("resource", "revision", "machine", "allocation", "revision_v2", "app_decl", "cluster_config", "cron_protocol")
IDENT_KEYS = ["machine_id", "install_id", "cluster_id", "block", "advertise", "data_format", "cert.pem", "key.pem",
              "ca.pem", "worker_ca.pem"]


def load():
    return open("/proc/loadavg").read().split()[0]


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s load {load()}] {text}", flush=True)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"name": name, "ok": bool(ok), "required": required, "t": time.time(), **data})
    detail = " ".join(f"{k}={json.dumps(v, default=str)[:300]}" for k, v in data.items())
    print(f"CHECK [{'req' if required else 'info'}] {name}: {'PASS' if ok else 'FAIL'} {detail}".rstrip(), flush=True)
    return bool(ok)


def note(name, **data):
    RESULTS["timeline"].append({"name": name, "t": time.time(), "load": load(), **data})
    say(f"NOTE {name} " + " ".join(f"{k}={json.dumps(v, default=str)[:300]}" for k, v in data.items()))


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, default=str)


def dx(m, *cmd, timeout=120, input=None):
    r = subprocess.run(["docker", "exec", "-i", live.container(m), *cmd], input=input, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def sha(b):
    return hashlib.sha256(b if isinstance(b, bytes) else b.encode()).hexdigest()


def client(m, timeout="8s"):
    k = (threading.get_ident(), m, timeout)
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout=timeout)
    return CLIENTS[k]


def api(fn, order=CTRL, timeout="8s"):
    err = None
    for m in order:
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
        d = plain(o.to_dict())
        extra = {k: plain(v) for k, v in vars(o).items() if k in ("version", "incarnation", "paused")} if hasattr(o, "__dict__") else {}
        for k in ("version", "incarnation", "paused"):
            if k not in extra and hasattr(o, k):
                extra[k] = plain(getattr(o, k))
        return {"to_dict": d, **extra}
    import dataclasses
    if dataclasses.is_dataclass(o):
        return {f.name: plain(getattr(o, f.name)) for f in dataclasses.fields(o)}
    if hasattr(o, "value"):
        return plain(o.value)
    return repr(o)


# ------------------------------------------------------------------------------------ collection

SCRIPT = r"""
echo '##CONTAINERS'; ids=$(docker ps -a -q --no-trunc 2>/dev/null); [ -z "$ids" ] || docker inspect $ids
echo '##IDENT'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/local.db "select key, hex(value) from identity where key in ('machine_id','install_id','cluster_id','block','advertise','data_format','cert.pem','key.pem','ca.pem','worker_ca.pem')"
echo '##VIEW'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/local.db "select cursor, ifnull(confirmed_at,''), hex(body) from view"
if [ -f /var/lib/nca/raft.db ]; then
echo '##LOG'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/raft.db "select idx, term, hex(entry) from log order by idx"
echo '##RAFTMETA'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/raft.db "select key, hex(value) from meta"
echo '##S_RESOURCE'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select kind, app, name, hex(spec), generation, version from resource order by 1,2,3"
echo '##S_REVISION'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select id, hex(blueprint), created_at from revision order by id"
echo '##S_MACHINE'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select id, install_id, state, joined, block from machine order by id"
echo '##S_ALLOCATION'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select instance, machine, generation, state, cpu_milli, memory_bytes, digest, ip, allocated_at from allocation order by instance, generation, allocated_at"
echo '##S_REVISION_V2'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select kind, resource_id, revision, hex(spec), hex(resolved_images), created_at from revision_v2 order by 1,2,3"
echo '##S_APP_DECL'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select app, incarnation, hex(declared), hex(normalized_hash), hex(resolved_images), revision from app_decl order by app"
echo '##S_CLUSTER_CONFIG'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select key, value from cluster_config order by key"
echo '##S_CRON_PROTOCOL'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select id, activated_at, ifnull(sweep_app,''), ifnull(sweep_name,'') from cron_protocol"
echo '##S_APPLIED'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select * from applied"
echo '##S_FORMAT'; sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db "select key, value from state_meta where key='state_format'"
fi
echo '##UNIT'; systemctl show nca -p MainPID -p ActiveState -p SubState -p NRestarts -p ExecMainStartTimestampMonotonic
pid=$(systemctl show nca -p MainPID --value); [ "$pid" != 0 ] && { echo "exe_inode $(stat -L -c %i /proc/$pid/exe 2>/dev/null) $(readlink /proc/$pid/exe 2>/dev/null)"; }
echo "binary_inode $(stat -c %i /usr/local/bin/nca)"; sha256sum /usr/local/bin/nca; sha256sum /etc/systemd/system/nca.service /etc/nca/config.json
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


def der_fingerprint(pem):
    r = subprocess.run(["openssl", "x509", "-noout", "-fingerprint", "-sha256"], input=pem, capture_output=True, text=True)
    return r.stdout.strip().split("=", 1)[-1] if r.returncode == 0 else f"error: {r.stderr.strip()}"


def presented_fingerprint(m):
    try:
        s = subprocess.run(["openssl", "s_client", "-connect", f"{live.ip_of(m)}:7400"], input="", capture_output=True, text=True, timeout=15)
        r = subprocess.run(["openssl", "x509", "-noout", "-fingerprint", "-sha256"], input=s.stdout, capture_output=True, text=True)
        return r.stdout.strip().split("=", 1)[-1] if r.returncode == 0 else f"error: {r.stderr.strip()[:80]}"
    except Exception as e:  # noqa: BLE001
        return f"error: {type(e).__name__}"


def collect_machine(m):
    t = time.time()
    rc, so, se = dx(m, "sh", "-s", input=SCRIPT, timeout=180)
    sec = sections(so)
    d = {"t": t, "rc": rc, "stderr": se.strip()[:300]}
    rows = []
    for c in json.loads("\n".join(sec.get("CONTAINERS", [])) or "[]"):
        labels = c["Config"].get("Labels") or {}
        kind = "workload" if "nca.alloc" in labels else "helper"
        rows.append({"id": c["Id"], "name": c["Name"].lstrip("/"), "kind": kind, "alloc": labels.get("nca.alloc"),
                     "status": c["State"]["Status"], "started_at": c["State"]["StartedAt"], "pid": c["State"]["Pid"],
                     "restarts": c["RestartCount"]})
    d["containers"] = sorted(rows, key=lambda r: r["id"])
    ident = {}
    for line in sec.get("IDENT", []):
        k, h = line.split("|", 1)
        ident[k] = bytes.fromhex(h)
    d["identity"] = {k: (v.decode() if k in ("machine_id", "install_id", "cluster_id", "block", "advertise", "data_format") else None)
                     for k, v in ident.items()}
    d["identity"]["cert_fingerprint"] = der_fingerprint(ident["cert.pem"].decode()) if "cert.pem" in ident else None
    for k in ("key.pem", "ca.pem", "worker_ca.pem", "cert.pem"):
        d["identity"][k + "_sha256"] = sha(ident[k]) if k in ident else None
    view = [ln for ln in sec.get("VIEW", []) if ln]
    if view:
        cur, conf, h = view[0].split("|", 2)
        body = bytes.fromhex(h).decode()
        d["view"] = {"cursor": int(cur), "confirmed_at": int(conf) if conf else None, "body": json.loads(body), "body_sha256": sha(body)}
    if "LOG" in sec:
        log = []
        for line in sec["LOG"]:
            if line:
                i, term, h = line.split("|", 2)
                log.append((int(i), int(term), sha(bytes.fromhex(h))))
        d["log"] = log
        meta = {}
        for line in sec.get("RAFTMETA", []):
            if line:
                k, h = line.split("|", 1)
                raw = bytes.fromhex(h)
                try:
                    meta[k] = json.loads(raw)
                except ValueError:
                    meta[k] = {"sha256": sha(raw), "len": len(raw)}
        d["raft_meta"] = meta
        d["state_hashes"] = {n: sha("\n".join(sec.get(f"S_{n.upper()}", []))) for n in HASHED}
        d["state_rows"] = {n: len([x for x in sec.get(f"S_{n.upper()}", []) if x]) for n in HASHED}
        d["state_applied"] = [ln for ln in sec.get("S_APPLIED", []) if ln]
        d["state_machine_blocks"] = {ln.split("|")[0]: ln.split("|")[4] for ln in sec.get("S_MACHINE", []) if ln}
        d["state_format"] = [ln for ln in sec.get("S_FORMAT", []) if ln]
    unit = {}
    for line in sec.get("UNIT", []):
        if "=" in line:
            k, v = line.split("=", 1)
            unit[k] = v
        elif line.startswith("exe_inode"):
            unit["exe"] = line
        elif line.startswith("binary_inode"):
            unit["binary_inode"] = line.split()[1]
        elif "  " in line:
            h, p = line.split("  ", 1)
            unit["sha256 " + p.strip()] = h
    d["unit"] = unit
    if m in CTRL:
        d["tls_presented"] = presented_fingerprint(m)
    return d


def collect_cluster():
    def read(c):
        apps = sorted(c.apps.list(), key=lambda a: a.id)
        out = {"apps": [plain(a) for a in apps], "history": {}, "pods": {}}
        for a in apps:
            out["history"][a.id] = [plain(r) for r in c.apps.history(a.id)]
            pods = []
            for p in c.apps.pods(a.id):
                pods.append({"id": p.id, "app_id": p.app_id, "slot": p.slot, "machine_id": p.machine_id, "generation": p.generation,
                             "image": p.image, "state": p.state, "ready": p.ready, "addresses": sorted(p.addresses)})
            out["pods"][a.id] = sorted(pods, key=lambda p: p["id"])
        ms = []
        for mm in c.machines.list():
            r = plain(mm.resources)
            ms.append({"id": mm.id, "address": mm.address, "role": mm.role, "ingress": mm.ingress, "labels": mm.labels,
                       "architecture": mm.architecture, "state": mm.state, "resources": r,
                       "last_seen": plain(mm.last_seen), "raft_role": mm.raft_role, "daemon_version": mm.daemon_version})
        out["machines"] = sorted(ms, key=lambda x: x["id"])
        st = c.status()
        out["status"] = {"leader_id": st.leader_id, "voter_ids": sorted(st.voter_ids), "quorum": st.quorum_available,
                         "revision": st.revision, "machine_count": st.machine_count, "app_count": st.app_count, "pod_count": st.pod_count}
        return out
    d = api(read)
    # the same lists through every controller
    d["by_controller"] = {}
    for m in CTRL:
        try:
            c = client(m)
            d["by_controller"][m] = {"apps": sha(json.dumps([plain(a) for a in sorted(c.apps.list(), key=lambda a: a.id)], sort_keys=True)),
                                     "history": sha(json.dumps({a.id: [plain(r) for r in c.apps.history(a.id)] for a in c.apps.list()}, sort_keys=True))}
        except Exception as e:  # noqa: BLE001
            d["by_controller"][m] = {"error": f"{type(e).__name__}: {e}"[:200]}
    return d


def collect_all(tag):
    snap = {"tag": tag, "t": time.time(), "load": load(), "machines": {}}
    for m in MACHINES:
        try:
            snap["machines"][m] = collect_machine(m)
        except Exception as e:  # noqa: BLE001
            snap["machines"][m] = {"error": f"{type(e).__name__}: {e}"[:300]}
    try:
        snap["cluster"] = collect_cluster()
    except Exception as e:  # noqa: BLE001
        snap["cluster"] = {"error": f"{type(e).__name__}: {e}"[:300]}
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


def compare(b, a, tag, step, only=None):
    """Every item of the header, `b` before and `a` after. `only`: machines to judge (default all)."""
    ok_all = True

    def ck(name, ok, **kw):
        nonlocal ok_all
        ok_all &= bool(ok)
        check(f"{tag}: {name}", ok, **kw)

    cl_b, cl_a = b.get("cluster", {}), a.get("cluster", {})
    leader_changed = (cl_b.get("status") or {}).get("leader_id") != (cl_a.get("status") or {}).get("leader_id")
    for m in (only or MACHINES):
        mb, ma = b["machines"].get(m, {}), a["machines"].get(m, {})
        if "error" in mb or "error" in ma or "containers" not in ma:
            ck(f"{m}: both snapshots were read", False, before=mb.get("error"), after=ma.get("error"))
            continue
        wb, wa = wl(mb, "workload"), wl(ma, "workload")
        ck(f"{m}: I1 workload containers equal in id, StartedAt, pid, restarts, state", wb == wa and len(wb) > 0,
           before=len(wb), after=len(wa), missing=[x[0][:12] for x in wb if x not in wa], added=[x[0][:12] for x in wa if x not in wb])
        hb, ha = wl(mb, "helper"), wl(ma, "helper")
        check(f"{tag}: {m}: I1h helper containers equal (reported apart)", hb == ha, required=False, before=[(r["name"]) for r in mb["containers"] if r["kind"] == "helper"], same=hb == ha,
              changed=[x[0][:12] for x in hb if x not in ha])
        ib, ia = mb["identity"], ma["identity"]
        for k in ("machine_id", "install_id", "cluster_id"):
            ck(f"{m}: I2 {k} equal", ib.get(k) == ia.get(k) and ib.get(k), value=ib.get(k))
        ck(f"{m}: I3 machine certificate fingerprint equal", ib.get("cert_fingerprint") == ia.get("cert_fingerprint") and not str(ib.get("cert_fingerprint")).startswith("error"),
           before=ib.get("cert_fingerprint"), after=ia.get("cert_fingerprint"))
        for k in ("key.pem", "ca.pem", "worker_ca.pem"):
            ck(f"{m}: I3 {k} sha-256 equal", ib.get(k + "_sha256") == ia.get(k + "_sha256") and ib.get(k + "_sha256"))
        ck(f"{m}: I4 identity block equal", ib.get("block") == ia.get("block") and ib.get("block"), before=ib.get("block"), after=ia.get("block"))
        ck(f"{m}: I2 data_format equal and 3", ib.get("data_format") == ia.get("data_format") == "3", before=ib.get("data_format"), after=ia.get("data_format"))
        if m in CTRL:
            pb, pa = mb.get("tls_presented"), ma.get("tls_presented")
            joins = pb == ib.get("cert_fingerprint")
            check(f"{tag}: {m}: I3 certificate presented on 7400 equal", pb == pa, required=joins, before=pb, after=pa, equals_cert_pem_at_baseline=joins)
        # I5 view
        vb, va = mb.get("view"), ma.get("view")
        if not vb or not va:
            ck(f"{m}: I5 cached view present", False)
        else:
            drop = {"cursor", "endpoints_at", "sections_hash", "reach_hash"}
            if leader_changed:
                drop.add("extra.leader")
            if step == 2:
                drop.add("record.info.daemon_version")
            sb, sa = strip(vb["body"], "", drop), strip(va["body"], "", drop)
            diffs = sorted(k for k in set(sb) | set(sa) if sb.get(k) != sa.get(k))
            ck(f"{m}: I5 cached view equal outside the named paths", sb == sa, differing_top_level_parts=diffs)
            ck(f"{m}: I5 view cursor and endpoints_at and confirmed_at not lower",
               va["cursor"] >= vb["cursor"] and (va["body"].get("endpoints_at") or 0) >= (vb["body"].get("endpoints_at") or 0)
               and (va["confirmed_at"] or 0) >= (vb["confirmed_at"] or 0),
               cursor=[vb["cursor"], va["cursor"]], endpoints_at=[vb["body"].get("endpoints_at"), va["body"].get("endpoints_at")],
               confirmed_at=[vb["confirmed_at"], va["confirmed_at"]])
            if not leader_changed:
                check(f"{tag}: {m}: I5 derived hashes sections_hash and reach_hash unchanged when the leader did not change (reported)",
                      vb["body"].get("sections_hash") == va["body"].get("sections_hash") and vb["body"].get("reach_hash") == va["body"].get("reach_hash"), required=False)
            if step == 2:
                check(f"{tag}: {m}: view record daemon_version after the step (reported)", True, required=False,
                      before=get_path(vb["body"], "record.info.daemon_version"), after=get_path(va["body"], "record.info.daemon_version"))
        if m in CTRL:
            lb, la = mb.get("log", []), ma.get("log", [])
            last = lb[-1][0] if lb else -1
            pref = [x for x in la if x[0] <= last]
            ck(f"{m}: I7 log entries up to index {last} present with the same term and bytes", lb == pref and len(lb) > 0, before=len(lb), after_same_range=len(pref), after_total=len(la))
            terms_b = [t for i, (_, t, _) in enumerate(lb) if i == 0 or lb[i - 1][1] != t]
            terms_a = [t for i, (_, t, _) in enumerate(la) if i == 0 or la[i - 1][1] != t]
            ck(f"{m}: I7 term history before is a prefix of the one after, terms never decrease", terms_a[:len(terms_b)] == terms_b and terms_a == sorted(terms_a),
               before=terms_b, after=terms_a)
            kb, ka = mb["raft_meta"], ma["raft_meta"]
            mem_b = (kb.get("sm_membership") or {}).get("membership", kb.get("sm_membership"))
            mem_a = (ka.get("sm_membership") or {}).get("membership", ka.get("sm_membership"))
            ck(f"{m}: I7 voter group (sm_membership) equal", mem_b == mem_a and mem_b is not None, before=mem_b, after=mem_a)
            for key in ("committed", "sm_applied"):
                ib_ = (kb.get(key) or {}).get("index")
                ia_ = (ka.get(key) or {}).get("index")
                ck(f"{m}: I7 {key} index not lower", ib_ is not None and ia_ is not None and ia_ >= ib_, before=ib_, after=ia_)
            ck(f"{m}: I7 state.db rows of resource, machine, allocation, revision_v2 (history), app_decl, cluster_config, cron_protocol equal (sha-256)", mb["state_hashes"] == ma["state_hashes"],
               before=mb["state_rows"], after=ma["state_rows"], differing=[k for k in mb["state_hashes"] if mb["state_hashes"][k] != ma["state_hashes"].get(k)])
            ab = [int(x.split("|")[1]) for x in mb["state_applied"]]
            aa = [int(x.split("|")[1]) for x in ma["state_applied"]]
            ck(f"{m}: I7 state.db applied index not lower", bool(ab) and bool(aa) and aa[0] >= ab[0], before=ab, after=aa)
            ck(f"{m}: I4 machine.block in state.db equal", mb["state_machine_blocks"] == ma["state_machine_blocks"], before=mb["state_machine_blocks"])
            ck(f"{m}: I7 state_format equal and 3", mb["state_format"] == ma["state_format"] == ["state_format|3"], before=mb["state_format"], after=ma["state_format"])
    # cluster-wide
    if "error" in cl_b or "error" in cl_a:
        ck("cluster reads through the SDK", False, before=cl_b.get("error"), after=cl_a.get("error"))
        return ok_all
    ck("I6 apps.list() identical (every field)", cl_b["apps"] == cl_a["apps"], apps=[a.get("to_dict", {}).get("id") for a in cl_a["apps"]])
    hist_eq = {k: cl_b["history"].get(k) == cl_a["history"].get(k) for k in set(cl_b["history"]) | set(cl_a["history"])}
    ck("I6 apps.history(app_id) identical for every app", all(hist_eq.values()) and len(hist_eq) > 0,
       revisions={k: len(v) for k, v in cl_a["history"].items()}, unequal=[k for k, v in hist_eq.items() if not v])
    ck("I6 apps.pods subset equal (id, slot, machine, generation, image, state, ready, addresses)", cl_b["pods"] == cl_a["pods"],
       pods=sum(len(v) for v in cl_a["pods"].values()))
    ck("I4 pod addresses equal", {k: [p["addresses"] for p in v] for k, v in cl_b["pods"].items()} == {k: [p["addresses"] for p in v] for k, v in cl_a["pods"].items()})
    names = ("id", "address", "role", "ingress", "labels", "architecture", "state", "resources")
    mb_ = [{k: x[k] for k in names} for x in cl_b["machines"]]
    ma_ = [{k: x[k] for k in names} for x in cl_a["machines"]]
    ck("I2 machines.list() ids equal", [x["id"] for x in mb_] == [x["id"] for x in ma_] and len(mb_) == N_MACHINES, ids=[x["id"] for x in ma_])
    ck("I6 machines.list() fields equal (id, address, role, ingress, labels, architecture, state, resources)", mb_ == ma_)
    lsb = {x["id"]: x["last_seen"] for x in cl_b["machines"]}
    lsa = {x["id"]: x["last_seen"] for x in cl_a["machines"]}
    ck("I6 last_seen not lower", all((lsa[k] or "") >= (lsb[k] or "") for k in lsb))
    dvb = {x["id"]: x["daemon_version"] for x in cl_b["machines"]}
    dva = {x["id"]: x["daemon_version"] for x in cl_a["machines"]}
    if step == 1:
        ck("I6 daemon_version of every machine equal in step 1", dvb == dva, before=dvb, after=dva)
    else:
        check(f"{tag}: I6 daemon_version of every machine is 1.2.3 after step 2 (when the record carries it)", set(dva.values()) == {"1.2.3"}, required=False, before=dvb, after=dva)
    sb_, sa_ = cl_b["status"], cl_a["status"]
    ck("I7 voter_ids equal (status)", sb_["voter_ids"] == sa_["voter_ids"] and len(sb_["voter_ids"]) == N_VOTERS, before=sb_["voter_ids"], after=sa_["voter_ids"])
    ck("I7 quorum available, revision not lower", sa_["quorum"] and sa_["revision"] >= sb_["revision"], before=sb_["revision"], after=sa_["revision"], leader=[sb_["leader_id"], sa_["leader_id"]])
    ck("I6 the same apps and history through each controller", len({json.dumps(v, sort_keys=True) for v in cl_a["by_controller"].values()}) == 1 and not any("error" in v for v in cl_a["by_controller"].values()),
       by_controller=cl_a["by_controller"])
    return ok_all


# ------------------------------------------------------------------------------------ cluster actions

def leader_machine():
    st = api(lambda c: c.status())
    return {v: k for k, v in MID.items()}.get(st.leader_id)


def healthy(apps_expected):
    def f(c):
        ms = c.machines.list()
        st = c.status()
        if len(ms) != N_MACHINES or any(m.state != "active" for m in ms) or len(st.voter_ids) != N_VOTERS or not st.quorum_available or not st.leader_id:
            return False
        for a, n in apps_expected.items():
            ps = c.apps.pods(a)
            if len(ps) != n or not all(p.ready and p.state == "ready" for p in ps):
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


def ready_per_machine():
    def f(c):
        out = {m: 0 for m in MACHINES}
        inv = {v: k for k, v in MID.items()}
        for a in APPS:
            for p in c.apps.pods(a):
                if p.ready and p.state == "ready" and p.machine_id in inv:
                    out[inv[p.machine_id]] += 1
        return out
    return api(f)


def place_binary(m, src_host_path):
    """A new file (new inode) with the bytes of `src_host_path` replaces /usr/local/bin/nca, as cargo install does."""
    r = subprocess.run(["docker", "cp", src_host_path, f"{live.container(m)}:/usr/local/bin/.nca.rec002"], capture_output=True, text=True)
    if r.returncode:
        return {"error": r.stderr.strip()}
    _, so, _ = dx(m, "sh", "-c", "chmod 755 /usr/local/bin/.nca.rec002; echo before_inode $(stat -c %i /usr/local/bin/nca) $(sha256sum < /usr/local/bin/nca | cut -c1-64); "
                  "mv -f /usr/local/bin/.nca.rec002 /usr/local/bin/nca; echo after_inode $(stat -c %i /usr/local/bin/nca) $(sha256sum < /usr/local/bin/nca | cut -c1-64); nca --version")
    return {"out": so.strip().splitlines()}


def timed(m, *cmd, timeout=120):
    t = time.monotonic()
    rc, so, se = dx(m, *cmd, timeout=timeout)
    return {"rc": rc, "out": so.strip()[:400], "err": se.strip()[:400], "seconds": round(time.monotonic() - t, 3)}


def status_running(m):
    rc, so, se = dx(m, "nca", "status", "--json", timeout=20)
    if rc:
        return False
    try:
        d = json.loads(so)
        return d.get("daemon") == "running" and bool(d["local"].get("cluster_id"))
    except Exception:  # noqa: BLE001
        return False


def wait_running(m, t0, limit=60):
    while time.monotonic() - t0 < limit:
        if status_running(m):
            return time.monotonic() - t0
        time.sleep(0.2)
    return None


def write_loop(tag, via, t0, results, limit=60.0):
    n = 0
    while time.monotonic() - t0 < limit:
        n += 1
        t_try = time.monotonic()
        try:
            c = client(via, "4s")
            c.secrets.set(f"rec002-{tag}-{via}-{n}", "probe")
            results[via] = {"ok": True, "seconds_from_command": round(time.monotonic() - t0, 3), "attempts": n, "load": load()}
            return
        except Exception as e:  # noqa: BLE001
            results.setdefault(f"{via}_errors", []).append((round(t_try - t0, 2), f"{type(e).__name__}: {e}"[:120]))
        time.sleep(0.25)
    results[via] = {"ok": False, "attempts": n, "load": load()}


def journal(m, since_ts):
    rc, so, se = dx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso", "--utc", "--since", since_ts + " UTC", timeout=60)
    return [ln for ln in so.splitlines() if "nca daemon" in ln or "version" in ln.lower()][:12]


# ------------------------------------------------------------------------------------ the run

APPS = {}


def setup():
    c = client("m1")
    for m in MACHINES:
        rc, so, se = dx("m1", "nca", "machine", "label", MID[m], f"rec002={m}")
        check(f"setup: machine {m} labelled rec002={m}", rc == 0, out=(so + se).strip()[:100])
    specs = []
    for m in MACHINES:
        specs.append(App(f"pin-{m}", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=3, requires={"rec002": m}))
    specs.append(App("web", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=4))
    specs.append(App("api", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=2))
    d = c.deploy(*specs)
    note("deployed", deployment=d.id)
    APPS.update({f"pin-{m}": 3 for m in MACHINES}); APPS.update({"web": 4, "api": 2})
    check("setup: first deploy ready", wait_healthy(APPS, 300) is not None)
    # more revisions of web and api: scale changes (no rolling update)
    c.deploy(App("web", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=5))
    c.deploy(App("web", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=6))
    c.deploy(App("api", image=IMG, command=["sh", "-c", HTTPD], port=8080, health="/", reserved_cpu=0.1, reserved_memory="32Mi", scale=3))
    APPS.update({"web": 6, "api": 3})
    check("setup: revisions ready", wait_healthy(APPS, 300) is not None)


def precondition(tag):
    r = ready_per_machine()
    check(f"{tag}: each machine has at least 3 Ready instances immediately before", all(v >= 3 for v in r.values()), ready=r)
    return r


def step1(W):
    base = collect_all("s1-start")
    leader = leader_machine()
    order = [m for m in CTRL if m != leader] + ["m3", leader]
    note("step 1 order", order=order, leader=leader)
    prev = base
    for m in order:
        before = collect_all(f"s1-{m}-before")
        precondition(f"step 1 {m}")
        placed = place_binary(m, PRODUCT_BIN)
        unit_before = before["machines"][m]["unit"]
        inst = timed(m, "nca", "install")
        after_install = collect_machine(m)
        note(f"step 1 {m} placed and installed", placed=placed, install=inst, unit_pid_before=unit_before.get("MainPID"),
             unit_pid_after_install=after_install["unit"].get("MainPID"), exe_before=unit_before.get("exe"), exe_after_install=after_install["unit"].get("exe"),
             binary_inode_before=unit_before.get("binary_inode"), binary_inode_after=after_install["unit"].get("binary_inode"))
        out = placed.get("out", [])
        check(f"step 1 {m}: the binary is a new file (new inode) with the same bytes", len(out) >= 3 and out[0].split()[1] != out[1].split()[1] and out[0].split()[2] == out[1].split()[2], placed=out)
        check(f"step 1 {m}: nca install exits 0", inst["rc"] == 0, install=inst)
        check(f"step 1 {m}: nca install leaves the running daemon (same main pid) and the unit text and config unchanged",
              unit_before.get("MainPID") == after_install["unit"].get("MainPID") and
              unit_before.get("sha256 /etc/systemd/system/nca.service") == after_install["unit"].get("sha256 /etc/systemd/system/nca.service") and
              unit_before.get("sha256 /etc/nca/config.json") == after_install["unit"].get("sha256 /etc/nca/config.json"),
              pid=[unit_before.get("MainPID"), after_install["unit"].get("MainPID")])
        since = dx(m, "date", "-u", "+%Y-%m-%d %H:%M:%S")[1].strip()
        res = {}
        other = [x for x in CTRL if x != m][0]
        t0 = time.monotonic()
        load0 = load()
        wall0 = time.time()
        rs = timed(m, "nca", "restart")
        t_ret = time.monotonic() - t0
        threads = [threading.Thread(target=write_loop, args=(f"s1-{m}", other, t0, res))]
        if m in CTRL:
            threads.append(threading.Thread(target=write_loop, args=(f"s1-{m}", m, t0, res)))
        for th in threads:
            th.start()
        t_run = wait_running(m, t0)
        for th in threads:
            th.join()
        note(f"step 1 {m} restart", restart=rs, return_after=round(t_ret, 2), running_after=t_run and round(t_run, 2), load_start=load0, writes=res)
        RESULTS["timings"].append({"step": 1, "machine": m, "restart": rs, "return_s": t_ret, "running_s": t_run, "writes": res, "load_start": load0, "load_end": load()})
        check(f"step 1 {m}: nca restart exits 0 and nca status reports the daemon running with the cluster id", rs["rc"] == 0 and t_run is not None, seconds=t_run, load=load0)
        for via in [x for x in (other, m) if x in CTRL]:
            r = res.get(via, {})
            check(f"step 1 {m}: I8 a write through {via} succeeds within the leader wait {W} s of the restart command", r.get("ok") and r["seconds_from_command"] <= W,
                  seconds_from_command=r.get("seconds_from_command"), seconds_from_return=r.get("seconds_from_command") and round(r["seconds_from_command"] - t_ret, 3),
                  attempts=r.get("attempts"), load_start=load0, load_end=r.get("load"), early_errors=res.get(f"{via}_errors", [])[:3])
        h = wait_healthy(APPS)
        check(f"step 1 {m}: cluster healthy again (4 machines active, 3 voters, every pod ready)", h is not None, seconds=h and round(h, 1))
        time.sleep(10)
        after = collect_all(f"s1-{m}-after")
        after_unit = after["machines"][m]["unit"]
        check(f"step 1 {m}: the restarted daemon runs from the new inode", after_unit.get("MainPID") != unit_before.get("MainPID") and after_unit.get("exe", "").split()[1:2] == [after_unit.get("binary_inode")],
              exe=after_unit.get("exe"), binary_inode=after_unit.get("binary_inode"), pid=[unit_before.get("MainPID"), after_unit.get("MainPID")])
        note(f"step 1 {m} journal", lines=journal(m, since))
        compare(before, after, f"step 1 {m}", 1)
        prev = after
    final = collect_all("s1-end")
    compare(base, final, "step 1 as a whole", 1)
    return final


def step2(W):
    before = collect_all("s2-before")
    precondition("step 2")
    newbin = ARGS.patch_bin
    # all daemons stopped
    t = time.monotonic()
    res = {}
    ths = [threading.Thread(target=lambda m=m: res.__setitem__(m, timed(m, "nca", "stop"))) for m in MACHINES]
    [x.start() for x in ths]; [x.join() for x in ths]
    note("step 2 stop all", stops=res, seconds=round(time.monotonic() - t, 2))
    time.sleep(3)
    act = {m: dx(m, "systemctl", "is-active", "nca")[1].strip() for m in MACHINES}
    check("step 2: every daemon is stopped before the install", all(v == "inactive" for v in act.values()), states=act)
    stopped = collect_all("s2-stopped")
    ws = {m: wl(stopped["machines"][m], "workload") == wl(before["machines"][m], "workload") for m in MACHINES}
    check("step 2: workload containers keep running while all daemons are stopped (same ids and start times)", all(ws.values()), per_machine=ws)
    placed = {m: place_binary(m, newbin) for m in MACHINES}
    note("step 2 placed", placed=placed)
    check("step 2: the patch build is placed as a new file on all four machines", all(len(p.get("out", [])) >= 3 and p["out"][0].split()[1] != p["out"][1].split()[1] for p in placed.values()), placed={m: p.get("out") for m, p in placed.items()})
    versions = {m: (placed[m].get("out") or [""])[-1] for m in MACHINES}
    since = dx("m1", "date", "-u", "+%Y-%m-%d %H:%M:%S")[1].strip()
    res, wres = {}, {}
    t0 = time.monotonic()
    load0 = load()
    ths = [threading.Thread(target=lambda m=m: res.__setitem__(m, timed(m, "nca", "start"))) for m in MACHINES]
    [x.start() for x in ths]
    wth = [threading.Thread(target=write_loop, args=("s2", m, t0, wres)) for m in CTRL]
    [x.start() for x in wth]
    [x.join() for x in ths]
    t_ret = time.monotonic() - t0
    run_t = {}
    for m in MACHINES:
        run_t[m] = wait_running(m, t0)
    [x.join() for x in wth]
    note("step 2 start all", starts=res, return_after=round(t_ret, 2), running_after={k: v and round(v, 2) for k, v in run_t.items()}, load_start=load0, writes=wres, versions=versions)
    RESULTS["timings"].append({"step": 2, "starts": res, "return_s": t_ret, "running_s": run_t, "writes": wres, "load_start": load0, "load_end": load()})
    check("step 2: nca start exits 0 on all four and nca status reports the daemon running with the cluster id", all(r["rc"] == 0 for r in res.values()) and all(v is not None for v in run_t.values()),
          running_after={k: v and round(v, 2) for k, v in run_t.items()}, load=load0)
    for via in CTRL:
        r = wres.get(via, {})
        check(f"step 2: I8 a write through {via} succeeds within the leader wait {W} s of the first start command", r.get("ok") and r["seconds_from_command"] <= W,
              seconds_from_command=r.get("seconds_from_command"), seconds_from_last_start_return=r.get("seconds_from_command") and round(r["seconds_from_command"] - t_ret, 3),
              attempts=r.get("attempts"), load_start=load0, load_end=r.get("load"), early_errors=wres.get(f"{via}_errors", [])[:3])
    h = wait_healthy(APPS)
    check("step 2: cluster healthy again (4 machines active, 3 voters, every pod ready)", h is not None, seconds=h and round(h, 1))
    time.sleep(10)
    after = collect_all("s2-after")
    vs = {m: dx(m, "nca", "--version")[1].strip() for m in MACHINES}
    check("step 2: every machine runs the patch build (nca --version 1.2.3, daemon started from the new inode)",
          all(v == "nca 1.2.3" for v in vs.values()) and all(after["machines"][m]["unit"].get("exe", "").split()[1:2] == [after["machines"][m]["unit"].get("binary_inode")] for m in MACHINES), versions=vs)
    lines = {m: journal(m, since) for m in MACHINES}
    note("step 2 journal", lines=lines)
    check("step 2: the changed log line is in the journal of every machine, with version 1.2.3",
          all(any("nca daemon starting (patch build)" in x and "1.2.3" in x for x in lines[m]) for m in MACHINES), lines={m: [x for x in v if "starting" in x][:1] for m, v in lines.items()})
    compare(before, after, "step 2", 2)
    # the stopped snapshot against after: the log prefix is the one read offline
    compare(stopped, after, "step 2 (offline snapshot to after)", 2, only=CTRL)
    return after


def main():
    global KEY
    os.makedirs(OUT, exist_ok=True)
    KEY = live.api_key()
    RESULTS["meta"] = {"prefix": live.PREFIX, "product_bin": PRODUCT_BIN, "product_sha256": sha(open(PRODUCT_BIN, "rb").read()),
                       "patch_bin": ARGS.patch_bin, "patch_sha256": sha(open(ARGS.patch_bin, "rb").read()) if os.path.exists(ARGS.patch_bin) else None,
                       "steps": STEPS, "load_start": open("/proc/loadavg").read().strip(), "start_wall": time.time()}
    cfg = json.loads(dx("m1", "cat", "/etc/nca/config.json")[1])
    W = max(cfg["propose_timeout"]["secs"], 2 * cfg["election_timeout_max"]["secs"])
    note("leader wait from /etc/nca/config.json", propose_timeout=cfg["propose_timeout"], election_timeout_max=cfg["election_timeout_max"], W=W)
    if not ARGS.no_deploy:
        setup()
    else:
        APPS.update({f"pin-{m}": 3 for m in MACHINES}); APPS.update({"web": 6, "api": 3})
    # noise baseline: two readings 15 s apart on the quiet cluster; the same comparison
    b0 = collect_all("baseline-a")
    time.sleep(15)
    b1 = collect_all("baseline-b")
    compare(b0, b1, "baseline (no change, 15 s apart)", 1)
    if "1" in STEPS:
        try:
            step1(W)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check("step 1 ran to its end", False, error=f"{type(e).__name__}: {e}")
    if "2" in STEPS:
        try:
            step2(W)
        except Exception as e:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            check("step 2 ran to its end", False, error=f"{type(e).__name__}: {e}")
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    n = sum(1 for x in RESULTS["checks"] if x["required"])
    print(f"SUMMARY required checks failing {len(bad)} of {n}")
    for x in bad:
        print("  FAIL", x["name"])
    save()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
