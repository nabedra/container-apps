#!/usr/bin/env python3
"""COR-010 - Join enrols a machine through any controller.

Run on the WSL host beside a fleet of 5 idle machines made by ``helpers/shared/fleet.sh up`` (environment as
there: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK). Expectations: ``expectations.md`` (fixed before the run).

    python3 check.py live3 OUT_DIR          one run on m1, m2, m3 (the live cluster of 3 machines)
    python3 check.py seeds OUT_DIR 1 20     seeds 1..20, each a new cluster of 5 machines (the simulated cluster
                                            of 5 nodes, run on the live fleet)
    python3 check.py seeds OUT_DIR 7 7      one seed again

Writes OUT_DIR/<part>.log (one line per event) and OUT_DIR/<part>.json (every observation). No key, token or
certificate is written: the join token lives in memory, the admin key in $LIVE_WORK (0600), and the answer of
``nca join`` is reduced to its member names.
"""
import json
import os
import random
import re
import socket
import sys
import time
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

FLEET = ["m1", "m2", "m3", "m4", "m5"]
IMG = f"{R.REGISTRY}/live/busybox:stable"
TEST_CPU = 1.0
TEST_MEM = 256 * 1024 * 1024
JOIN_BOUND = 30.0
POD_BOUND = 60.0
LOAD_LIMIT = 8.0
ARCH = {"x86_64": "amd64", "aarch64": "arm64"}

LOGF = None
checks = []  # (scope, name, ok, detail)


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} load {R.load()} {msg}"
    print(line, flush=True)
    if LOGF:
        LOGF.write(line + "\n")
        LOGF.flush()


def check(scope, name, ok, detail=""):
    checks.append({"scope": scope, "check": name, "ok": bool(ok), "detail": detail})
    log(f"{'ok  ' if ok else 'FAIL'} [{scope}] {name} {detail}")
    return ok


def wait_load():
    """QUIET.md: below 8 (1 min) before a counted part; every 30 s for up to 30 min, then run anyway."""
    t0 = time.time()
    while float(R.load()) >= LOAD_LIMIT and time.time() - t0 < 1800:
        time.sleep(30)
    waited = round(time.time() - t0)
    log(f"load wait: {waited} s, load now {R.load()}" + (" (limit not reached, run anyway)" if float(R.load()) >= LOAD_LIMIT else ""))
    return waited


def uptime():
    return R.run(["uptime"])[1].decode().strip()


# ---- machines -------------------------------------------------------------------------------------------------

def reset(machines=FLEET):
    """Every machine back to idle: ``nca uninstall --purge`` then ``nca install`` (pods, network, state gone)."""
    t0 = time.time()
    for m in machines:
        rc, _, err = R.mx(m, "nca", "uninstall", "--purge")
        rc2, _, err2 = R.mx(m, "nca", "install")
        ok = R.wait_until("socket", lambda: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, every=0.5)
        rc3, st = R.nca(m, "status")
        idle = isinstance(st, dict) and st.get("local", {}).get("initialised") is False
        pods = [r["name"] for r in R.inner_ps(m) if r["alloc"]]
        if rc or rc2 or not ok or not idle or pods:
            log(f"RESET PROBLEM {m}: uninstall {rc} install {rc2} socket {ok} idle {idle} pods {pods} {err[-100:]!r} {err2[-100:]!r}")
            raise RuntimeError(f"reset of {m} failed")
    log(f"reset of {' '.join(machines)}: {time.time() - t0:.1f} s")


def local(m):
    """Facts a machine reports about itself."""
    ipaddr = R.mx(m, "ip", "-4", "-o", "addr", "show", "eth0")[1].decode()
    ip = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", ipaddr).group(1)
    arch = R.mx(m, "uname", "-m")[1].decode().strip()
    ver = R.mx(m, "nca", "version")[1].decode().strip()
    cpu = R.mx(m, "cat", "/sys/fs/cgroup/cpu.max")[1].decode().split()
    mem = R.mx(m, "cat", "/sys/fs/cgroup/memory.max")[1].decode().strip()
    return {"ip": ip, "address": f"{ip}:7400", "uname_m": arch, "nca_version_line": ver,
            "version": ver.split()[1] if len(ver.split()) > 1 else None,
            "cgroup_cpu": (int(cpu[0]) / int(cpu[1])) if cpu and cpu[0].isdigit() else None,
            "cgroup_memory": int(mem) if mem.isdigit() else None}


