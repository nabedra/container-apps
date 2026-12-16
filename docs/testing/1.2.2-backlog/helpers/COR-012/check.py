#!/usr/bin/env python3
"""COR-012 on a live cluster: machine list and get report inventory.

Runs on the WSL host against a cluster of exactly 3 controllers made by ``enroll3.sh`` (m1, m2, m3; m4 of the
fixture stays an idle container that is not enrolled). Standard library plus the SDK of this clone.

Reading table: the record's ``status`` is ``state`` on runtime objects (``Machine.state``, wire key ``state``, query
``state=``, ``machines.list(state=)``); ``cluster.machines.list(labels=...)`` stays ``labels``. Every other name is
unchanged. ``nca machines`` and ``nca machine get ID`` are unchanged. ``/v2`` is read as ``/v3``.

Phases (every judged fact prints one CHECK line; ``results.json`` has them all):

  setup     machine 3 gets ``tier=a`` and is drained (``machines.drain``); machines 1 and 2 get ``site=east``
            (machine 2 also carries the label ``ingress=true`` that the daemon sets on an ingress machine). Two apps are
            deployed so that exactly 5 pods run, all on machines 1 and 2 because machine 3 is draining: ``ca`` 3 pods
            of 0.2 CPU and 64 MiB, ``cb`` 2 pods of 0.3 CPU and 100 MiB. The cluster revision is read before and after
            the reads of phase A: no commit between them.
  A         inventory: lists and gets through the SDK, raw HTTPS and the CLI (``--json`` and plain), each through
            each of the 3 machines, compared with each other and with facts from outside (docker inspect, uname -m,
            ``nca version --json`` on the machine). Resource blocks: present, non-negative, allocated = sum of the known
            requests of the pods placed there, available = allocatable - allocated.
  B         filters by labels and by state (also an empty result, also both together) through the SDK on each machine,
            raw HTTPS and the CLI.
  C         unknown id: SDK ``NotFoundError``, raw 404 ``not_found``, CLI ``error: not_found``.
  D         the daemon of one non-leader machine is stopped until its state reads ``unreachable`` (or 150 s), read
            through the leader and the other machine every 2 s; ``last_seen`` must stand still; the daemon is started.
  E         machine 3 is removed (``machines.remove``); absent from every list and filter, ``get`` raises
            ``NotFoundError``, raw 404, CLI error.

Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; machine ids are
``000000000000000N`` for ``mN``). The admin key is read by live.py and never printed or written.
"""
import dataclasses
import gzip
import http.client
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError, ValidationError  # noqa: E402
from nabedra_container_apps._key import ApiKey  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3"]
IDS = {m: f"{int(m[1:]):016d}" for m in MACHINES}
M_OF = {v: k for k, v in IDS.items()}
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
UNKNOWN_ID = "00000000000000ff"
# Labels set by the check; the daemon sets ingress=true on an ingress machine itself. The fixture's m1 (init) and m2
# (joined with --ingress) are ingress machines, m3 is not (the first version of this table had m1 wrong; run 1 found it).
LABELS = {"m1": {"site": "east", "ingress": "true"}, "m2": {"site": "east", "ingress": "true"}, "m3": {"tier": "a"}}
INGRESS = {"m1": True, "m2": True, "m3": False}
# Requests of the 5 pods: app -> (milli CPU, bytes of memory, pods)
APPS = {"ca": (200, 64 * 2**20, 3), "cb": (300, 100 * 2**20, 2)}
WIRE_FIELDS = ["id", "address", "role", "raft_role", "ingress", "zone", "cloud", "instance_id", "instance_type",
               "labels", "architecture", "daemon_version", "state", "idle_since", "last_seen", "resources"]
RECORD_FIELDS = ["id", "address", "role", "ingress", "labels", "architecture", "daemon_version", "state", "last_seen",
                 "resources"]
BLOCKS = ["capacity", "allocatable", "allocated", "available"]
RESULTS = {"checks": [], "timeline": [], "data": {}}
T0 = time.monotonic()
KEY = live.api_key()
CTX = ApiKey.parse(KEY).tls_context()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def load():
    try:
        return open("/proc/loadavg").read().split()[0]
    except OSError:
        return "?"


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": load(),
                                "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:400]}")


# ------------------------------------------------------------------------------------------------ the three readers

def endpoint(m):
    return f"https://{live.ip_of(m)}:7400"


CLUSTERS = {m: Cluster(endpoint(m), api_key=KEY) for m in MACHINES}


def raw(m, method, path, query=""):
    """One raw HTTPS request to machine m: (status, parsed JSON body or text)."""
    conn = http.client.HTTPSConnection(live.ip_of(m), 7400, context=CTX, timeout=30)
    try:
        conn.request(method, path + (("?" + query) if query else ""), headers={
            "Accept": "application/json", "X-NCA-API-Version": "3", "Authorization": f"Bearer {ApiKey.parse(KEY).bearer()}"})
        r = conn.getresponse()
        body = r.read().decode()
        try:
            return r.status, json.loads(body)
        except ValueError:
            return r.status, body
    finally:
        conn.close()


