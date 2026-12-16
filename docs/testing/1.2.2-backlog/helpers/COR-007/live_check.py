#!/usr/bin/env python3
"""The live part of COR-007, COR-008 and COR-009: one cluster of three Docker machines (LIVE_MACHINES=3).

    LIVE_PREFIX=nca-bl-cor007 LIVE_SUBNET_PREFIX=172.31.250 LIVE_CLONE=t17 LIVE_MACHINES=3 \\
      ~/nca123/bin/live prepare            # three machines, the client container, the fixture registry
    python3 live_check.py LOGFILE          # this script: the whole sequence below; it never prints the key
    ... ~/nca123/bin/live clean

Sequence: check that 10.200.0.0/16 overlaps nothing of the fixture; install nca on m1 only (m2 and m3 have no daemon
yet); `nca init --pod-cidr 10.200.0.0/16 --machine-prefix 24` on m1 and read the 30 s items of COR-007 (cluster status,
machine get, `Cluster(url, api_key=key).status()` from the client container); deploy a one-pod app with a route and
wait for its pod (60 s); look for the key in /etc/nca, /var/lib/nca, /run/nca and the journal of m1; then install nca on
m2 and m3, join m2 with --ingress (controller) and m3 without it (worker); read `docker network inspect nca` on each
machine (COR-008) and `ingress` and the proxy containers on each machine (COR-009).

The API key and the join tokens live in memory only; every line is scrubbed of them.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import live as L  # noqa: E402  (helpers/shared/live.py: PREFIX, SUBNET, mx, ip_of, container)

NCA_BIN = os.path.expanduser(os.environ.get("NCA_BIN", "~/nca123/rel/nca-62699a1a"))
CIDR = ipaddress.ip_network("10.200.0.0/16")
LOG = None
SECRETS: list[str] = []
CHECKS: list[dict] = []
KEY = ""
KEY_PATTERN = re.compile(r"nca_v1\.[A-Za-z0-9._~+/=-]+")


def scrub(text: str) -> str:
    for secret in SECRETS:
        text = text.replace(secret, "<secret>")
    return KEY_PATTERN.sub("nca_v1.<redacted>", text)


def say(message: str = "") -> None:
    line = scrub(message)
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def check(rec: str, name: str, ok: bool, detail: str = "", group: str = "criteria") -> bool:
    CHECKS.append({"rec": rec, "name": name, "ok": bool(ok), "detail": scrub(detail), "group": group})
    say(f"CHECK [{rec} {group}] {name}: {'PASS' if ok else 'FAIL'}" + (f" ({detail})" if detail else ""))
    return bool(ok)


def load() -> str:
    return " ".join(Path("/proc/loadavg").read_text().split()[:3])


def run(cmd: list[str], timeout: float = 120, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=timeout, input=stdin,
                          stdin=None if stdin is not None else subprocess.DEVNULL)


def mx(machine: str, *cmd: str, input: str | None = None, timeout: float = 120, check_exit: bool = True) -> str:
    r = run(["docker", "exec", "-i", L.container(machine), *cmd], timeout=timeout, stdin=input)
    if check_exit and r.returncode:
        raise RuntimeError(f"{machine}: {' '.join(cmd[:4])} exited {r.returncode}: {scrub(r.stderr.strip())[:300]}")
    if KEY and (KEY in r.stdout or KEY in r.stderr):
        LEAKS.append(f"{machine}: {' '.join(cmd[:4])}")
    return r.stdout


LEAKS: list[str] = []


def nca(machine: str, *args: str, input: str | None = None, timeout: float = 120):
    out = mx(machine, "nca", "--json", *args, input=input, timeout=timeout)
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return out


def client(script: str, endpoint_machine: str = "m1", timeout: float = 300) -> subprocess.CompletedProcess:
    """A script in the client container (Python 3.11 and the SDK source), with the endpoint and the key in its environment."""
    env = dict(os.environ, NCA_API_KEY=KEY)
    cmd = ["docker", "exec", "-i", "-e", "PYTHONPATH=/sdk/src", "-e", f"NCA_ENDPOINT=https://{L.ip_of(endpoint_machine)}:7400",
           "-e", "NCA_API_KEY", L.container("client"), "python3", "-"]
    return subprocess.run(cmd, input=script, capture_output=True, text=True, timeout=timeout, env=env)


def networks_of(text: str) -> list[ipaddress.IPv4Network]:
    found = []
    for token in re.findall(r"\b\d+\.\d+\.\d+\.\d+(?:/\d+)?\b", text):
        try:
            found.append(ipaddress.ip_network(token, strict=False))
        except ValueError:
            pass
    return found


def wait(description: str, predicate, limit: float, every: float = 2.0) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    say(f"timed out waiting for {description} after {limit} s")
    return False


def install_machine(machine: str) -> None:
    run(["docker", "cp", NCA_BIN, f"{L.container(machine)}:/usr/local/bin/nca"])
    mx(machine, "nca", "install")
    wait(f"socket on {machine}", lambda: run(["docker", "exec", L.container(machine), "test", "-S", "/run/nca/nca.sock"]).returncode == 0, 60, 1)


def main() -> int:
    global LOG, KEY
    LOG = open(sys.argv[1], "w")
    say(f"== live part: prefix {L.PREFIX}, subnet {L.SUBNET}.0/24, binary {NCA_BIN}")
    say(f"sha256 {run(['sha256sum', NCA_BIN]).stdout.split()[0]}; uptime/load at the start: {load()}")
    machines = ["m1", "m2", "m3"]
    # 0. 10.200.0.0/16 against everything the fixture has
    say("== 10.200.0.0/16 against the fixture's networks")
    overlaps = []
    listing = {}
    for m in machines:
        text = (mx(m, "ip", "-4", "-o", "addr") + mx(m, "ip", "-4", "-o", "route")
                + mx(m, "sh", "-c", "docker network inspect $(docker network ls -q) --format '{{.Name}} {{range .IPAM.Config}}{{.Subnet}} {{end}}'"))
        listing[m] = text
        overlaps += [(m, str(n)) for n in networks_of(text) if n.overlaps(CIDR)]
    host = run(["sh", "-c", "ip -4 -o addr; ip -4 -o route; docker network inspect $(docker network ls -q) --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}'"]).stdout
    overlaps += [("wsl host", str(n)) for n in networks_of(host) if n.overlaps(CIDR)]
    say("inner Docker bridge of m1: " + mx("m1", "docker", "network", "inspect", "bridge", "--format", "{{range .IPAM.Config}}{{.Subnet}}{{end}}").strip())
    say("networks seen on m1: " + " ".join(sorted({str(n) for n in networks_of(listing['m1'])})))
    check("COR-008", "10.200.0.0/16 overlaps no address, route or Docker network of the three machines, the inner Docker bridges or the WSL host",
          not overlaps, f"overlaps: {overlaps}" if overlaps else "none", group="extra")
    if overlaps:
        return 3

    # 1. m1 only
    say("== install nca on m1 only; m2 and m3 run no daemon")
    install_machine("m1")
    for m in ("m2", "m3"):
        say(f"{m}: nca running: {run(['docker', 'exec', L.container(m), 'pgrep', '-x', 'nca']).returncode == 0}")
    ip1 = L.ip_of("m1")
    say(f"== nca init --name prod --advertise {ip1}:7400 --pod-cidr 10.200.0.0/16 --machine-prefix 24   (load {load()})")
    t0 = time.monotonic()
    answer = nca("m1", "init", "--name", "prod", "--advertise", f"{ip1}:7400", "--pod-cidr", "10.200.0.0/16", "--machine-prefix", "24", timeout=300)
    init_secs = time.monotonic() - t0
    if not isinstance(answer, dict) or not answer.get("api_key"):
        say("init failed: " + scrub(str(answer))[:300])
        return 3
    KEY = answer["api_key"]
    SECRETS.append(KEY)
    cluster_id, machine1 = str(answer.get("cluster_id")), str(answer.get("machine"))
    say(f"init answered after {init_secs:.1f} s: cluster {cluster_id}, machine {machine1}, key {KEY[:7]}... ({len(KEY)} characters, masked)")

    machine = nca("m1", "machine", "get", machine1)
    say("machine get: " + json.dumps({k: machine.get(k) for k in ("id", "role", "raft_role", "ingress", "state", "last_seen", "labels")}))
    status = nca("m1", "cluster", "status")
    say("cluster status: " + json.dumps(status))
    voters = status.get("voter_ids") or []
    check("COR-007", "m1: `nca cluster status --json` shows name prod, exactly one voter equal to the leader, 1 machine, 0 apps and 0 pods",
          status.get("name") == "prod" and len(voters) == 1 and voters[0] == status.get("leader_id") and status.get("machine_count") == 1
          and status.get("app_count") == 0 and status.get("pod_count") == 0,
          f"voters {voters}, leader {status.get('leader_id')!r}, machines {status.get('machine_count')}, apps {status.get('app_count')}, pods {status.get('pod_count')}")
    check("COR-007", "m1: `nca machine get` shows the machine `active` and reachable (state active, last_seen set)",
          machine.get("state") == "active" and machine.get("last_seen") is not None, f"state {machine.get('state')!r}, last_seen {machine.get('last_seen')!r}")
    check("COR-009", "m1: `nca machine get` right after init, with no other command, shows `ingress` true",
          machine.get("ingress") is True, f"ingress {machine.get('ingress')!r}")
    r = client("""