def tcp_ok(address, timeout=3.0):
    host, port = address.rsplit(":", 1)
    try:
        socket.create_connection((host, int(port)), timeout=timeout).close()
        return True
    except OSError:
        return False


# ---- apps -----------------------------------------------------------------------------------------------------

def spec(app_id, requires=None):
    return {"id": app_id, "image": IMG, "command": ["sh", "-c", "exec httpd -f -p 8080 -h /etc"], "env": {},
            "reserved_cpu": TEST_CPU, "max_cpu": None, "reserved_memory": TEST_MEM, "max_memory": None, "files": {},
            "stop_timeout": 1000, "labels": {}, "requires": requires or {}, "connects_to": [], "port": 8080,
            "health": None, "metrics_port": None, "routes": [], "volumes": {}, "scale": 1, "max_runtime": None}


def deploy(api, app_id, requires=None):
    st, body = api.call("POST", "/v3/deploy", body={"resources": [{"kind": "app", "spec": spec(app_id, requires)}]})
    if st != 200:
        raise RuntimeError(f"deploy {app_id}: {st} {str(body)[:200]}")


def pod(api, app_id):
    st, body = api.call("GET", f"/v3/apps/{app_id}/pods")
    items = body.get("items") if isinstance(body, dict) else None
    return items[0] if items else None


def wait_pod(api, app_id, t_from, bound, want_machine=None):
    """Poll every 0.4 s: returns (seconds from t_from until placed, until ready, last pod) with None for what never came."""
    placed = ready = None
    last = None
    while time.time() - t_from < bound:
        try:
            p = pod(api, app_id)
        except Exception as e:  # noqa: BLE001
            p = None
            last = {"error": repr(e)[:100]}
        if p:
            last = p
            if placed is None and p.get("machine_id"):
                placed = time.time() - t_from
            if p.get("state") == "ready" and p.get("ready") and (want_machine is None or p.get("machine_id") == want_machine):
                ready = time.time() - t_from
                break
        time.sleep(0.4)
    return placed, ready, last


def machines(api):
    return api.items("/v3/machines")


def by_addr(ms, address):
    return next((m for m in ms if m["address"] == address), None)


# ---- the sequence ---------------------------------------------------------------------------------------------

def kind_of(m):
    return {"leader": "leader", "follower": "voter", "learner": "standby", None: "worker"}.get(m.get("raft_role"), "?")


