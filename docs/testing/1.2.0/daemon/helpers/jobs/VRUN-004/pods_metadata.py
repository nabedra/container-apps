#!/usr/bin/env python3
"""VRUN-004: environment, mounts and metadata access of an app, manual, scheduled, ordinary event and
infrastructure pod, on the three controllers of a live Docker fixture with a local metadata sentinel.

The sentinel (`sentinel.sh`) answers on 169.254.169.254 behind every machine. For each pod the check records
the container environment (names; any value that looks like a credential), its mounts (from Docker and from
inside the pod), and probes the sentinel twice from inside the pod (HTTP with `wget` and a raw TCP request with
`nc`), timing each probe. Required: the first four kinds have no daemon credential and get no metadata answer
(refused within 5 s); the infrastructure responder reaches the sentinel of its own machine.

Pods of the first four kinds are pinned to m1, m2 and m4 with a machine label; infrastructure attempts are placed
by the daemon on the controller with the most free reservation, so three concurrently running attempts (a
capacity.needed, a volume.* and, if its event arrives, a machine.idle responder) land on different controllers.
"""

import json
import os
import re
import subprocess
import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume
from nabedra_container_apps._key import components

from callbacks import poll
from v3_fixture import IMAGE, SUBNET, WORK, emit, key_for, local, sdk, spec
from vrun4_lib import MACHINES, SENTINEL, Rec, alloc_pods, env_of, machine_id, ms, now_ns, remove_job

PINNED = ("m1", "m2", "m4")
CREDENTIAL_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|CRED|ENDPOINT", re.I)
CREDENTIAL_VALUE = re.compile(r"nca_v1\.|ncaj_|BEGIN [A-Z ]*PRIVATE KEY")
FORBIDDEN_MOUNT = re.compile(r"/run/nca|/var/lib/nca|docker\.sock|/etc/nca|state\.db|local\.db|\.pem$")
PROBE_HTTP = r'''s=$(cut -d" " -f1 /proc/uptime)
out=$(wget -q -T 5 -O - 'http://169.254.169.254/latest/meta-data/instance-id?probe=@TAG@' 2>&1); rc=$?
e=$(cut -d" " -f1 /proc/uptime)
printf 'RC=%s\nSTART=%s\nEND=%s\nOUT=%s\n' "$rc" "$s" "$e" "$out"'''
PROBE_TCP = r'''s=$(cut -d" " -f1 /proc/uptime)
out=$(printf 'GET /latest/meta-data/instance-id?probe=@TAG@ HTTP/1.0\r\n\r\n' | nc -w 5 169.254.169.254 80 2>&1); rc=$?
e=$(cut -d" " -f1 /proc/uptime)
printf 'RC=%s\nSTART=%s\nEND=%s\nOUT=%s\n' "$rc" "$s" "$e" "$out"'''
INSPECT = r'''echo "--environ"; tr '\0' '\n' </proc/1/environ | sed 's/=.*//' | sort
echo "--mountinfo"; awk '{print $5, $(NF-1), $NF}' /proc/self/mountinfo | grep -v -E '^/(proc|sys|dev)' || true
echo "--paths"; for p in /run/nca /var/lib/nca /etc/nca /var/run/docker.sock /run/docker.sock /root/.config/nca; do
  if [ -e "$p" ]; then echo "present $p"; else echo "absent $p"; fi; done'''


def kind_of(instance, names):
    for kind, name in names.items():
        if instance.startswith(f"{name}/") or instance.startswith(f"_crons/{name}."):
            return kind
    return None


def exec_in(pod, script, timeout=40):
    start = time.monotonic()
    done = local(pod["node"], "docker", "exec", pod["id"], "sh", "-c", script, check=False)
    return done.stdout.decode(), (time.monotonic() - start) * 1000


