#!/usr/bin/env python3
"""Race two stock CLI joins against one remaining use on five disposable machines."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
import threading
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, help="three enrolled and two uninitialised machine containers")
    parser.add_argument("--subnet", required=True, help="first three IPv4 octets of the container network")
    args = parser.parse_args()

    def cli(node, *command, token=None):
        run = subprocess.run(
            ["docker", "exec", "-i", f"{args.prefix}-m{node}", "nca", "--json", *command],
            input=token, text=True, capture_output=True, timeout=20,
        )
        if run.returncode:
            for line in run.stderr.splitlines():
                try:
                    return run.returncode, {"error": json.loads(line)["error"]["code"]}
                except (KeyError, TypeError, ValueError):
                    continue
            return run.returncode, {"error": "non_json_cli_error"}
        return run.returncode, json.loads(run.stdout)

    def ok(node, *command):
        code, result = cli(node, *command)
        assert code == 0, (node, command, result)
        return result

    def address(node):
        return f"{args.subnet}.{10 + node}:7400"

    def inventory():
        return [{"machine": row["id"], "advertise": row["info"]["advertise"], "block": row["block"]}
                for row in ok(1, "machines", "list")["items"]]

    started = time.monotonic_ns()
    before = inventory()
    assert len(before) == 3
    status = ok(1, "cluster", "status")
    assert status["leader"] and len(status["voters"]) == 3
    for node in (4, 5):
        assert ok(node, "status")["cluster"] is None
    token = ok(1, "token", "create", "--scope", "join", "--max-uses", "1", "--ttl", "5m")["token"]
    barrier = threading.Barrier(2)

    def contend(node, ingress):
        barrier.wait(timeout=2)
        sent = time.monotonic_ns()
        code, result = cli(node, "join", "--peer", address(ingress), "--token-stdin",
                           "--advertise", address(node), token=token)
        return {"node": node, "ingress": ingress, "code": code, "error_code": result.get("error"),
                "launch_relative_ns": sent - started, "elapsed_ms": (time.monotonic_ns() - sent) / 1e6}

    with ThreadPoolExecutor(max_workers=2) as pool:
        participants = [pool.submit(contend, node, ingress) for node, ingress in ((4, 1), (5, 2))]
        results = [task.result() for task in participants]
    after = inventory()
    launch = [row["launch_relative_ns"] for row in results]
    span = (max(launch) - min(launch)) / 1e6
    failed = next(row["node"] for row in results if row["code"] != 0)
    print(json.dumps({"before": before, "after": after, "contenders": results, "release_span_ms": span,
                      "elapsed_ms": (time.monotonic_ns() - started) / 1e6}, indent=2))
    assert sorted(row["code"] for row in results) == [0, 1] and span <= 50
    assert len(after) == len({row["block"] for row in after}) == 4
    assert not any(row["advertise"] == address(failed) for row in after)
    assert ok(failed, "status")["cluster"] is None


if __name__ == "__main__":
    main()