import os, json, time
from nabedra_container_apps import Cluster
t = time.monotonic()
with Cluster.from_env() as c:
    s = c.status()
print(json.dumps({"name": s.name, "id": s.id, "voters": s.voter_ids, "leader": s.leader_id, "machines": s.machine_count,
                  "apps": s.app_count, "pods": s.pod_count, "secs": round(time.monotonic() - t, 2)}))
""")
    say(f"client container, Cluster(url, api_key=key).status() over TLS: exit {r.returncode}; {scrub(r.stdout.strip())[:300]}; {scrub(r.stderr.strip())[:200]}")
    sdk = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip().startswith("{") else {}
    check("COR-007", "a client container on the same network: `Cluster(url, api_key=key).status()` with the printed key succeeds over TLS",
          sdk.get("name") == "prod" and sdk.get("id") == cluster_id, f"{sdk}")
    elapsed = time.monotonic() - t0
    check("COR-007", "m1: all of the above (init, cluster status, machine get, client status) was read within 30 s of the start of `nca init`",
          elapsed <= 30.0, f"{elapsed:.1f} s (init {init_secs:.1f} s; load {load()})")

    # 2. one pod, with a route
    say("== deploy a one-pod app with a route from the client container (60 s clock starts at the deploy call)")
    r = client("""
