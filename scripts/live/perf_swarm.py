"""Use the same image and limits on a disposable default Swarm overlay."""

import json
import os
import sys

from perf_cluster import Fleet, docker
from perf_network import ARTIFACTS, IMAGE, measure_dns, measure_transport
from perf_workloads import wait_for


NETWORK = "perf-swarm"


def engine(machine, *args, data=None, check=True):
    return docker("exec", "-i", Fleet.container(machine), "docker", *args, data=data, check=check).stdout


def service(name, machine=None, global_service=False, *command):
    args = ["service", "create", "--detach", "--name", name,
            "--network", NETWORK, "--endpoint-mode", "dnsrr"]
    if global_service:
        args += ["--mode", "global"]
    elif machine:
        args += ["--constraint", "node.hostname==" + machine]
    engine("m1", *args, IMAGE, *(command or ("sleep", "infinity")))


def task(machine, name):
    found = engine(machine, "ps", "-q", "--filter", "label=com.docker.swarm.service.name=" + name).split()
    return found[0] if len(found) == 1 else None


def tasks_on(name, machines):
    return wait_for(lambda: found if all((found := [task(m, name) for m in machines])) else None,
                    f"{name} tasks running", timeout=120)


def endpoint(machine, container):
    networks = json.loads(engine(machine, "inspect", "--format", "{{json .NetworkSettings.Networks}}",
                                 container))
    return networks[NETWORK]["IPAddress"]


def swarm_overlay():
    service("perf-overlay-tx", "m1")
    service("perf-overlay-rx", "m2")
    client, server = tasks_on("perf-overlay-tx", ("m1",))[0], tasks_on("perf-overlay-rx", ("m2",))[0]
    addr = endpoint("m2", server)
    assert endpoint("m1", client) != addr
    for command in [("iperf3", "-s"), ("python3", "/fixture/pingpong.py", "serve")]:
        engine("m2", "exec", "-d", server, *command)
    wait_for(lambda: ":5202" in engine("m2", "exec", server, "ss", "-ltn"), "Swarm echo server")
    measured = measure_transport("swarm", lambda *args: engine("m1", "exec", client, *args), addr)
    ours = json.loads((ARTIFACTS / "perf016-nca-summary.json").read_text())["overlay"]
    print(f"PERF-016 single_nca_over_swarm={ours[0]['1'] / measured[0][1]:.5f} "
          f"four_nca_over_swarm={ours[0]['4'] / measured[0][4]:.5f} "
          f"p99_nca_over_swarm={ours[2] / measured[2]:.5f}")


def swarm_dns():
    machines = ("m1", "m2", "m3")
    service("perf-query", "m1")
    service("perf-dns", None, True)
    service("perf-ordinal", "m2")
    client = tasks_on("perf-query", ("m1",))[0]
    group = tasks_on("perf-dns", machines)
    ordinal = tasks_on("perf-ordinal", ("m2",))[0]
    expected = {"perf-dns": {endpoint(machine, identifier) for machine, identifier in zip(machines, group)},
                "perf-ordinal": {endpoint("m2", ordinal)}}
    assert len(expected["perf-dns"]) == 3
    execute = lambda *args, data=None: engine("m1", "exec", "-i", client, *args, data=data)
    measured = measure_dns("swarm", execute, "127.0.0.11", expected)
    ours = json.loads((ARTIFACTS / "perf017-nca-summary.json").read_text())
    print(f"PERF-017 aggregate_nca_over_swarm={ours[0] / measured[0]:.5f} "
          f"ordinal_nca_over_swarm={ours[1] / measured[1]:.5f}")


if __name__ == "__main__":
    {"overlay": swarm_overlay, "dns": swarm_dns}[sys.argv[1]]()