def join_node(S, k, role, ingress, peer_node, jitter=0.0):
    """Node k joins through node ``peer_node``. Returns the record of the join (also appended to S['joins'])."""
    scope = f"{S['name']} node{k}"
    m = S["M"][k]                    # the container that plays node k
    api = S["api"]
    rec = {"node": k, "machine_container": m, "role": role, "ingress": ingress, "peer_node": peer_node,
           "peer_container": S["M"][peer_node], "jitter_s": round(jitter, 2)}
    S["joins"].append(rec)
    me = local(m)
    rec["self_report"] = me
    # fill every enrolled machine that is not full yet
    for j in range(1, k):
        mid = S["ids"][j]
        cur = next(x for x in machines(api) if x["id"] == mid)
        if cur["resources"]["available"]["cpu"] >= TEST_CPU:
            R.nca(S["M"][1], "machine", "label", mid, f"cor010=n{j}")
            deploy(api, f"f-n{j}", {"cor010": f"n{j}"})
            _, rd, p = wait_pod(api, f"f-n{j}", time.time(), 60, mid)
            log(f"filler f-n{j} on node {j}: ready after {rd}")
            rec.setdefault("fillers", []).append({"node": j, "app": f"f-n{j}", "ready_s": rd})
    app = f"t-{k}"
    deploy(api, app)
    time.sleep(2.0)
    ms = machines(api)
    cli = R.nca(S["M"][1], "machines")
    cli_items = cli[1].get("items", []) if cli[0] == 0 and isinstance(cli[1], dict) else []
    p0 = pod(api, app)
    status = R.nca(m, "status")[1]
    rec["before"] = {
        "machines_api": len(ms), "machines_cli": len(cli_items),
        "addresses": [x["address"] for x in ms],
        "available_cpu": {x["id"]: x["resources"]["available"]["cpu"] for x in ms},
        "available_memory": {x["id"]: x["resources"]["available"]["memory"] for x in ms},
        "test_pod": {"state": p0 and p0.get("state"), "machine_id": p0 and p0.get("machine_id"), "message": p0 and p0.get("message")},
        "joiner_initialised": status.get("local", {}).get("initialised") if isinstance(status, dict) else None,
    }
    check(scope, "E1 absent from nca machines (api and cli) before the join, count k-1, joiner not initialised",
          by_addr(ms, me["address"]) is None and by_addr(cli_items, me["address"]) is None
          and len(ms) == k - 1 and len(cli_items) == k - 1 and rec["before"]["joiner_initialised"] is False,
          f"api {len(ms)} cli {len(cli_items)} initialised {rec['before']['joiner_initialised']}")
    full = all(x["resources"]["available"]["cpu"] < TEST_CPU for x in ms)
    check(scope, "E2 every enrolled machine is full (available cpu < 1.0) and the test pod is pending with no machine",
          full and p0 is not None and p0.get("state") == "pending" and p0.get("machine_id") is None,
          f"available cpu {sorted(rec['before']['available_cpu'].values())} pod {rec['before']['test_pod']}")
    peer = by_addr(ms, f"{R.ip(S['M'][peer_node])}:7400")
    peer_status = R.nca(S["M"][peer_node], "status")[1]
    rec["peer_before"] = {"id": peer["id"], "role": peer["role"], "raft_role": peer.get("raft_role"), "kind": kind_of(peer),
                          "local_role": peer_status.get("local", {}).get("role") if isinstance(peer_status, dict) else None,
                          "leader_id": next((x["id"] for x in ms if x.get("raft_role") == "leader"), None)}
    log(f"{scope}: {role} {'--ingress ' if ingress else ''}through node {peer_node} ({S['M'][peer_node]}), a {rec['peer_before']['kind']} "
        f"(local role {rec['peer_before']['local_role']}), leader {rec['peer_before']['leader_id']}")
    time.sleep(jitter)
    token = R.invite(S["M"][1], role)
    args = ["join", "--peer", f"{R.ip(S['M'][peer_node])}:7400", "--token-stdin", "--advertise", me["address"]]
    if ingress:
        args.append("--ingress")
    load_before = R.load()
    t0 = time.time()
    rc, body = R.nca(m, *args, input=(token + "\n").encode())
    took = time.time() - t0
    t_ret = time.time()
    del token
    rec["join"] = {"rc": rc, "seconds": round(took, 2), "load_at_start": load_before, "load_at_return": R.load(),
                   "answer_members": sorted(body.keys()) if isinstance(body, dict) else None,
                   "error_text": None if rc == 0 else str(body)[:300], "uptime": uptime()}
    check(scope, "E3 join exits 0 within 30 s", rc == 0 and took <= JOIN_BOUND,
          f"rc {rc} {took:.2f} s load {load_before}->{R.load()}")
    if rc:
        return rec
    ms = machines(api)
    new = by_addr(ms, me["address"])
    rec["first_read_seconds_after_return"] = round(time.time() - t_ret, 2)
    if new is None:
        check(scope, "E4 machine listed after the join", False, "not listed")
        return rec
    S["ids"][k] = new["id"]
    rec["machine"] = new
    age = time.time() - new["last_seen"] / 1000 if new.get("last_seen") else None
    reach = tcp_ok(new["address"])
    check(scope, "E4 active and reachable right after the return", new["state"] == "active" and reach and age is not None and age <= 15,
          f"state {new['state']} last_seen age {age if age is None else round(age, 1)} s tcp {reach} (first read {rec['first_read_seconds_after_return']} s after the return)")
    check(scope, "E5 address, architecture and daemon version equal what the machine reports",
          new["address"] == me["address"] and new["architecture"] == ARCH.get(me["uname_m"], me["uname_m"]) and new["daemon_version"] == me["version"],
          f"api {new['address']} {new['architecture']} {new['daemon_version']} | ip addr {me['address']}, uname -m {me['uname_m']}, nca version {me['version']}")
    check(scope, f"E6 role {role}, ingress {ingress}", new["role"] == role and new["ingress"] is ingress,
          f"role {new['role']} ingress {new['ingress']}")
    res = new["resources"]
    shape = all(isinstance(res.get(a, {}).get(b), (int, float)) for a in ("capacity", "allocatable", "allocated", "available") for b in ("cpu", "memory", "disk"))
    arith = shape and all(res["allocatable"][b] <= res["capacity"][b] and abs(res["available"][b] - (res["allocatable"][b] - res["allocated"][b])) < 1e-6
                          for b in ("cpu", "memory", "disk"))
    alloc_ok = (res["allocated"]["cpu"], res["allocated"]["memory"]) in ((0, 0), (TEST_CPU, TEST_MEM)) if shape else False
    check(scope, "E7 measured resources present, allocatable <= capacity, available = allocatable - allocated, allocated 0 or the test pod",
          shape and arith and alloc_ok, json.dumps(res))
    rec["info_capacity_vs_cgroup"] = {"capacity_cpu": res["capacity"]["cpu"], "cgroup_cpu": me["cgroup_cpu"],
                                     "capacity_memory": res["capacity"]["memory"], "cgroup_memory": me["cgroup_memory"]}
    placed, ready, last = wait_pod(api, app, t_ret, POD_BOUND, new["id"])
    rec["pod"] = {"app": app, "placed_s": placed and round(placed, 2), "ready_s": ready and round(ready, 2),
                  "machine_id": last and last.get("machine_id"), "state": last and last.get("state"), "load_at_ready": R.load()}
    rows = [r for r in R.inner_ps(m) if r["alloc"] == f"{app}/main/0"]
    rec["pod"]["container"] = [{"name": r["name"], "status": r["status"]} for r in rows]
    check(scope, "E8 test pod ready on the new machine within 60 s after the join returned, container up there",
          ready is not None and last.get("machine_id") == new["id"] and len(rows) == 1 and rows[0]["status"].startswith("Up"),
          f"placed {placed and round(placed, 2)} s ready {ready and round(ready, 2)} s after return, load {R.load()}; containers {rec['pod']['container']}")
    # not judged (added after the live run of 3 machines showed last_seen null for a worker at the first read):
    # when does last_seen first read non-null, in seconds after the join returned
    seen = None
    while time.time() - t_ret < 30:
        cur = by_addr(machines(api), me["address"])
        if cur and cur.get("last_seen"):
            seen = round(time.time() - t_ret, 2)
            break
        time.sleep(0.5)
    rec["last_seen_first_non_null_s_after_return"] = seen
    rec["last_seen_null_at_first_read"] = new.get("last_seen") is None
    after = by_addr(machines(api), me["address"])
    st_after = R.nca(m, "status")[1]
    rec["after"] = {"state": after and after["state"], "raft_role": after and after.get("raft_role"),
                    "local_role": st_after.get("local", {}).get("role") if isinstance(st_after, dict) else None,
                    "initialised": st_after.get("local", {}).get("initialised") if isinstance(st_after, dict) else None}
    R.nca(S["M"][1], "machine", "label", new["id"], f"cor010=n{k}")
    return rec