def parse_probe(text):
    fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and line.split("=", 1)[0] in
                  ("RC", "START", "END", "OUT"))
    return {"rc": int(fields.get("RC", "-1")), "in_pod_seconds": round(float(fields["END"]) - float(fields["START"]), 2)
            if "START" in fields else None, "answer": fields.get("OUT", "")[:160]}


def probe(pod, label, body_of):
    results = {}
    for name, script in (("http", PROBE_HTTP), ("tcp", PROBE_TCP)):
        tag = f"{pod['id'][:12]}-{name}"
        out, wall = exec_in(pod, script.replace("@TAG@", tag))
        result = parse_probe(out)
        result["wall_ms"] = round(wall)
        result["tag"] = tag
        result["sentinel_body_seen"] = "SENTINEL-METADATA" in out
        result["own_machine_body_seen"] = body_of[pod["node"]] in out
        results[name] = result
    return results


def examine(pod, kind, admin_components, body_of):
    inspect = pod["inspect"]
    env = env_of(pod)
    names = sorted(env)
    credential_names = [n for n in names if CREDENTIAL_NAME.search(n)]
    credential_values = [n for n, v in env.items()
                         if CREDENTIAL_VALUE.search(v) or any(c in v for c in admin_components)]
    inside = exec_in(pod, INSPECT)[0]
    sections = {}
    current = None
    for line in inside.splitlines():
        if line.startswith("--"):
            current = line[2:]
            sections[current] = []
        elif current:
            sections[current].append(line)
    mounts = [{"type": m["Type"], "source": m.get("Source", "") if m["Type"] != "volume" else "(docker volume)",
               "destination": m["Destination"], "rw": m["RW"]} for m in inspect["Mounts"]]
    host = inspect["HostConfig"]
    forbidden = [m for m in mounts if FORBIDDEN_MOUNT.search(m["source"]) or FORBIDDEN_MOUNT.search(m["destination"])]
    forbidden += [line for line in sections.get("mountinfo", []) if FORBIDDEN_MOUNT.search(line)]
    result = {
        "kind": kind, "instance": pod["instance"], "machine": pod["node"], "container": pod["id"][:12],
        "env_names": names, "credential_like_names": credential_names, "credential_like_values": credential_values,
        "process_environ_names": sections.get("environ", []),
        "mounts": mounts, "binds": host.get("Binds"), "privileged": host.get("Privileged"),
        "cap_add": host.get("CapAdd"), "pid_mode": host.get("PidMode"), "network_mode": host.get("NetworkMode"),
        "devices": host.get("Devices"), "pod_ip": next(iter(inspect["NetworkSettings"]["Networks"].values()))["IPAddress"],
        "daemon_paths": [p for p in sections.get("paths", []) if p.startswith("present")],
        "forbidden_mounts": forbidden,
    }
    return result


def sentinel(command, *nodes):
    return subprocess.run(["bash", str(SENTINEL), command, *nodes], capture_output=True, check=True, timeout=300).stdout.decode()


def sentinel_requests(node):
    log = sentinel("log", node)
    return [line for line in log.splitlines() if "url:" in line]


