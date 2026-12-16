#!/usr/bin/env python3
"""COR-076 on a live cluster: names outside the cluster go to the host resolver of the pod's machine.

Runs on the WSL host against a cluster made by ``up.sh`` (4 machines whose /etc/resolv.conf names the test
authoritative server, a CoreDNS container with the zone ``example.test``). Four apps:

  q      scale 3, port 8080 (``python -m http.server``), ``connects_to=["peer"]``
  bare   scale 3, ``port=None``, no ``connects_to``, no route: nothing declared
  peer   scale 1, port 8080 (a connection needs a target with a port); the app ``q`` connects to
  other  scale 1, ``port=None``; nobody connects to it

Every app carries ``dnsq.py`` (``files``). Query sets (id of a query = set<<12 | origin<<8 | machine<<4 | index,
origin 0 = the pod, 1 = the machine itself, so a line of the server's log names its asker):
  1  the 7 queries of the record, from one pod of ``q`` on each of 3 machines (21), and the same 7 from each
     of the 3 machines (host side, same tool in a container with the host network, so the source is the machine)
  2  the same, for ``bare`` (21 + 21; not counted in the record's 21)
  3  from the ``q`` pods: other.internal (no connection), marker.internal (not an app, answered by the test
     server), q.internal (own app), peer.internal (connected); from the machines: the first two
  4  from the ``bare`` pods: other.internal, peer.internal, bare.internal
analyze.py judges. The admin key is never printed.

Usage: run.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
"""
import concurrent.futures
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
REGISTRY = f"{live.SUBNET}.29:5000"
IMG = f"{REGISTRY}/live/py076:1"          # python:3.11-alpine
DNS_IP = f"{live.SUBNET}.40"
TOOL = open(os.path.join(HERE, "dnsq.py")).read()
MAIN = ["A:www.example.test", "AAAA:www.example.test", "CNAME:alias.example.test", "MX:example.test",
        "TXT:info.example.test", "TXT:big.example.test", "A:missing.example.test"]
INTERNAL_Q = ["A:other.internal", "A:marker.internal", "A:q.internal", "A:peer.internal"]
INTERNAL_BARE = ["A:other.internal", "A:peer.internal", "A:bare.internal"]
RAW = {"dns_ip": DNS_IP, "image": IMG, "main_queries": MAIN, "internal_q": INTERNAL_Q, "internal_bare": INTERNAL_BARE,
       "uptime": {}, "notes": [], "sets": {}}
T0 = time.time()


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = {"t": time.time(), "uptime": out}
    say(f"uptime {tag}: {out}")


def cluster_at(m):
    return Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key())


def build(app_id, scale):
    base = dict(image=IMG, files={"/opt/t/dnsq.py": TOOL}, scale=scale, reserved_cpu=0.1, reserved_memory="64Mi",
                stop_timeout="1s")
    if app_id == "q":
        return App("q", command=["python", "-m", "http.server", "8080"], port=8080, connects_to=["peer"], **base)
    if app_id == "peer":      # a connection needs a target with a primary port
        return App("peer", command=["python", "-m", "http.server", "8080"], port=8080, **base)
    return App(app_id, command=["sleep", "100000"], port=None, **base)


def m_of(pod):
    return "m" + str(int(pod.machine_id))


def pod_row(p):
    return {"id": p.id, "app": p.app_id, "slot": p.slot, "machine": m_of(p) if p.machine_id else None,
            "generation": p.generation, "image": p.image, "state": p.state, "ready": p.ready,
            "addresses": list(p.addresses)}


def container_of(pod):
    m = m_of(pod)
    alloc_at = pod.id.rsplit(":", 1)[1]
    out = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={pod.app_id}/main/{pod.slot}",
                  "--filter", f"label=nca.allocated_at={alloc_at}").split()
    if len(out) != 1:
        raise RuntimeError(f"{pod.id}: {len(out)} containers on {m}")
    return m, out[0]


def wait_ready(app_id, scale):
    c = cluster_at("m2")
    state = {"ids": None, "since": None}

    def ok():
        pods = c.apps.pods(app_id)
        ids = sorted(p.id for p in pods)
        if not (len(pods) == scale and all(p.state == "ready" and p.ready for p in pods)):
            state["ids"] = None
            return False
        now = time.monotonic()
        if state["ids"] != ids:
            state["ids"], state["since"] = ids, now
            return False
        return now - state["since"] >= 5

    t = time.time()
    live.wait_until(f"{app_id}: {scale} pods ready", ok, 420, every=1)
    say(f"{app_id}: {scale} pods ready after {time.time() - t:.1f}s")
    return c.apps.pods(app_id)