import json, time
from nabedra_container_apps import App, Cluster, Route
app = App("web", image="nginx:stable-alpine", port=80, health="/", scale=1, routes=[Route("example.test", https=False)])
began = time.monotonic()
with Cluster.from_env() as c:
    d = c.deploy(app)
    answered = time.monotonic() - began
    pod, ready = None, None
    while time.monotonic() - began < 60:
        pods = c.apps.pods("web")
        if len(pods) == 1 and pods[0].state == "ready" and pods[0].ready:
            pod, ready = pods[0], time.monotonic() - began
            break
        time.sleep(0.5)
    s = c.status()
print(json.dumps({"deployment": d.id, "revision": d.revision, "action": d.action, "answered": round(answered, 2),
                  "ready_after": None if ready is None else round(ready, 1), "machine": pod and pod.machine_id,
                  "addresses": pod and list(pod.addresses), "apps": s.app_count, "pods": s.pod_count}))
""")
    say(f"deploy: exit {r.returncode}; {scrub(r.stdout.strip())[:400]}; {scrub(r.stderr.strip())[:300]}")
    dep = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip().startswith("{") else {}
    check("COR-007", "m1: deploying a one-pod app returns a deployment with a revision",
          isinstance(dep.get("revision"), int) and dep.get("revision", 0) >= 1 and bool(dep.get("deployment")), f"revision {dep.get('revision')}, action {dep.get('action')}")
    check("COR-007", "m1: its pod is ready, on this machine, within 60 s of the deploy call",
          dep.get("ready_after") is not None and dep.get("machine") == machine1, f"ready after {dep.get('ready_after')} s on machine {dep.get('machine')} (m1 is {machine1})")
    pod_ip = str(ipaddress.ip_interface(dep["addresses"][0]).ip) if dep.get("addresses") else ""

    # 3. the key is nowhere afterwards (m1)
    say("== the key on m1")
    for words in (("status", "--json"), ("machines",), ("cluster", "status"), ("context", "list"), ("apps",)):
        mx("m1", "nca", *words, check_exit=False)
    check("COR-007", "m1: no command after init shows the key", LEAKS == [], f"{LEAKS}")
    grep = run(["docker", "exec", "-i", L.container("m1"), "grep", "-rlaF", "-D", "skip", "-f", "-", "/etc/nca", "/var/lib/nca", "/run/nca"], stdin=KEY + "\n")
    check("COR-007", "m1: no file under /etc/nca, /var/lib/nca or /run/nca contains the key", grep.stdout.strip() == "", f"files: {grep.stdout.split()}, grep exit {grep.returncode}")
    journal = mx("m1", "journalctl", "--no-pager", "-o", "cat", timeout=300)
    check("COR-007", "m1: the journal does not contain the key", KEY not in journal, f"{len(journal)} bytes searched")
    wide = run(["docker", "exec", "-i", L.container("m1"), "grep", "-rlaF", "-D", "skip", "-f", "-", "/root", "/etc", "/var/log", "/tmp", "/home"], stdin=KEY + "\n")
    say(f"files elsewhere on m1 that hold the key (reported, not judged): {wide.stdout.split()}")
    check("COR-007", "reported: no other file on m1 holds the key", wide.stdout.strip() == "", f"files: {wide.stdout.split()}", group="extra")

    # 4. the route answers on m1 (extra)
    say("== the route through m1's proxy, from the client container (extra)")
    c = run(["docker", "exec", L.container("client"), "python3", "-c",
             f"import urllib.request as u; r=u.Request('http://{ip1}/', headers={{'Host': 'example.test'}}); x=u.urlopen(r, timeout=10); print(x.status, len(x.read()))"], timeout=30)
    say(f"GET http://m1/ with Host example.test: {c.stdout.strip()} {scrub(c.stderr.strip())[:200]}")

    # 5. m2 (controller, --ingress) and m3 (worker, no --ingress)
    say("== install m2 and m3 and join them")
    for m, role, extra in (("m2", "controller", ["--ingress"]), ("m3", "worker", [])):
        install_machine(m)
        invite = nca("m1", "machine", "invite", "--role", role)
        token = invite.get("value") or invite.get("token")
        SECRETS.append(token)
        out = mx(m, "nca", "join", "--peer", f"{ip1}:7400", "--token-stdin", "--advertise", f"{L.ip_of(m)}:7400", *extra, input=token + "\n", timeout=300)
        say(f"{m} ({role}{' --ingress' if extra else ''}): {scrub(out.strip())}")

    def active() -> bool:
        items = nca("m1", "machines")["items"]
        return len(items) == 3 and all(i["state"] == "active" for i in items)

    wait("three active machines", active, 240, 3)
    items = nca("m1", "machines")["items"]
    say("machines: " + json.dumps([{k: i.get(k) for k in ("id", "address", "role", "raft_role", "ingress", "state")} for i in items]))
    by_addr = {i["address"].split(":")[0]: i for i in items}
    final = nca("m1", "cluster", "status")
    say(f"cluster status after the joins: voters {final.get('voter_ids')}, leader {final.get('leader_id')!r}, machines {final.get('machine_count')} (load {load()})")

    # 6. COR-008
    say("== COR-008: docker network inspect nca on each machine")
    blocks = {}
    for m in machines:
        net = json.loads(mx(m, "docker", "network", "inspect", "nca"))[0]
        cfg = net["IPAM"]["Config"][0]
        blocks[m] = (cfg["Subnet"], cfg.get("Gateway"))
        say(f"{m}: subnet {cfg['Subnet']} gateway {cfg.get('Gateway')} bridge {net['Options'].get('com.docker.network.bridge.name')}")
    nets = {m: ipaddress.ip_network(b[0]) for m, b in blocks.items()}
    for m in ("m2", "m3"):
        check("COR-008", f"{m} receives a /24 block inside 10.200.0.0/16 (docker network inspect nca)",
              nets[m].prefixlen == 24 and nets[m].subnet_of(CIDR), f"subnet {blocks[m][0]}")
    check("COR-008", "m1 (the init machine) has a /24 inside 10.200.0.0/16 too", nets["m1"].prefixlen == 24 and nets["m1"].subnet_of(CIDR), f"subnet {blocks['m1'][0]}", group="extra")
    check("COR-008", "the three blocks are different and do not overlap",
          not any(nets[a].overlaps(nets[b]) for a in machines for b in machines if a < b), f"{ {m: str(n) for m, n in nets.items()} }", group="extra")
    check("COR-008", "each machine's gateway is its block's first host",
          all(blocks[m][1] == str(nets[m].network_address + 1) for m in machines), f"{blocks}", group="extra")
    inner = mx("m2", "docker", "network", "inspect", "bridge", "--format", "{{range .IPAM.Config}}{{.Subnet}}{{end}}").strip()
    say(f"inner Docker bridge of m2: {inner}")

    # a spread of pods over the three machines (extra): every pod address inside the block of its machine
    say("== extra: six pods spread over the machines")
    r = client("""
