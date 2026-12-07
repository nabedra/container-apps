#!/usr/bin/env python3
"""Verify CLI output and context selection using stock machine containers."""

import argparse
import json
from pathlib import Path
import subprocess
import time
import uuid

from concurrency_live import emit
from workload_live import Workloads


def docker(*args, input=None, timeout=16, check=True):
    return subprocess.run(
        ["docker", *args], input=input, timeout=timeout, check=check,
        capture_output=True, text=True,
    )


def run_json(container, *args, input=None):
    completed = docker("exec", "-i", container, "nca", "--json", *args, input=input)
    return json.loads(completed.stdout)


def logs_and_exec(f, cli):
    message = "review-plain-log-record"
    f.apply(f.model(f.image, 1, command=["sh", "-ec", f"while :; do echo {message}; sleep 1; done"]))
    f.ready(1, seconds=100)
    target = f"{f.name}/work/0"
    container = f"{f.prefix}-m1"
    for follow in (False, True):
        prefix = ("timeout", "10s") if follow else ()
        more = ("--follow",) if follow else ()
        result = docker("exec", container, *prefix, cli, "--json", "pod", "logs", target, *more, check=False)
        lines = result.stdout.splitlines()
        assert message in result.stdout, (result.returncode, result.stderr)
        valid = True
        try:
            if follow:
                for line in lines:
                    json.loads(line)
            else:
                json.loads(result.stdout)
        except ValueError:
            valid = False
        emit(row="COR-025", follow=follow, exit=result.returncode, parses_as_required=valid,
             stdout_samples=lines[:3], lines=len(lines))
    for json_mode in (False, True):
        flag = ("--json",) if json_mode else ()
        result = docker("exec", container, cli, *flag, "pod", "exec", target,
                        "--", "sh", "-c", "exit 7", check=False)
        emit(row="COR-026", json_mode=json_mode, expected_remote_exit=7, exit=result.returncode,
             stdout=json.loads(result.stdout) if result.stdout else None, stderr=result.stderr)


def contexts(args):
    fleet = [f"{args.prefix}-m{node}" for node in range(1, 4)]
    machines = fleet + [args.second]
    client = f"nca-dec07-context-client-{uuid.uuid4().hex[:6]}"
    source = "nca-review-context"

    def config_hashes():
        return {name: docker("exec", name, "sha256sum", "/etc/nca/config.json").stdout.split()[0]
                for name in machines}

    before = config_hashes()
    a = run_json(fleet[0], "cluster", "status")
    b = run_json(args.second, "cluster", "status")
    assert a["id"] != b["id"] and len(a["voters"]) == 3 and len(b["voters"]) == 1, (a, b)

    def read_contexts():
        raw = docker("exec", client, "cat", "/root/.config/nca/contexts.json").stdout
        value = json.loads(raw)
        # The contexts file stores credentials. Only disclose names and active context.
        return {"current": value["current"], "names": sorted(value["contexts"])}

    docker("run", "-d", "--name", client, "--network", f"{args.prefix}-net",
           "--entrypoint", "sleep", "nca-review-perf-rollout-machine:1", "infinity")
    try:
        docker("network", "connect", args.second_network, client)
        docker("cp", str(args.binary), f"{client}:/usr/local/bin/nca")
        for name, host, ca, token in (
            ("a", args.hosts[0], args.ca, args.admin_file), ("b", args.second_host, args.second_ca, args.second_admin),
        ):
            docker("cp", str(ca), f"{client}:/tmp/{name}.pem")
            run_json(client, "context", "add", name, "--endpoint", f"{host}:7400",
                     "--token-stdin", "--ca", f"/tmp/{name}.pem", input=token.read_text())
            emit(step="added", context=name, parsed=read_contexts())
        listed = run_json(client, "context", "list")["items"]
        assert {"a", "b"} <= {row["name"] for row in listed}
        assert [row["name"] for row in listed if row["current"]] == ["a"], listed
        emit(step="list", contexts=listed)

        for name, expected in (("a", a), ("b", b), ("a", a)):
            run_json(client, "context", "use", name)
            current = read_contexts()
            status = run_json(client, "cluster", "status")
            assert current["current"] == name and status["id"] == expected["id"], (current, status)
            emit(step="switch", parsed=current, selected_cluster=status["id"])
        baseline_a = run_json(fleet[0], "cluster", "status")["revision"]
        baseline_b = run_json(args.second, "cluster", "status")["revision"]
        deployment = {"apps": [{"name": source, "env": {"FIXTURE_MARKER": uuid.uuid4().hex}}]}
        result = run_json(client, "blueprint", "apply", "/dev/stdin", input=json.dumps(deployment))
        after_a = run_json(fleet[0], "cluster", "status")
        after_b = run_json(args.second, "cluster", "status")
        assert result["revision"] == after_a["revision"] == baseline_a + 1 and after_b["revision"] == baseline_b
        docker("exec", fleet[0], "test", "!", "-e", "/root/.config/nca/contexts.json")
        assert after_a["id"] == a["id"]
        same = before == config_hashes()
        assert same
        emit(result="observed", apply_context="a", revision_a_before=baseline_a, revision_a_after=after_a["revision"],
             revision_b_before=baseline_b, revision_b_after=after_b["revision"],
             local_socket_cluster=after_a["id"], unchanged_config_sha256=before, parsed=read_contexts())
    finally:
        docker("rm", "-f", client)
        docker("exec", fleet[0], "nca", "--json", "app", "delete", source, check=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("row", choices=["COR-025", "COR-027"])
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", nargs=3, required=True)
    parser.add_argument("--ca", type=Path, required=True)
    parser.add_argument("--admin-file", type=Path, required=True)
    parser.add_argument("--image")
    parser.add_argument("--second")
    parser.add_argument("--second-host")
    parser.add_argument("--second-network")
    parser.add_argument("--second-ca", type=Path)
    parser.add_argument("--second-admin", type=Path)
    parser.add_argument("--binary", type=Path)
    parser.add_argument("--cli", default="nca")
    args = parser.parse_args()
    started = time.monotonic()
    args.alt_image = None
    try:
        if args.row == "COR-027":
            contexts(args)
        else:
            fixture = Workloads(args)
            try:
                logs_and_exec(fixture, args.cli)
            finally:
                fixture.request(1, "DELETE", f"/v1/apps/{fixture.name}").require(200, 204, 404)
    finally:
        emit(total_elapsed_s=time.monotonic() - started)


if __name__ == "__main__":
    main()