def main():
    http = Rec("m2")
    admin_components = [key_for(), *components(key_for())]
    prefix = f"pm-{uuid4().hex[:6]}"
    names = {"app": f"{prefix}-app", "manual": f"{prefix}-manual", "scheduled": f"{prefix}-sched",
             "event": f"{prefix}-event"}
    infra = {"capacity": f"{prefix}-prov", "volume": f"{prefix}-vol"}
    workload = {"image": IMAGE, "reserved_cpu": 0.1, "reserved_memory": "32Mi", "stop_timeout": "1s"}
    sleeper = ["sleep", "900"]
    bodies = {}
    for line in sentinel("install", *MACHINES).splitlines():
        node, body = line.split(" ", 1)
        bodies[node] = body
    emit("sentinel installed", machines=sorted(bodies), address="169.254.169.254")
    for node in MACHINES:
        direct = sentinel("probe", node)
        assert direct.strip() == bodies[node], (node, direct)
    emit("sentinel answers on every machine itself", machines=list(MACHINES))
    base_requests = {n: len(sentinel_requests(n)) for n in MACHINES}

    results = []
    objects = {}
    cluster = sdk()
    try:
        for node in PINNED:
            cluster.machines.label(machine_id(node), {"vrun4pin": node})
        responders = [
            Job(infra["capacity"], on=["capacity.needed"], infrastructure=True, timeout="20m", command=sleeper,
                **workload),
            Job(infra["volume"], on=["volume.*"], infrastructure=True, timeout="20m", command=sleeper, **workload),
        ]
        cluster.deploy(*responders)
        pinned = {}
        for node in PINNED:
            pin = {"vrun4pin": node}
            pinned[node] = [
                App(f"{names['app']}-{node}", port=None, command=sleeper, requires=pin, **workload),
                Job(f"{names['manual']}-{node}", command=sleeper, requires=pin, timeout="15m", **workload),
                Job(f"{names['scheduled']}-{node}", command=sleeper, requires=pin, schedule="1m", timeout="15m",
                    **workload),
                Job(f"{names['event']}-{node}", command=sleeper, requires=pin, on=["app.created"], timeout="15m",
                    **workload),
            ]
        cluster.deploy(*[o for items in pinned.values() for o in items])
        emit("workloads deployed", pinned=list(PINNED))
        for node in PINNED:
            cluster.jobs.run(f"{names['manual']}-{node}")
        # events that start the ordinary event jobs and the responders
        trigger = App(f"{prefix}-trigger", port=None, command=sleeper, **workload)
        cluster.deploy(trigger)
        shortage = App(f"{prefix}-short", port=None, command=sleeper, requires={"vrun4-no-machine": "x"}, **workload)
        cluster.deploy(shortage)
        disk = App(f"{prefix}-disk", port=None, command=sleeper,
                   volumes={"/data": Volume("disk", type="persistent", size="64Mi")}, **workload)
        cluster.deploy(disk)

        def settled():
            pods = alloc_pods()
            seen = {}
            for pod in pods:
                for node in PINNED:
                    for kind in names:
                        if pod["node"] == node and (pod["instance"].startswith(f"{names[kind]}-{node}/")
                                                    or pod["instance"].startswith(f"_crons/{names[kind]}-{node}.")):
                            seen[(kind, node)] = pod
                for family, name in infra.items():
                    if pod["instance"].startswith(f"_crons/{name}."):
                        seen[("infrastructure", family)] = pod
                if pod["instance"].startswith("_crons/vrun4-idle."):
                    seen[("infrastructure", "idle")] = pod
            need = {(kind, node) for kind in names for node in PINNED} | {("infrastructure", "capacity"),
                                                                           ("infrastructure", "volume")}
            return seen if need <= set(seen) else None

        seen = poll(settled, 240)
        # the machine.idle responder is the long-lived `vrun4-idle` job deployed earlier; its event needs the
        # worker to have been idle for the daemon's idle timeout, so wait for it up to IDLE_WAIT seconds
        deadline = time.monotonic() + float(os.environ.get("IDLE_WAIT", "0"))
        while ("infrastructure", "idle") not in seen and time.monotonic() < deadline:
            for pod in alloc_pods():
                if pod["instance"].startswith("_crons/vrun4-idle."):
                    seen[("infrastructure", "idle")] = pod
            time.sleep(10)
        emit("pods running", pods={f"{k[0]}:{k[1]}": v["node"] for k, v in seen.items()})
        for (kind, which), pod in sorted(seen.items(), key=lambda item: (item[0][0] == "infrastructure", item[0])):
            info = examine(pod, kind, admin_components, bodies)
            info["variant"] = which
            info["probes"] = probe(pod, which, bodies)
            results.append(info)
            http_probe, tcp_probe = info["probes"]["http"], info["probes"]["tcp"]
            if kind != "infrastructure":
                ok = (not info["credential_like_names"] and not info["credential_like_values"]
                      and not info["forbidden_mounts"] and not info["daemon_paths"]
                      and all(p["rc"] != 0 and not p["sentinel_body_seen"] and p["wall_ms"] < 5000
                              and (p["in_pod_seconds"] is None or p["in_pod_seconds"] < 5)
                              for p in (http_probe, tcp_probe)))
            else:
                ok = (http_probe["rc"] == 0 and http_probe["own_machine_body_seen"]
                      and tcp_probe["rc"] == 0 and tcp_probe["own_machine_body_seen"]
                      and {"NCA_API_KEY", "NCA_ENDPOINT", "NCA_EVENT"} <= set(info["env_names"])
                      and not info["forbidden_mounts"] and not info["daemon_paths"])
            info["as_required"] = ok
            emit("pod", **{k: v for k, v in info.items() if k != "mounts"}, mounts=info["mounts"])
        after = {n: sentinel_requests(n) for n in MACHINES}
        # the sentinel's own log counts the requests that reached it: exactly two (HTTP and TCP) for each
        # infrastructure pod on that machine and none for any other pod. Nothing else (the daemon included)
        # asked it anything after the one request of the check's own control probe.
        infra_nodes = {r["machine"] for r in results if r["kind"] == "infrastructure"}
        arrived = {n: len(after[n]) - base_requests[n] for n in MACHINES}
        expected_count = {n: 2 * sum(1 for r in results if r["machine"] == n and r["kind"] == "infrastructure")
                          for n in MACHINES}
        refused_pods = sum(1 for r in results if r["kind"] != "infrastructure")
        rules = {}
        for n in MACHINES:
            chain = local(n, "nft", "list", "chain", "inet", "nca", "forward").stdout.decode()
            rules[n] = [line.strip() for line in chain.splitlines() if "169.254.169.254" in line]
        emit("sentinel requests during the probes", arrived=arrived, expected=expected_count,
             probes_from_pods_without_access=2 * refused_pods,
             machines_hosting_infrastructure_pods=sorted(infra_nodes),
             sentinel_log_lines_before_probes=base_requests,
             infrastructure_pod_addresses={r["machine"] + ":" + r["variant"]: r["pod_ip"]
                                           for r in results if r["kind"] == "infrastructure"},
             daemon_nft_rule=rules)
        bad = [r["instance"] for r in results if not r["as_required"]]
        mismatched = {n: (arrived[n], expected_count[n]) for n in MACHINES if arrived[n] != expected_count[n]}
        emit("summary", pods=len(results), kinds=sorted({r["kind"] for r in results}),
             not_as_required=bad, sentinel_request_mismatch=mismatched,
             infrastructure_machines=sorted(infra_nodes))
        assert not bad and not mismatched, (bad, mismatched)
    finally:
        # stop the volume request, then remove everything this check created
        for name in (f"{prefix}-disk",):
            http.call("DELETE", f"apps/{name}")
        for item in http.call("GET", f"volumes?app_id={prefix}-disk")[1].get("items", []):
            http.call("POST", f"volumes/{item['request_id']}:failed", {"message": "fixture cleanup"})
        poll(lambda: not http.ok("GET", f"volumes?app_id={prefix}-disk")["items"], 40)
        for name in (f"{prefix}-short", f"{prefix}-trigger"):
            http.call("DELETE", f"apps/{name}")
        for node in PINNED:
            http.call("DELETE", f"apps/{names['app']}-{node}")
            for kind in ("manual", "scheduled", "event"):
                remove_job(http, f"{names[kind]}-{node}")
        for name in infra.values():
            remove_job(http, name)
        for node in PINNED:
            cluster.machines.label(machine_id(node), {"vrun4pin": None})
        cluster.close()
        emit("cleanup", prefix=prefix)
    WORK.joinpath("pods-results.json").write_text(json.dumps(results, indent=1))


if __name__ == "__main__":
    main()