def cli(m, *args, timeout=60):
    """``nca <args>`` inside machine m's container: (exit status, stdout, stderr)."""
    r = subprocess.run(["docker", "exec", live.container(m), "nca", *args], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def cli_json(m, *args):
    rc, so, se = cli(m, "--json", *args)
    if rc:
        raise RuntimeError(f"nca {args} on {m}: exit {rc}: {se.strip()}")
    return json.loads(so)


def sdk_dict(machine):
    """A Machine of the SDK as the wire object it was read from (``state``; times in epoch ms)."""
    d = dataclasses.asdict(machine)
    for k in ("idle_since", "last_seen"):
        if d[k] is not None:
            d[k] = int(round(d[k].timestamp() * 1000))
    return d


def milli(q):
    return {"cpu": round(q["cpu"] * 1000), "memory": q["memory"], "disk": q["disk"]}


def norm(item):
    """A machine without ``last_seen``, resources in integers, for comparing reads."""
    d = {k: v for k, v in item.items() if k != "last_seen"}
    d["resources"] = {b: milli(q) for b, q in item["resources"].items() if q is not None}
    return d


def ids_of(items):
    return sorted(i["id"] for i in items)


def mid(m):
    return IDS[m]


# ------------------------------------------------------------------------------------------------ outside facts

def outside(m):
    """What is known about machine m without asking the cluster API."""
    c = live.container(m)
    ip = subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", c],
                        capture_output=True, text=True).stdout.strip()
    uname = live.mx(m, "uname", "-m").strip()
    ver = json.loads(live.mx(m, "nca", "version", "--json"))
    nproc = live.mx(m, "nproc").strip()
    memmax = live.mx(m, "cat", "/sys/fs/cgroup/memory.max").strip()
    cpumax = live.mx(m, "cat", "/sys/fs/cgroup/cpu.max").strip()
    images = live.mx(m, "docker", "ps", "-a", "--format", "{{.Image}}").split()
    return {"ip": ip, "address": f"{ip}:7400", "uname_m": uname, "arch": {"x86_64": "amd64", "aarch64": "arm64"}.get(uname, uname),
            "nca_version": ver.get("version"), "nca_version_raw": ver, "nproc": nproc, "cgroup_memory_max": memmax,
            "cgroup_cpu_max": cpumax, "caddy_container": any("caddy" in i for i in images)}


# ------------------------------------------------------------------------------------------------ setup

def wait_for(description, predicate, timeout, every=2.0):
    deadline = time.monotonic() + timeout
    last = None
    while True:
        try:
            last = predicate()
            if last:
                return last
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{description}: not true after {timeout} s (last {last})")
        time.sleep(every)