def settle(app_id):
    """Ready pods of the app, and one pod on each of 3 machines. Scale 3 first; scale 4 only if the scheduler put
    two pods of the app on one machine."""
    c = cluster_at("m2")
    for scale in (3, 4):
        if scale == 4:
            RAW["notes"].append(f"{app_id}: scale 3 did not give 3 machines; redeployed at scale 4")
            c.deploy(build(app_id, 4))
        pods = wait_ready(app_id, scale)
        by_machine = {}
        for p in sorted(pods, key=lambda p: p.slot):
            by_machine.setdefault(m_of(p), p)
        if len(by_machine) >= 3:
            chosen = [by_machine[k] for k in sorted(by_machine)][:3]
            say(f"{app_id}: chosen " + ", ".join(f"{p.id}@{m_of(p)}" for p in chosen))
            return pods, chosen
    raise RuntimeError(f"{app_id}: no 3 machines")


def pod_query(pod, id_base, queries):
    m, cid = container_of(pod)
    t0 = time.time()
    out = live.mx(m, "docker", "exec", cid, "python", "/opt/t/dnsq.py", "--server", "auto", "--id-base", hex(id_base),
                  "--timeout", "5", *queries, timeout=180)
    return {"origin": "pod", "machine": m, "pod": pod.id, "app": pod.app_id, "container": cid[:12],
            "address": pod.addresses[0], "t0": t0, "t1": time.time(), "id_base": id_base, "queries": queries,
            "data": json.loads(out)}


def host_query(m, id_base, queries):
    t0 = time.time()
    out = live.mx(m, "docker", "run", "--rm", "--network", "host", "-v", "/tmp/dnsq.py:/dnsq.py:ro", IMG, "python",
                  "/dnsq.py", "--server", "auto", "--id-base", hex(id_base), "--timeout", "5", *queries, timeout=180)
    return {"origin": "host", "machine": m, "t0": t0, "t1": time.time(), "id_base": id_base, "queries": queries,
            "data": json.loads(out)}


def qid(set_no, origin, machine):
    return (set_no << 12) | (origin << 8) | (int(machine[1:]) << 4)


def run_set(name, set_no, pods, pod_queries, host_queries):
    entry = {"set_no": set_no, "pod_runs": [], "host_runs": []}
    RAW["sets"][name] = entry
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
        futs = [ex.submit(pod_query, p, qid(set_no, 0, m_of(p)), pod_queries) for p in pods]
        entry["pod_runs"] = [f.result() for f in futs]
        if host_queries:
            futs = [ex.submit(host_query, m_of(p), qid(set_no, 1, m_of(p)), host_queries) for p in pods]
            entry["host_runs"] = [f.result() for f in futs]
    say(f"set {name}: {len(entry['pod_runs'])} pod runs, {len(entry['host_runs'])} host runs")
    uptime("set-" + name)
    save()


def snapshot(tag, c, machines):
    snap = {"pods": {}, "resolv_conf": {}, "daemon_dns_log": {}, "declarations": {}}
    for app in ("q", "bare", "peer", "other"):
        snap["pods"][app] = [pod_row(p) for p in c.apps.pods(app)]
    for m in machines:
        snap["resolv_conf"][m] = live.mx(m, "cat", "/etc/resolv.conf")
        snap["daemon_dns_log"][m] = live.mx(m, "sh", "-c", "journalctl -u nca --no-pager 2>/dev/null | grep -i 'pod DNS' | tail -3",
                                            check=False)
    for app in ("q", "bare"):
        snap["declarations"][app] = live.cli("m1", "app", "get", app)
    RAW[tag] = snap
    save()


def main():
    os.makedirs(OUT, exist_ok=True)
    c = cluster_at("m2")
    machines = ["m1", "m2", "m3", "m4"]
    RAW["machines"] = [{"id": m.id, "address": m.address, "role": m.role, "state": m.state} for m in c.machines.list()]
    RAW["version"] = live.mx("m1", "nca", "--version").strip()
    say(f"machines {len(RAW['machines'])}, {RAW['version']}")
    uptime("start")
    for m in machines:
        live.mx(m, "sh", "-c", "cat > /tmp/dnsq.py", input=TOOL)
        live.mx(m, "docker", "pull", IMG, timeout=300)
    c.deploy(build("q", 3), build("bare", 3), build("peer", 1), build("other", 1))
    uptime("deployed")
    q_all, q3 = settle("q")
    bare_all, bare3 = settle("bare")
    wait_ready("peer", 1)
    wait_ready("other", 1)
    time.sleep(5)
    snapshot("before", c, machines)
    RAW["pod_resolv"] = {}
    for p in q3 + bare3:
        m, cid = container_of(p)
        RAW["pod_resolv"][p.id] = live.mx(m, "docker", "exec", cid, "cat", "/etc/resolv.conf")
    RAW["chosen"] = {"q": [pod_row(p) for p in q3], "bare": [pod_row(p) for p in bare3]}
    RAW["t_queries_start"] = time.time()
    run_set("main-q", 1, q3, MAIN, MAIN)
    run_set("main-bare", 2, bare3, MAIN, MAIN)
    run_set("internal-q", 3, q3, INTERNAL_Q, INTERNAL_Q[:2])
    run_set("internal-bare", 4, bare3, INTERNAL_BARE, None)
    RAW["t_queries_end"] = time.time()
    snapshot("after", c, machines)
    uptime("end")
    save()


if __name__ == "__main__":
    try:
        main()
    finally:
        save()