import json, time
from nabedra_container_apps import App, Cluster
began = time.monotonic()
with Cluster.from_env() as c:
    c.deploy(App("spread", image="nginx:stable-alpine", port=80, health="/", scale=6))
    pods = []
    while time.monotonic() - began < 150:
        pods = c.apps.pods("spread")
        if len(pods) == 6 and all(p.state == "ready" and p.ready for p in pods):
            break
        time.sleep(1)
print(json.dumps({"secs": round(time.monotonic() - began, 1), "pods": [{"machine": p.machine_id, "state": p.state, "addresses": list(p.addresses)} for p in pods]}))
""", timeout=240)
    spread = json.loads(r.stdout) if r.returncode == 0 and r.stdout.strip().startswith("{") else {"pods": []}
    say(f"spread: {scrub(json.dumps(spread))[:900]}")
    by_id = {i["id"]: m for i in items for m in machines if L.ip_of(m) == i["address"].split(":")[0]}
    bad = []
    for p in spread["pods"]:
        net = nets[by_id[p["machine"]]]
        for a in p["addresses"]:
            ip = ipaddress.ip_interface(a).ip
            if ip not in net or ip in (net.network_address, net.broadcast_address, net.network_address + 1):
                bad.append((p["machine"], a))
    check("COR-008", "six pods over the three machines: each address is inside its machine's block and none is network, broadcast or gateway",
          len(spread["pods"]) == 6 and not bad, f"{len(spread['pods'])} pods on machines {sorted({p['machine'] for p in spread['pods']})}; bad {bad}", group="extra")

    # 7. COR-009
    say("== COR-009: ingress and the proxy containers on each machine")
    ingress_of = {}
    for m in machines:
        mid = by_addr[L.ip_of(m)]["id"]
        g = nca("m1", "machine", "get", mid)
        names = [n for n in mx(m, "docker", "ps", "-a", "--format", "{{.Names}}").split() if "caddy" in n]
        modes = {}
        for n in names:
            modes[n] = mx(m, "docker", "inspect", n, "--format", "{{.HostConfig.NetworkMode}} {{.State.Running}}").strip()
        ingress_of[m] = (g.get("ingress"), g.get("role"), names, modes)
        say(f"{m}: machine {mid}, role {g.get('role')}, ingress {g.get('ingress')!r}, labels {g.get('labels')}, caddy containers {modes}")
    check("COR-009", "m3, joined without --ingress, has `ingress` false",
          ingress_of["m3"][0] is False, f"ingress {ingress_of['m3'][0]!r}, role {ingress_of['m3'][1]}")
    check("COR-009", "m3 has no ingress proxy container (no nca-caddy, no nca-caddy-dns, also not stopped)",
          ingress_of["m3"][2] == [], f"containers with 'caddy' in the name on m3: {ingress_of['m3'][2]}")
    check("COR-009", "m3: `docker ps -a` lists no container other than pods (and none with image caddy or coredns)",
          not re.search(r"caddy|coredns", mx("m3", "docker", "ps", "-a", "--format", "{{.Names}} {{.Image}}")), "", group="extra")
    check("COR-009", "m1 and m2 (ingress) run nca-caddy with host networking",
          all(ingress_of[m][0] is True and ingress_of[m][3].get("nca-caddy", "").startswith("host true") for m in ("m1", "m2")),
          f"m1 {ingress_of['m1'][3]}, m2 {ingress_of['m2'][3]}", group="extra")
    say(f"uptime/load at the end: {load()}")

    criteria = [c for c in CHECKS if c["group"] == "criteria"]
    for rec in ("COR-007", "COR-008", "COR-009"):
        bad = [c["name"] for c in criteria if c["rec"] == rec and not c["ok"]]
        say(f"RESULT {rec} {'PASS' if not bad else 'FAIL'} failed: {bad}")
    say("extras failed: " + str([c["name"] for c in CHECKS if c["group"] == "extra" and not c["ok"]]))
    return 0 if all(c["ok"] for c in criteria) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001
        import traceback
        say("HARNESS ERROR: " + scrub("".join(traceback.format_exception(error))))
        sys.exit(3)