def setup():
    c = CLUSTERS["m1"]
    st = c.status()
    note("cluster", cluster_id=st.id, revision=st.revision, leader=st.leader_id, voters=st.voter_ids, machine_count=st.machine_count)
    check("setup: the cluster has exactly 3 enrolled machines, all controllers",
          st.machine_count == 3 and sorted(st.voter_ids) == sorted(IDS.values()), machine_count=st.machine_count)
    for m in ("m1", "m2"):
        c.machines.label(mid(m), {"site": "east"})
    c.machines.label(mid("m3"), {"tier": "a"})
    note("labels set")
    c.machines.drain(mid("m3"), timeout="3m")
    note("machine 3 drained")
    decls = []
    for name, (cpu_m, mem_b, n) in APPS.items():
        decls.append(App(name, image=IMAGE, port=None, command=["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'],
                         reserved_cpu=cpu_m / 1000, reserved_memory=f"{mem_b // 2**20}Mi", scale=n))
    c.deploy(*decls)
    note("deployed", apps=list(APPS))

    def ready():
        return all(len(ps := c.apps.pods(a)) == n and all(p.ready and p.state == "ready" for p in ps) for a, (_, _, n) in APPS.items())

    wait_for("5 pods ready", ready, 240)
    note("5 pods ready")

    def settled():
        r1 = c.status().revision
        time.sleep(10)
        return r1 == c.status().revision

    wait_for("revision still for 10 s", settled, 120, every=0.5)
    note("settled", revision=c.status().revision)


# ------------------------------------------------------------------------------------------------ plain CLI formats

def fmt_cpu(c):
    """``fmt_cpu`` of daemon/src/cli/mod.rs: cores, three decimals at most."""
    return f"{c:.3f}".rstrip("0").rstrip(".")


def fmt_bytes(n):
    """``fmt_bytes`` of daemon/src/cli/mod.rs: binary units, one decimal floored."""
    import math
    x = abs(float(n))
    unit = ""
    for u in ("Ki", "Mi", "Gi", "Ti", "Pi"):
        if x < 1024.0:
            break
        x /= 1024.0
        unit = u
    s = f"{x:.0f}{unit}" if (not unit or x == math.floor(x)) else f"{math.floor(x * 10.0) / 10.0:.1f}{unit}"
    return f"-{s}" if n < 0 else s


def plain_get_parts(txt):
    """The plain ``nca machine get``: (key -> value of the lines before the first blank line, header, table rows after it)."""
    head, _, tail = txt.partition("\n\n")
    kvs = {}
    for ln in head.splitlines():
        k, _, v = ln.partition(" ")
        kvs[k] = v.strip()
    lines = tail.splitlines()
    cols = lines[0].split() if lines else []
    rows = {}
    for ln in lines[1:]:
        cells = ln.split()
        if cells:
            rows[cells[0]] = dict(zip(cols, cells[1:]))
    return kvs, cols, rows


# ------------------------------------------------------------------------------------------------ phase A

def phase_a(out):
    uptime0 = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    rev0 = CLUSTERS["m1"].status().revision
    t_start = time.time()
    leader = CLUSTERS["m1"].status().leader_id
    out["leader_id"] = leader
    # --- reads
    sdk_list, sdk_get, raw_list, raw_get, cli_list, cli_get, cli_plain, cli_plain_get = {}, {}, {}, {}, {}, {}, {}, {}
    read_at = {}
    for m in MACHINES:
        read_at[m] = time.time()
        sdk_list[m] = [sdk_dict(x) for x in CLUSTERS[m].machines.list()]
        sdk_get[m] = {t: sdk_dict(CLUSTERS[m].machines.get(mid(t))) for t in MACHINES}
        st, body = raw(m, "GET", "/v3/machines")
        assert st == 200, (m, st, body)
        raw_list[m] = body
        raw_get[m] = {}
        for t in MACHINES:
            st, b = raw(m, "GET", f"/v3/machines/{mid(t)}")
            assert st == 200, (m, t, st, b)
            raw_get[m][t] = b
        cli_list[m] = cli_json(m, "machines")
        cli_get[m] = {t: cli_json(m, "machine", "get", mid(t)) for t in MACHINES}
        rc, so, _ = cli(m, "machines")
        cli_plain[m] = so
        cli_plain_get[m] = {}
        for t in MACHINES:
            rc, so, _ = cli(m, "machine", "get", mid(t))
            cli_plain_get[m][t] = so
    t_end = time.time()
    rev1 = CLUSTERS["m1"].status().revision
    note("reads done", seconds=round(t_end - t_start, 1), uptime=uptime0, revision_before=rev0, revision_after=rev1)
    check("no write during the reads (cluster revision unchanged)", rev0 == rev1, revision_before=rev0, revision_after=rev1)
    out["reads"] = {"raw_list_m1": raw_list["m1"], "raw_get": raw_get, "cli_plain": cli_plain, "cli_plain_get": cli_plain_get,
                    "uptime": uptime0}
    for k, v in (("next_page_token", raw_list["m1"].get("next_page_token")),):
        out[k] = v

    ref = {i["id"]: i for i in raw_list["m1"]["items"]}
    # --- exactly 3 entries, only those
    for m in MACHINES:
        for kind, items in (("SDK", sdk_list[m]), ("raw", raw_list[m]["items"]), ("CLI json", cli_list[m]["items"])):
            check(f"list through {m} ({kind}) returns exactly the 3 enrolled machines",
                  len(items) == 3 and ids_of(items) == sorted(IDS.values()), count=len(items), ids=ids_of(items))
    # --- every field present on each entry, through each reader
    for m in MACHINES:
        for kind, items in (("SDK", sdk_list[m]), ("raw", raw_list[m]["items"]), ("CLI json", cli_list[m]["items"])):
            missing = {i["id"]: [f for f in WIRE_FIELDS if f not in i] for i in items}
            nulls = {i["id"]: [f for f in RECORD_FIELDS if i.get(f) is None] for i in items}
            check(f"every field of the record is present on each entry (list through {m}, {kind})",
                  all(not v for v in missing.values()) and all(not v for v in nulls.values()),
                  missing={k: v for k, v in missing.items() if v}, null_fields={k: v for k, v in nulls.items() if v})
    # --- resource blocks present and non-negative (raw lists, each machine)
    for m in MACHINES:
        bad = []
        for i in raw_list[m]["items"]:
            res = i["resources"]
            for b in BLOCKS:
                q = res.get(b)
                if not isinstance(q, dict) or set(("cpu", "memory", "disk")) - set(q):
                    bad.append((i["id"], b, "absent"))
                    continue
                for dim in ("cpu", "memory", "disk"):
                    if not isinstance(q[dim], (int, float)) or q[dim] < 0:
                        bad.append((i["id"], b, dim, q[dim]))
            for b in ("responder_reserved", "responder_allocated"):
                q = res.get(b)
                if q is not None and any(q[d] < 0 for d in q):
                    bad.append((i["id"], b, "negative"))
        check(f"the four resource blocks are present and non-negative on all 3 entries (raw list through {m})", not bad, bad=bad)
    # --- facts from outside
    facts = {m: outside(m) for m in MACHINES}
    out["outside"] = facts
    note("outside facts", **{m: {k: v for k, v in f.items() if k != "nca_version_raw"} for m, f in facts.items()})
    for t in MACHINES:
        e = ref[mid(t)]
        f = facts[t]
        check(f"{t}: address equals docker inspect address", e["address"] == f["address"], api=e["address"], outside=f["address"])
        check(f"{t}: role is controller (joined as a controller)", e["role"] == "controller", api=e["role"])
        check(f"{t}: ingress equals what it was joined with and a Caddy container runs there exactly when it is true",
              e["ingress"] is INGRESS[t] and f["caddy_container"] is INGRESS[t], api=e["ingress"], expected=INGRESS[t],
              caddy_container=f["caddy_container"])
        cpu_q, cpu_p = f["cgroup_cpu_max"].split()
        check(f"{t}: (beside the record) capacity is the container's cgroup limits: CPU and memory",
              e["resources"]["capacity"]["cpu"] == int(cpu_q) / int(cpu_p) and e["resources"]["capacity"]["memory"] == int(f["cgroup_memory_max"]),
              required=False, api=(e["resources"]["capacity"]["cpu"], e["resources"]["capacity"]["memory"]),
              cgroup=(int(cpu_q) / int(cpu_p), f["cgroup_memory_max"]))
        check(f"{t}: labels equal the labels set", e["labels"] == LABELS[t], api=e["labels"], expected=LABELS[t])
        check(f"{t}: architecture equals `uname -m` mapped", e["architecture"] == f["arch"], api=e["architecture"], uname_m=f["uname_m"])
        check(f"{t}: daemon_version equals `nca version --json` on the machine", e["daemon_version"] == f["nca_version"],
              api=e["daemon_version"], nca_version=f["nca_version"])
    # --- states and reachability
    expected_state = {"m1": "active", "m2": "active", "m3": "draining"}
    for m in MACHINES:
        for kind, items in (("SDK", sdk_list[m]), ("raw", raw_list[m]["items"]), ("CLI json", cli_list[m]["items"])):
            st = {M_OF[i["id"]]: i["state"] for i in items}
            ages = {M_OF[i["id"]]: round(read_at[m] - i["last_seen"] / 1000, 1) if i.get("last_seen") else None for i in items}
            ok = st == expected_state
            check(f"states are active, active, draining (list through {m}, {kind})", ok, states=st)
            reach = all(a is not None and -5 <= a <= 30 for a in ages.values())
            check(f"all 3 are reachable: last_seen within 30 s of the read (list through {m}, {kind}; the bound is mine, the record gives none)",
                  reach and ok, last_seen_age_seconds=ages)
    # --- allocation arithmetic
    pods_of = {t: CLUSTERS["m1"].machines.pods(mid(t)) for t in MACHINES}
    total_pods = sum(len(v) for v in pods_of.values())
    out["pods"] = {t: [(p.id, p.app_id, p.state, p.ready) for p in v] for t, v in pods_of.items()}
    check("5 pods run, none on the draining machine 3", total_pods == 5 and not pods_of["m3"],
          per_machine={t: len(v) for t, v in pods_of.items()})
    sums = {}
    for t in MACHINES:
        cpu = sum(APPS[p.app_id][0] for p in pods_of[t])
        mem = sum(APPS[p.app_id][1] for p in pods_of[t])
        sums[t] = {"cpu": cpu, "memory": mem, "disk": 0}
    for m in MACHINES:
        for t in MACHINES:
            for kind, e in (("SDK", sdk_get[m][t]), ("raw", raw_get[m][t]), ("CLI json", cli_get[m][t])):
                r = e["resources"]
                allocated = milli(r["allocated"])
                alloc_ok = allocated == sums[t]
                avail_ok = all(milli(r["available"])[d] == milli(r["allocatable"])[d] - milli(r["allocated"])[d] for d in ("cpu", "memory", "disk"))
                check(f"get {t} through {m} ({kind}): allocated is the sum of the requests of its pods; available is allocatable - allocated",
                      alloc_ok and avail_ok, allocated=allocated, expected=sums[t], available=milli(r["available"]),
                      allocatable=milli(r["allocatable"]))
    # allocatable at most capacity (informational), cluster.resources sum
    cr = CLUSTERS["m1"].resources()
    tot_alloc = {d: sum(milli(ref[mid(t)]["resources"]["allocated"])[d] for t in MACHINES) for d in ("cpu", "memory", "disk")}
    cr_alloc = {"cpu": round(cr.allocated.cpu * 1000), "memory": cr.allocated.memory, "disk": cr.allocated.disk}
    check("(beside the record) cluster.resources().allocated equals the sum over the machines", cr_alloc == tot_alloc, required=False,
          cluster=cr_alloc, sum=tot_alloc)
    out["resources_table"] = {t: {b: ref[mid(t)]["resources"][b] for b in ref[mid(t)]["resources"]} for t in MACHINES}
    # --- reads through each of the 3 machines are equal apart from last_seen
    base = {i["id"]: norm(i) for i in raw_list["m1"]["items"]}
    for m in MACHINES:
        for kind, items in (("SDK", sdk_list[m]), ("raw", raw_list[m]["items"]), ("CLI json", cli_list[m]["items"])):
            diff = [i["id"] for i in items if norm_wire(i) != base[i["id"]]]
            check(f"list through {m} ({kind}) equals the list through m1 (raw) apart from last_seen", not diff and len(items) == 3, differing=diff)
        for t in MACHINES:
            for kind, e in (("SDK", sdk_get[m][t]), ("raw", raw_get[m][t]), ("CLI json", cli_get[m][t])):
                check(f"get {t} through {m} ({kind}) equals the list entry apart from last_seen", norm_wire(e) == base[mid(t)],
                      required=True)
    # last_seen: is it a number everywhere, how far apart
    ls = {m: {M_OF[i["id"]]: i["last_seen"] for i in raw_list[m]["items"]} for m in MACHINES}
    out["last_seen_by_reader"] = ls
    note("last_seen by reader (epoch ms)", **ls)
    # --- plain CLI
    for m in MACHINES:
        lines = cli_plain[m].splitlines()
        header = lines[0].split()
        rows = {r.split()[0]: dict(zip(header, r.split())) for r in lines[1:]}
        want = {mid(t): {"ROLE": "controller", "RAFT": None, "STATE": expected_state[t], "ADDRESS": facts[t]["address"],
                         "ARCH": facts[t]["arch"], "VERSION": facts[t]["nca_version"], "INGRESS": str(INGRESS[t]).lower()}
                for t in MACHINES}
        bad = {i: {k: (rows.get(i, {}).get(k), v) for k, v in w.items() if v is not None and rows.get(i, {}).get(k) != v}
               for i, w in want.items()}
        bad = {k: v for k, v in bad.items() if v}
        check(f"`nca machines` on {m} (plain): 3 rows, role, state, address, arch, version, ingress as known", len(rows) == 3 and not bad,
              columns=header, rows=len(rows), wrong=bad)
        for t in MACHINES:
            kvs, cols, trows = plain_get_parts(cli_plain_get[m][t])
            e = ref[mid(t)]
            ok = (kvs.get("id") == e["id"] and kvs.get("address") == e["address"] and kvs.get("role") == e["role"] and
                  kvs.get("state") == e["state"] and kvs.get("architecture") == e["architecture"] and
                  kvs.get("daemon_version") == e["daemon_version"] and kvs.get("ingress") == str(e["ingress"]).lower() and
                  json.loads(kvs.get("labels", "null")) == e["labels"] and kvs.get("last_seen", "-") != "-")
            check(f"`nca machine get {t}` on {m} (plain) shows the same id, address, role, state, architecture, version, ingress, labels", ok,
                  keys=sorted(kvs), last_seen=kvs.get("last_seen"))
            # 1.2.2 (#223): the resource blocks are a table of their own under the key lines, as `nca cluster resources`
            # prints them; before, the `resources` key was one line cut by an ellipsis.
            want = {b: {"CPU": fmt_cpu(e["resources"][b]["cpu"]), "MEMORY": fmt_bytes(e["resources"][b]["memory"]),
                        "DISK": fmt_bytes(e["resources"][b]["disk"])} for b in BLOCKS}
            got = {b: trows.get(b) for b in BLOCKS}
            check(f"`nca machine get {t}` on {m} (plain) prints the four resource blocks as a table equal to the API values (CPU, MEMORY, DISK)",
                  cols == ["CPU", "MEMORY", "DISK"] and got == want and "resources" not in kvs, columns=cols, got=got, expected=want,
                  table_rows=sorted(trows))
    return ref


def norm_wire(item):
    d = norm(item)
    return d


# ------------------------------------------------------------------------------------------------ phase B

FILTERS = [
    # (labels, state, expected machines)
    ({"tier": "a"}, None, {"m3"}),
    ({"site": "east"}, None, {"m1", "m2"}),
    ({"ingress": "true"}, None, {"m1", "m2"}),
    ({"tier": "a", "site": "east"}, None, set()),
    ({"tier": "b"}, None, set()),
    ({"tier": "A"}, None, set()),
    ({"site": "east", "ingress": "true"}, None, {"m1", "m2"}),
    (None, "active", {"m1", "m2"}),
    (None, "draining", {"m3"}),
    (None, "suspect", set()),
    (None, "unreachable", set()),
    (None, "joining", set()),
    (None, "left", set()),
    ({"tier": "a"}, "draining", {"m3"}),
    ({"tier": "a"}, "active", set()),
    ({"site": "east"}, "active", {"m1", "m2"}),
    ({"site": "east"}, "draining", set()),
    ({"ingress": "true"}, "active", {"m1", "m2"}),
    ({"ingress": "true", "tier": "a"}, None, set()),
    ({"tier": "b"}, "draining", set()),
    (None, None, {"m1", "m2", "m3"}),
]


def query_of(labels, state):
    parts = [f"label={k}%3D{v}" for k, v in (labels or {}).items()]
    if state:
        parts.append(f"state={state}")
    return "&".join(parts)


def cli_args_of(labels, state):
    a = []
    for k, v in (labels or {}).items():
        a += ["--label", f"{k}={v}"]
    if state:
        a += ["--state", state]
    return a


def phase_b(filters, expected_after=None, tag="B", skip=()):
    """Run every filter case. ``expected`` per case is intersected with ``expected_after`` (machines that still exist)."""
    rows = []
    for labels, state, want in FILTERS:
        want = set(want) & (expected_after if expected_after is not None else set(MACHINES))
        want_ids = sorted(mid(t) for t in want)
        label = f"labels={labels} state={state}"
        # SDK through each machine
        for m in (expected_after or MACHINES) if tag != "B" else MACHINES:
            if m in skip:
                continue
            got = ids_of([sdk_dict(x) for x in CLUSTERS[m].machines.list(labels=labels, state=state)])
            check(f"{tag}: SDK list through {m} with {label} returns exactly {sorted(want)}", got == want_ids, got=got, expected=want_ids)
            rows.append(("sdk", m, label, got == want_ids, got))
        via = [m for m in MACHINES if m not in skip][0]
        st, body = raw(via, "GET", "/v3/machines", query_of(labels, state))
        got = ids_of(body["items"]) if st == 200 else None
        check(f"{tag}: raw HTTP list through {via} with {label} returns exactly {sorted(want)}", got == want_ids, status=st, got=got, expected=want_ids)
        rc, so, se = cli(via, "--json", "machines", *cli_args_of(labels, state))
        got = ids_of(json.loads(so)["items"]) if rc == 0 else None
        check(f"{tag}: CLI list through {via} with {label} returns exactly {sorted(want)}", got == want_ids, exit=rc, got=got, expected=want_ids)
    return rows


# ------------------------------------------------------------------------------------------------ phase C

def phase_c():
    for m in MACHINES:
        try:
            CLUSTERS[m].machines.get(UNKNOWN_ID)
            check(f"C: SDK get of an unknown id through {m} raises NotFoundError", False, raised=None)
        except NotFoundError as e:
            check(f"C: SDK get of an unknown id through {m} raises NotFoundError (404, not_found)",
                  e.code == "not_found" and e.status == 404, code=e.code, status=e.status, message=e.message)
        except Exception as e:  # noqa: BLE001
            check(f"C: SDK get of an unknown id through {m} raises NotFoundError", False, raised=type(e).__name__)
        st, body = raw(m, "GET", f"/v3/machines/{UNKNOWN_ID}")
        check(f"C: raw GET of an unknown id through {m} is 404 not_found", st == 404 and isinstance(body, dict) and body.get("error", {}).get("code") == "not_found",
              status=st, code=(body.get("error", {}) if isinstance(body, dict) else {}).get("code"))
        rc, so, se = cli(m, "machine", "get", UNKNOWN_ID)
        check(f"C: `nca machine get` of an unknown id on {m} exits 1 with `error: not_found`", rc == 1 and se.startswith("error: not_found:"),
              exit=rc, stderr=se.strip()[:120])
    st, body = raw("m1", "GET", "/v3/machines/not-a-machine")
    note("beside the record: raw GET of a malformed id", status=st, body=body)


# ------------------------------------------------------------------------------------------------ phase D

def phase_d(out):
    st = CLUSTERS["m1"].status()
    leader = M_OF[st.leader_id]
    target = "m2" if leader != "m2" else "m1"
    readers = [m for m in MACHINES if m != target]
    note("phase D", leader=leader, target=target, readers=readers)
    out["stop"] = {"leader": leader, "target": target, "readers": readers}
    tid = mid(target)

    def peek(reader, who):
        e = CLUSTERS[reader].machines.get(mid(who))
        return sdk_dict(e)

    # sanity: while up, last_seen of target moves when read through the leader
    a = peek(leader, target)
    time.sleep(3.2)
    b = peek(leader, target)
    check("D: before the stop, last_seen of the target read through the leader moves forward", b["last_seen"] is not None and a["last_seen"] is not None and b["last_seen"] > a["last_seen"],
          first=a["last_seen"], second=b["last_seen"], state=b["state"])
    other = [m for m in MACHINES if m not in (target, leader)]
    other = other[0] if other else None
    t_stop0 = time.time()
    live.mx(target, "systemctl", "stop", "nca", timeout=300)
    t_stopped = time.time()
    note("daemon stopped", target=target, stop_seconds=round(t_stopped - t_stop0, 1))
    rc, so, se = cli(target, "machines", timeout=30)
    check("D: with its daemon stopped the machine's own CLI cannot answer", rc != 0, exit=rc, stderr=se.strip()[:120])
    polls = []
    first_seen = {}
    deadline = time.time() + 150
    while True:
        now = time.time()
        row = {"t": round(now - t_stopped, 1), "wall": now, "load": load()}
        for r in readers:
            try:
                e = peek(r, target)
                row[r] = {"state": e["state"], "last_seen": e["last_seen"]}
            except Exception as ex:  # noqa: BLE001
                row[r] = {"error": f"{type(ex).__name__}: {ex}"}
        if other and "last_seen" in row.get(leader, {}):
            try:
                row["other"] = peek(leader, other)["last_seen"]
            except Exception as ex:  # noqa: BLE001
                row["other"] = f"{type(ex).__name__}"
        polls.append(row)
        s = row.get(leader, {}).get("state")
        if s and s not in first_seen:
            first_seen[s] = row["t"]
            note("state of the stopped machine seen through the leader", state=s, seconds_after_stop=row["t"], last_seen=row[leader].get("last_seen"))
        if s == "unreachable" or now > deadline:
            break
        time.sleep(2)
    out["stop"]["polls"] = polls
    out["stop"]["first_seen"] = first_seen
    states = [p[leader].get("state") for p in polls if "state" in p.get(leader, {})]
    non_active = [p for p in polls if p.get(leader, {}).get("state") not in (None, "active")]
    check("D: the state of the stopped machine says so (not active) through the leader", bool(non_active), first_seen=first_seen)
    check("D: the state reaches `unreachable` through the leader", "unreachable" in first_seen, first_seen=first_seen)
    ls_all = [p[leader].get("last_seen") for p in polls if "last_seen" in p.get(leader, {})]
    ls_stopped = [p[leader].get("last_seen") for p in non_active]
    check("D: last_seen stands still: identical in every poll from the first non-active one to the end (>= 3 polls)",
          len(ls_stopped) >= 3 and len(set(ls_stopped)) == 1 and ls_stopped[0] is not None, polls=len(ls_stopped), distinct=sorted(set(ls_stopped)))
    if ls_stopped and ls_stopped[0] is not None:
        frozen = ls_stopped[0] / 1000
        span = polls[-1]["t"] - non_active[0]["t"]
        # 1.2.2 (#223, docs/api/v2.md `Machine.last_seen`): for a machine the controller suspects it is "the moment that
        # happened", not the moment the daemon stopped. The first version of this check (bound: stop + 2 s) is kept as a
        # non-required figure; the required bound is the first poll that read a non-active state.
        check("D: (beside the record, first-version bound) the frozen last_seen is not later than the moment the daemon stopped (+2 s)",
              frozen <= t_stopped + 2, required=False, frozen_minus_stop_end=round(frozen - t_stopped, 1))
        check("D: the frozen last_seen is not later than the first poll that read a non-active state, and the machine was unseen for at least 10 s",
              frozen <= non_active[0]["wall"] and (time.time() - frozen) >= 10, frozen_minus_stop_end=round(frozen - t_stopped, 1),
              first_non_active_minus_stop_end=round(non_active[0]["wall"] - t_stopped, 1),
              unseen_seconds=round(time.time() - frozen, 1), span_of_polls=round(span, 1))
    if other:
        others = [p["other"] for p in polls if isinstance(p.get("other"), int)]
        check(f"D: control, last_seen of {other} (up) read through the leader keeps moving while the target is down",
              len(others) >= 3 and others[-1] > others[0] and len(set(others)) >= 3, first=others[:1], last=others[-1:], distinct=len(set(others)))
    for r in readers:
        if r == leader:
            continue
        rs = [p[r] for p in polls if "state" in p.get(r, {})]
        na = [x for x in rs if x["state"] != "active"]
        out["stop"][f"through_{r}"] = {"states": sorted({x["state"] for x in rs}), "last_seen_null": sum(1 for x in rs if x["last_seen"] is None), "polls": len(rs),
                                       "non_active_polls": len(na), "non_active_distinct_last_seen": len({x["last_seen"] for x in na})}
        note(f"read through the follower {r} while the target is down", **out["stop"][f"through_{r}"])
        # What failed in the first attempt: a follower answered null (or a stale time) for another machine.
        check(f"D: last_seen of the stopped machine read through the follower {r} is a time in every poll (never null)",
              bool(rs) and out["stop"][f"through_{r}"]["last_seen_null"] == 0, **out["stop"][f"through_{r}"])
        check(f"D: (beside the record) through the follower {r} last_seen stands still from its first non-active poll to the end",
              len(na) >= 3 and out["stop"][f"through_{r}"]["non_active_distinct_last_seen"] == 1, required=False,
              **out["stop"][f"through_{r}"])
    # filters and CLI with the target down
    s_last = polls[-1][leader].get("state")
    got = ids_of([sdk_dict(x) for x in CLUSTERS[leader].machines.list(state=s_last)])
    check(f"D: list(state={s_last!r}) through the leader returns exactly the stopped machine", got == [tid], got=got)
    got = ids_of([sdk_dict(x) for x in CLUSTERS[leader].machines.list(state="active")])
    exp = sorted(mid(m) for m in MACHINES if m not in (target, "m3"))
    check("D: list(state='active') through the leader returns the running non-draining machines only", got == exp, got=got, expected=exp)
    rc, so, se = cli(leader, "machines")
    row = [ln for ln in so.splitlines() if ln.startswith(tid)]
    check("D: `nca machines` (plain) on the leader shows the stopped machine in that state with a last_seen", bool(row) and s_last in row[0].split(),
          row=row)
    rc, so, se = cli(leader, "--json", "machine", "get", tid)
    j = json.loads(so)
    check("D: `nca --json machine get` on the leader shows the same state and last_seen", rc == 0 and j["state"] == s_last and j["last_seen"] == ls_stopped[-1],
          state=j["state"], last_seen=j["last_seen"])
    # start again
    t_start = time.time()
    live.mx(target, "systemctl", "start", "nca", timeout=300)
    note("daemon started", target=target)
    frozen_ms = ls_stopped[-1]

    def back():
        e = peek(leader, target)
        return e if e["state"] == "active" and e["last_seen"] and e["last_seen"] > frozen_ms else None

    try:
        e = wait_for("target active again", back, 150)
        out["stop"]["back_after_seconds"] = round(time.time() - t_start, 1)
        check("D: after the daemon is started again the state reads `active` and last_seen moves past the frozen value", True,
              seconds=out["stop"]["back_after_seconds"], last_seen=e["last_seen"], frozen=frozen_ms)
    except TimeoutError as ex:
        check("D: after the daemon is started again the state reads `active` and last_seen moves past the frozen value", False, error=str(ex))
    rc, so, se = cli(target, "machines", timeout=30)
    check("D: the machine's own CLI answers again with 3 machines", rc == 0 and so.count("\n") == 4, exit=rc)


# ------------------------------------------------------------------------------------------------ phase E

def phase_e(out):
    t3 = mid("m3")
    c = CLUSTERS["m1"]
    wait_for("machine 3 holds no pod and is draining", lambda: not c.machines.pods(t3) and c.machines.get(t3).state == "draining", 60)
    before = [x.id for x in c.machines.list()]
    check("E: before the removal the list has 3 entries and machine 3 is draining", sorted(before) == sorted(IDS.values()) and c.machines.get(t3).state == "draining", ids=before)
    t0 = time.time()
    c.machines.remove(t3)
    note("remove returned", seconds=round(time.time() - t0, 1))
    remaining = [m for m in MACHINES if m != "m3"]

    def gone():
        return all(t3 not in [x.id for x in CLUSTERS[m].machines.list()] for m in remaining)

    try:
        wait_for("machine 3 gone from the lists", gone, 120)
        out["removed_after_seconds"] = round(time.time() - t0, 1)
    except TimeoutError as ex:
        note("not gone", error=str(ex))
    for m in remaining:
        ids = ids_of([sdk_dict(x) for x in CLUSTERS[m].machines.list()])
        check(f"E: after the removal the SDK list through {m} has exactly machines 1 and 2", ids == sorted(mid(t) for t in remaining), ids=ids)
        st, body = raw(m, "GET", "/v3/machines")
        ids = ids_of(body["items"]) if st == 200 else None
        check(f"E: after the removal the raw list through {m} has exactly machines 1 and 2", ids == sorted(mid(t) for t in remaining), ids=ids)
        ids = ids_of(cli_json(m, "machines")["items"])
        check(f"E: after the removal `nca --json machines` on {m} has exactly machines 1 and 2", ids == sorted(mid(t) for t in remaining), ids=ids)
        rc, so, se = cli(m, "machines")
        check(f"E: after the removal `nca machines` (plain) on {m} lists 2 rows and not machine 3", t3 not in so and so.count("\n") == 3, rows=so.count("\n") - 1)
        try:
            CLUSTERS[m].machines.get(t3)
            check(f"E: SDK get of the removed machine through {m} raises NotFoundError", False, raised=None)
        except NotFoundError as e:
            check(f"E: SDK get of the removed machine through {m} raises NotFoundError (404, not_found)", e.code == "not_found" and e.status == 404, code=e.code, status=e.status)
        except Exception as e:  # noqa: BLE001
            check(f"E: SDK get of the removed machine through {m} raises NotFoundError", False, raised=type(e).__name__)
        st, body = raw(m, "GET", f"/v3/machines/{t3}")
        check(f"E: raw GET of the removed machine through {m} is 404 not_found", st == 404 and body.get("error", {}).get("code") == "not_found", status=st)
        rc, so, se = cli(m, "machine", "get", t3)
        check(f"E: `nca machine get` of the removed machine on {m} exits 1 with `error: not_found`", rc == 1 and se.startswith("error: not_found:"), exit=rc, stderr=se.strip()[:100])
    # filters after the removal: the same cases, machine 3 can appear in none
    phase_b(None, expected_after=set(remaining), tag="E", skip=("m3",))
    st = c.status()
    check("E: cluster status machine_count is 2", st.machine_count == 2, machine_count=st.machine_count, voters=st.voter_ids)
    out["after_removal_voters"] = st.voter_ids


def guarded(name, fn, *args):
    note(f"{name} starts", uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
    try:
        return fn(*args)
    except Exception as e:  # noqa: BLE001
        import traceback
        check(f"{name} ran to its end", False, error=f"{type(e).__name__}: {e}", trace=traceback.format_exc()[-1500:])
    finally:
        save()


def main():
    os.makedirs(OUT, exist_ok=True)
    out = RESULTS["data"]
    note("start", uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(), nca_sdk=Cluster.__module__)
    guarded("setup", setup)
    guarded("phase A", phase_a, out)
    guarded("phase B", phase_b, None)
    guarded("phase C", phase_c)
    guarded("phase D", phase_d, out)
    guarded("phase E", phase_e, out)
    note("end", uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
    save()
    bad = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    say(f"{len(RESULTS['checks'])} checks, {len(bad)} required failed")
    for c in bad[:60]:
        say("FAILED " + c["check"])
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
