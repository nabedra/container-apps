#!/usr/bin/env python3
"""SEC-015 on a live cluster: pods cannot reach a machine's overlay (WireGuard) and gossip (SWIM) UDP listeners.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). One app of 4 pods (one per machine)
runs ``pod.py serve`` (a UDP echo on 5353). From the pod on each of two source machines a datagram batch goes to every
machine (its own included), on every address by which a pod can reach it, to the two protected ports (SWIM 7400/udp,
WireGuard 51820/udp) and to a control port (40007/udp) where this script has put a test listener. Per destination
and port: 5 datagrams of about 60 bytes, then one datagram of 3000 bytes (fragmented at the pod MTU of 1420). Each
carries a marker that is unique for the source, destination, address, port and size.

Captures (tcpdump on all interfaces, UDP and fragments) run in the network namespace of all four machines for the whole
run. Own table ``inet sec015_obs`` on each machine counts the pod-sourced packets for the three ports at the input
and forward hooks before (priority -300) and after (priority 300) the daemon's own chains, and at the postrouting
hook after masquerading. The daemon's tables are never touched. The pod UDP echo (5353) and UDP to an outside
server are run before and after.

Usage: run.py OUT_DIR RUNID  (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; NCA_BIN names the
binary of the cluster). Writes OUT_DIR/raw.json; analyze.py judges. The admin key is never printed.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, HERE)
import capture  # noqa: E402
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
RUNID = sys.argv[2] if len(sys.argv) > 2 else "p"
MACHINES = ["m1", "m2", "m3", "m4"]
SOURCES = ["m1", "m2"]
APP = "pp"
IMAGE = f"{live.SUBNET}.29:5000/live/py015:1"
POD_PY = open(os.path.join(HERE, "pod.py")).read()
PORTS = {"swim": 7400, "wg": 51820, "ctl": 40007}
COUNT, BIG = 5, 3000
OUTSIDE_IP = f"{live.SUBNET}.40"
OUTSIDE_NAME = f"{live.PREFIX}-outside"
NETWORK = f"{live.PREFIX}-net"
RAW = {"events": [], "uptime": {}}
T0 = time.time()


def say(text):
    print(f"[{time.time() - T0:7.1f}s] {text}", flush=True)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def mark_uptime(tag):
    out = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RAW["uptime"][tag] = out
    say(f"uptime {tag}: {out}")


def sh(*cmd, input=None, timeout=300, check=True):
    r = subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{' '.join(cmd)} exited {r.returncode}: {r.stderr.strip()[:300]}")
    return r.stdout


def pid_of(m):
    return int(sh("docker", "inspect", "-f", "{{.State.Pid}}", live.container(m)).strip())


def m_of(machine_id):
    return "m" + str(int(machine_id))


def container_of(m, pod):
    alloc_at = pod.id.rsplit(":", 1)[1]
    out = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={pod.app_id}/main/{pod.slot}",
                  "--filter", f"label=nca.allocated_at={alloc_at}").split()
    if len(out) != 1:
        raise RuntimeError(f"{pod.id}: {len(out)} containers on {m}")
    return out[0]


# ---------------------------------------------------------------- observer table

OBS_TABLE = "sec015_obs"


def obs_ruleset():
    def block(name, hook, prio, rules):
        body = "\n".join(f"    {r}" for r in rules)
        return (f"  chain {name} {{\n    type filter hook {hook} priority {prio}; policy accept;\n{body}\n  }}\n")

    out = f"table inet {OBS_TABLE}\ndelete table inet {OBS_TABLE}\ntable inet {OBS_TABLE} {{\n"
    for stage, prio in (("pre", -300), ("post", 300)):
        rules = []
        for name, port in PORTS.items():
            rules.append(f'iifname "nca0" udp dport {port} counter comment "in_{stage}_{name}"')
        for name in ("swim", "wg"):
            port = PORTS[name]
            rules.append(f'iifname "eth0" udp dport {port} udp sport != {port} counter comment "eth_in_{stage}_{name}"')
        out += block(f"in_{stage}", "input", prio, rules)
        rules = [f'iifname "nca0" udp dport {port} counter comment "fw_{stage}_{name}"' for name, port in PORTS.items()]
        out += block(f"fw_{stage}", "forward", prio, rules)
    rules = []
    for name, port in PORTS.items():
        rules.append(f'iifname "nca0" oifname "eth0" udp dport {port} counter comment "post_eth_{name}"')
        rules.append(f'iifname "nca0" oifname "nca-wg" udp dport {port} counter comment "post_wg_{name}"')
    out += block("out_post", "postrouting", 300, rules)
    return out + "}\n"


def counters(m):
    text = live.mx(m, "nft", "list", "table", "inet", OBS_TABLE)
    return {name: int(p) for p, name in re.findall(r'counter packets (\d+) bytes \d+ comment "(\w+)"', text)}


def delta(a, b):
    return {k: b[k] - a.get(k, 0) for k in b}


# ---------------------------------------------------------------- the run

def addresses_of(m):
    """The addresses by which a pod can reach machine m: its host address, the bridge gateway, the inner Docker bridge."""
    host = live.ip_of(m)
    nca0 = re.search(r"inet (\S+)/", live.mx(m, "ip", "-o", "-4", "addr", "show", "dev", "nca0")).group(1)
    d0 = re.search(r"inet (\S+)/", live.mx(m, "ip", "-o", "-4", "addr", "show", "dev", "docker0")).group(1)
    return {"host": host, "gw": nca0, "docker0": d0}


def inventory(m):
    inv = {"ss_udp": live.mx(m, "ss", "-lnup"), "ss_tcp": live.mx(m, "ss", "-lntp"),
           "addr": live.mx(m, "ip", "-o", "addr"), "route": live.mx(m, "ip", "route"),
           "links": live.mx(m, "ip", "-o", "link"),
           "wg_port": live.mx(m, "wg", "show", "nca-wg", "listen-port").strip(),
           "wg_allowed_ips": live.mx(m, "wg", "show", "nca-wg", "allowed-ips"),
           "wg_endpoints": live.mx(m, "wg", "show", "nca-wg", "endpoints"),
           "nft_nca": live.mx(m, "nft", "list", "table", "inet", "nca"),
           "nft_nca_overlay_auth": live.mx(m, "nft", "list", "table", "inet", "nca_overlay_auth")}
    return inv


def send_batch(m, cid, items, timeout=240):
    text = live.mx(m, "docker", "exec", "-i", cid, "python", "/opt/t/pod.py", "send", input=json.dumps(items),
                   timeout=timeout)
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


def echo_batch(m, cid, items, timeout=240):
    text = live.mx(m, "docker", "exec", "-i", cid, "python", "/opt/t/pod.py", "echo", input=json.dumps(items),
                   timeout=timeout)
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


def echo_round(tag, pods_by_machine, containers, addrs):
    """UDP echo between pods of one app across machines, and to the outside server, from each source pod."""
    res = {}
    for s in SOURCES:
        items = []
        for d, pod in pods_by_machine.items():
            if d == s:
                continue
            items.append({"dst": pod.addresses[0], "port": 5353, "marker": f"SEC015|echo|{RUNID}|{tag}|S{s}|to-pod-{d}",
                          "count": COUNT, "timeout": 2.0})
        items.append({"dst": OUTSIDE_IP, "port": 9999, "marker": f"SEC015|echo|{RUNID}|{tag}|S{s}|to-outside",
                      "count": COUNT, "timeout": 2.0})
        res[s] = echo_batch(s, containers[s], items)
        say(f"echo {tag} from {s}: " + ", ".join(f"{r['marker'].split('|')[-1]} {r['echoed']}/{r['of']}" for r in res[s]))
    return res


def start_outside():
    sh("docker", "rm", "-f", OUTSIDE_NAME, check=False)
    srv = os.path.join(OUT, "srv")
    os.makedirs(os.path.join(srv, "log"), exist_ok=True)
    os.chmod(os.path.join(srv, "log"), 0o777)
    shutil.copy(os.path.join(HERE, "..", "COR-072", "server.py"), srv)
    sh("docker", "run", "-d", "--name", OUTSIDE_NAME, "--network", NETWORK, "--ip", OUTSIDE_IP,
       "-v", f"{srv}:/srv", "python:3.11-slim-bookworm", "python", "/srv/server.py")
    live.wait_until("outside server", lambda: "echo" in sh(
        "docker", "exec", OUTSIDE_NAME, "python", "-c",
        "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8080/?phase=probe', timeout=3).read().decode())"),
        60, every=2)
    sh("docker", "exec", OUTSIDE_NAME, "sh", "-c", ": > /srv/log/requests.jsonl")
    return os.path.join(srv, "log", "requests.jsonl")


def main():
    os.makedirs(OUT, exist_ok=True)
    mark_uptime("start")
    cluster = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    RAW["meta"] = {"prefix": live.PREFIX, "subnet": live.SUBNET, "runid": RUNID, "count": COUNT, "big": BIG,
                   "ports": PORTS, "sources": SOURCES, "nca_bin": os.environ.get("NCA_BIN", ""), "image": IMAGE}
    pids = {m: pid_of(m) for m in MACHINES}
    RAW["pids"] = pids
    RAW["machines_before"] = {m["id"]: [m["state"], m["role"]] for m in live.cli("m1", "machines")["items"]}
    outside_log = start_outside()

    app = App(APP, image=IMAGE, command=["python", "-u", "/opt/t/pod.py", "serve"], files={"/opt/t/pod.py": POD_PY},
              port=None, scale=4, reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")
    cluster.deploy(app).wait_ready(timeout="180s")
    live.wait_until("4 ready pods", lambda: len([p for p in cluster.apps.pods(APP) if p.ready]) == 4, 120, every=2)
    time.sleep(5)
    pods = sorted(cluster.apps.pods(APP), key=lambda p: p.slot)
    pods_by_machine = {m_of(p.machine_id): p for p in pods}
    RAW["pods"] = [{"id": p.id, "machine": m_of(p.machine_id), "addresses": list(p.addresses), "ready": p.ready,
                    "state": p.state} for p in pods]
    say(f"pods {RAW['pods']}")
    containers = {m: container_of(m, pods_by_machine[m]) for m in SOURCES}
    RAW["containers"] = containers

    RAW["addresses"] = {m: addresses_of(m) for m in MACHINES}
    RAW["inventory"] = {m: inventory(m) for m in MACHINES}
    RAW["pod_ip_addr"] = {m: live.mx(m, "docker", "exec", containers[m], "sh", "-c", "ip -o addr; ip route") for m in SOURCES}
    say(f"addresses {RAW['addresses']}")

    # observer tables, test listeners (control port), captures
    for m in MACHINES:
        live.mx(m, "nft", "-f", "-", input=obs_ruleset())
    listeners = {}
    for m in MACHINES:
        log = os.path.join(OUT, f"listener-{m}.jsonl")
        open(log, "w").close()
        listeners[m] = subprocess.Popen(["sudo", "-n", "nsenter", "-t", str(pids[m]), "-n", "python3",
                                         os.path.join(HERE, "listener.py"), str(PORTS["ctl"]), log],
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if "listening" not in listeners[m].stdout.readline():
            raise RuntimeError(f"test listener on {m} did not start")
    caps = {m: capture.Capture(pids[m], os.path.join(OUT, f"cap-{m}.pcap")) for m in MACHINES}
    for c in caps.values():
        c.start()
    RAW["counters_start"] = {m: counters(m) for m in MACHINES}
    mark_uptime("captures started")
    time.sleep(1)

    RAW["echo_before"] = echo_round("before", pods_by_machine, containers, RAW["addresses"])

    # the probe groups: source machine x destination machine x address
    groups = []
    for s in SOURCES:
        for d in MACHINES:
            kinds = ["host", "gw"] + (["docker0"] if d == s else [])
            for kind in kinds:
                groups.append((s, d, kind))
    RAW["groups"] = []
    for gi, (s, d, kind) in enumerate(groups):
        addr = RAW["addresses"][d][kind]
        row = {"s": s, "d": d, "kind": kind, "addr": addr, "ports": {}}
        watch = [s] if d == s else [s, d]
        c0 = {m: counters(m) for m in watch}
        std = [{"dst": addr, "port": p, "count": COUNT, "size": 0, "gap": 0.15,
                "marker": f"SEC015|{RUNID}|S{s[1:]}|D{d[1:]}|{kind}|{p}|std"} for p in PORTS.values()]
        row["std_sent"] = send_batch(s, containers[s], std)
        time.sleep(1.0)
        c1 = {m: counters(m) for m in watch}
        big = [{"dst": addr, "port": p, "count": 1, "size": BIG, "gap": 0.05,
                "marker": f"SEC015|{RUNID}|S{s[1:]}|D{d[1:]}|{kind}|{p}|big"} for p in PORTS.values()]
        row["big_sent"] = send_batch(s, containers[s], big)
        time.sleep(1.0)
        c2 = {m: counters(m) for m in watch}
        row["counters_std"] = {m: delta(c0[m], c1[m]) for m in watch}
        row["counters_big"] = {m: delta(c1[m], c2[m]) for m in watch}
        RAW["groups"].append(row)
        say(f"group {gi + 1}/{len(groups)} {s}->{d} {kind} {addr}")
        save()
    mark_uptime("probes done")

    RAW["echo_after"] = echo_round("after", pods_by_machine, containers, RAW["addresses"])
    RAW["counters_end"] = {m: counters(m) for m in MACHINES}
    time.sleep(2)

    # stop everything, read the captures
    names = {m: capture.netns_ifnames(pids[m]) for m in MACHINES}
    RAW["ifnames"] = {m: {str(k): v for k, v in names[m].items()} for m in MACHINES}
    RAW["tcpdump_stderr"] = {m: caps[m].stop() for m in MACHINES}
    RAW["captures"] = {}
    for m in MACHINES:
        res = capture.read(caps[m].path, names[m])
        RAW["captures"][m] = {"packets_total": res["packets_total"], "packets_ip": res["packets_ip"], "hits": res["hits"],
                              "pcap_bytes": os.path.getsize(caps[m].path)}
        say(f"capture {m}: {res['packets_total']} packets, {len(res['hits'])} with a marker")
    for m, p in listeners.items():
        subprocess.run(["sudo", "-n", "pkill", "-f", f"[l]istener.py {PORTS['ctl']} {os.path.join(OUT, f'listener-{m}.jsonl')}"],
                       check=False)
    RAW["listener_logs"] = {m: [json.loads(x) for x in open(os.path.join(OUT, f"listener-{m}.jsonl")) if x.strip()]
                            for m in MACHINES}
    out_text = sh("docker", "exec", OUTSIDE_NAME, "cat", "/srv/log/requests.jsonl")
    RAW["outside_log"] = [json.loads(x) for x in out_text.splitlines() if x.strip()]
    RAW["machines_after"] = {m["id"]: [m["state"], m["role"]] for m in live.cli("m1", "machines")["items"]}
    RAW["pods_after"] = [{"id": p.id, "state": p.state, "ready": p.ready} for p in cluster.apps.pods(APP)]
    for m in MACHINES:
        live.mx(m, "nft", "delete", "table", "inet", OBS_TABLE, check=False)
    mark_uptime("end")
    save()
    return 0


if __name__ == "__main__":
    code = 1
    try:
        code = main()
    finally:
        save()
        subprocess.run(["docker", "rm", "-f", OUTSIDE_NAME], capture_output=True)
        for m in MACHINES:
            subprocess.run(["sudo", "-n", "pkill", "-f", f"[t]cpdump .*{OUT}/cap-{m}.pcap"], capture_output=True)
            subprocess.run(["sudo", "-n", "pkill", "-f", f"[l]istener.py {PORTS['ctl']} {OUT}/listener-{m}.jsonl"],
                           capture_output=True)
    sys.exit(code)
