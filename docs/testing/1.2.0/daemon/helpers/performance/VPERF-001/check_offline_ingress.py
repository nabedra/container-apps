#!/usr/bin/env python3
"""Verify cached proxy startup and HTTP on the isolated VPERF-001 fixture."""

import argparse
import json
from pathlib import Path
import subprocess
import time

import nabedra_container_apps as sdk
from nabedra_container_apps._key import ApiKey

from benchmark import MACHINES, PREFIX, SUBNET, check, docker, emit, machine_exec, wait


INGRESSES = ("m1", "m2")
PROXIES = {"nca-caddy": "caddy:2.10.2", "nca-caddy-dns": "coredns/coredns:1.13.1"}
DOMAIN = "offline-ingress.example.test"
BODY = "vperf offline ingress\n"


def outer_inspect(kind, name, template):
    args = ["docker", kind, "inspect", "--format", template, name]
    return subprocess.run(args, text=True, capture_output=True, check=True, timeout=15).stdout.strip()


def isolation():
    network = f"{PREFIX}-net"
    internal = outer_inspect("network", network, "{{.Internal}}") == "true"
    attachments = {
        name: sorted(json.loads(outer_inspect("container", f"{PREFIX}-{name}",
                                               "{{json .NetworkSettings.Networks}}")))
        for name in (*MACHINES, "registry")
    }
    mirrors = {
        name: bool(json.loads(docker(name, "info", "--format", "{{json .RegistryConfig.Mirrors}}")))
        for name in MACHINES
    }
    emit("isolation", utc_ns=time.time_ns(), internal=internal, networks=attachments,
         registry_mirror_enabled=mirrors)
    check(internal and all(names == [network] for names in attachments.values()),
          "expected all fixture containers on the same internal network")
    check(not any(mirrors.values()), "fixture must have no Docker registry mirrors")


def running_proxies():
    for machine in INGRESSES:
        for name, tag in PROXIES.items():
            image = docker(machine, "image", "inspect", "-f", "{{.Id}}", tag).strip()

            def running():
                try:
                    state = docker(machine, "inspect", "-f", "{{.State.Running}} {{.Image}}", name)
                except subprocess.CalledProcessError:
                    return False
                return state.split() == ["true", image]

            wait(running, f"{machine} {name} did not start with the cached {tag}", seconds=30)
            emit("proxy_running", machine=machine, container=name, tag=tag, image_id=image)


def route(cluster, image):
    name = "offline-ingress"
    command = ["sh", "-ec", f"mkdir /www; printf '%s' '{BODY}' >/www/probe; "
               "exec httpd -f -p 8080 -h /www"]
    declared = sdk.App(name, image=image, command=command, scale=1, port=8080, health="/probe",
                       routes=[sdk.Route(DOMAIN, https=False)], reserved_cpu=0.05,
                       reserved_memory="32Mi")
    deployment = cluster.deploy(declared)
    try:
        deployment.wait_ready(timeout="90s")
        for machine in INGRESSES:
            addr = f"{SUBNET}.{10 + int(machine[1:])}"

            def fetch():
                args = ["docker", "exec", f"{PREFIX}-m4", "curl", "--silent", "--show-error",
                        "--noproxy", "*", "--max-time", "2", "--write-out", "%{http_code}",
                        "--header", f"Host: {DOMAIN}", f"http://{addr}/probe"]
                response = subprocess.run(args, text=True, capture_output=True, timeout=5)
                body, status = response.stdout[:-3], response.stdout[-3:]
                if response.returncode != 0 or status != "200" or body != BODY:
                    return None
                return {"client": "m4", "ingress": machine, "host": DOMAIN, "path": "/probe",
                        "status": int(status), "body": body}

            result = wait(fetch, f"{machine} did not return HTTP 200 with the expected body", seconds=30)
            emit("http", **result)
    finally:
        cluster.apps.remove(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=Path("/tmp/nca-v3batch-vperf"))
    parser.add_argument("--sha256", required=True, help="expected release binary SHA-256")
    args = parser.parse_args()
    key = (args.work / "api_key").read_text().strip()
    auth = ApiKey.parse(key)
    try:
        installed = {name: machine_exec(name, "sha256sum", "/usr/local/bin/nca").split()[0]
                     for name in MACHINES}
        check(set(installed.values()) == {args.sha256}, "unexpected installed binary SHA-256")
        emit("fixture", binary_sha256=args.sha256, installed=installed)
        isolation()
        running_proxies()
        images = dict(row.split() for row in (args.work / "images.txt").read_text().splitlines())
        with sdk.Cluster(f"https://{SUBNET}.11:7400", api_key=key, timeout="15s") as cluster:
            route(cluster, images["busybox:stable"])
        emit("passed")
        return 0
    except Exception as error:
        emit("error", type=type(error).__name__, message=auth.redact(str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