def setup(S):
    key = R.init_cluster(S["M"][1], f"cor010-{S['name']}", tag=S["name"])
    S["api"] = R.Api(R.ip(S["M"][1]), key)
    ms = machines(S["api"])
    S["ids"] = {1: ms[0]["id"]}
    R.nca(S["M"][1], "machine", "label", S["ids"][1], "cor010=n1")
    S["init"] = {"machine": ms[0]["id"], "count": len(ms), "state": ms[0]["state"], "raft_role": ms[0].get("raft_role")}
    log(f"{S['name']}: init on {S['M'][1]}: {S['init']}")


def finish(S, n):
    ms = machines(S["api"])
    st = R.nca(S["M"][1], "cluster", "status")[1]
    S["final"] = {"count": len(ms), "states": [x["state"] for x in ms], "roles": {x["id"]: [x["role"], x.get("raft_role"), x["ingress"]] for x in ms},
                  "voter_ids": st.get("voter_ids") if isinstance(st, dict) else None, "leader_id": st.get("leader_id") if isinstance(st, dict) else None}
    check(S["name"], f"cluster ends with {n} machines, all active", len(ms) == n and all(x["state"] == "active" for x in ms), json.dumps(S["final"]))


def run_live3(out):
    S = {"name": "live3", "M": {1: "m1", 2: "m2", 3: "m3"}, "joins": []}
    setup(S)
    join_node(S, 2, "controller", True, 1)
    # node 3: through a controller that is not the leader (node 2)
    leader = next(x["id"] for x in machines(S["api"]) if x.get("raft_role") == "leader")
    peers = [j for j in (1, 2) if S["ids"][j] != leader]
    check("live3", "node 3 joins through a controller that is not the leader", len(peers) == 1, f"leader {leader}, candidates {peers}")
    join_node(S, 3, "worker", False, peers[0])
    finish(S, 3)
    # extra probe from the specification: a worker is not a join peer
    token = R.invite(S["M"][1], "worker")
    rc, body = R.nca("m4", "join", "--peer", f"{R.ip('m3')}:7400", "--token-stdin", "--advertise", f"{R.ip('m4')}:7400", input=(token + "\n").encode())
    del token
    n = len(machines(S["api"]))
    S["worker_peer_probe"] = {"rc": rc, "answer": str(body)[:300], "machines_after": n}
    check("live3", "extra: a join through a worker is refused and adds no machine", rc != 0 and n == 3, f"rc {rc} machines {n} {str(body)[:200]!r}")
    return S


def run_seed(seed, out):
    rng = random.Random(seed)
    perm = rng.sample(FLEET, 5)
    S = {"name": f"seed{seed}", "seed": seed, "M": {i + 1: perm[i] for i in range(5)}, "joins": []}
    log(f"seed {seed}: node -> container {S['M']}")
    setup(S)
    join_node(S, 2, "controller", True, 1, jitter=rng.uniform(0, 2))
    leader = next(x["id"] for x in machines(S["api"]) if x.get("raft_role") == "leader")
    peers = [j for j in (1, 2) if S["ids"][j] != leader]
    check(S["name"], "node 3 joins through a controller that is not the leader", len(peers) == 1, f"leader {leader}, candidates {peers}")
    join_node(S, 3, "worker", False, peers[0], jitter=rng.uniform(0, 2))
    for k in (4, 5):
        role = rng.choice(["worker", "controller"])
        ingress = rng.random() < 0.5
        ctrl = [j for j in range(1, k) if next(x for x in machines(S["api"]) if x["id"] == S["ids"][j])["role"] == "controller"]
        peer = rng.choice(ctrl)
        join_node(S, k, role, ingress, peer, jitter=rng.uniform(0, 2))
    finish(S, 5)
    return S


def main():
    global LOGF
    part, out = sys.argv[1], sys.argv[2]
    os.makedirs(out, exist_ok=True)
    LOGF = open(os.path.join(out, f"{part}.log"), "a")
    results = []
    log(f"START {part} {' '.join(sys.argv[3:])}")
    seeds = [None] if part == "live3" else range(int(sys.argv[3]), int(sys.argv[4]) + 1)
    for seed in seeds:
        name = "live3" if part == "live3" else f"seed{seed}"
        waited = wait_load()
        start = {"uptime": uptime(), "load_wait_s": waited}
        log(f"{name} start: {start['uptime']}")
        n0 = len(checks)
        try:
            reset()
            S = run_live3(out) if part == "live3" else run_seed(seed, out)
        except Exception:  # noqa: BLE001
            S = {"name": name, "seed": seed, "harness_exception": traceback.format_exc()[-1500:]}
            log(f"HARNESS EXCEPTION in {name}: {S['harness_exception'][-400:]}")
        S.pop("api", None)
        S["start"] = start
        S["end_uptime"] = uptime()
        S["checks"] = checks[n0:]
        results.append(S)
        log(f"{name} end: {S['end_uptime']}; {sum(c['ok'] for c in S['checks'])} of {len(S['checks'])} checks ok")
        with open(os.path.join(out, f"{part}.json"), "w") as f:
            json.dump(results, f, indent=1, default=str)
    ok = sum(c["ok"] for c in checks)
    log(f"DONE {part}: {ok} of {len(checks)} checks ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
