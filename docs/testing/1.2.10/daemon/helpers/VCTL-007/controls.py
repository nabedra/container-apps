#!/usr/bin/env python3
"""The two claim rejection probes, in isolation from the synthetic 500-row population."""
import json
import os
import time

from cloud import BASE, PY, ZONES, boot, cli, docker, on, record


def controls(host, ip):
    cli(host, "setup", "--name", "controls", "--advertise", ip + ":7400", "--api-name", ip)
    plan = cli(host, "machine", "plan", "--layout", "resilient", "--zones", ",".join(ZONES),
               "--budget", "2", "--expires-in", "10s")["placements"]
    assert len(plan) == 2 and all(r["profile"] == "controller" for r in plan)

    def claim(label, row, instance):
        data = dict(op="claim", body=dict(reservation=row["reservation"], instance_id=instance))
        result = json.loads(on(host, PY, "/machine.py", "probe", stdin=json.dumps(data)).stdout)
        result["until_expiry_ms"] = row["expires_at"] - result.pop("now")
        record(label, **result)
        return result

    # Binding commits before confirmation, while the returned invitation is still inactive.
    first = claim("bind", plan[0], "i-000000000000000c1")
    wrong = claim("wrong-instance", plan[0], "i-000000000000000c2")
    time.sleep(max(0, plan[1]["expires_at"] / 1000 - time.time() + .25))
    expired = claim("expired", plan[1], "i-000000000000000c3")
    assert first["status"] == 201 and first["issued"] and first["uses"] == 1
    assert first["scope"] == "join-as-controller"
    assert wrong["until_expiry_ms"] > 0 and expired["until_expiry_ms"] < 0
    assert all(r["status"] == 409 and r["code"] == "conflict" and not r.get("issued")
               for r in (wrong, expired))


if __name__ == "__main__":
    assert __debug__
    network = "vctl007-controls-" + str(os.getpid())
    host, ip = network + "-1", BASE + "21"
    docker("network", "create", "--internal", "--subnet", "172.31.207.0/24", network)
    try:
        boot(host, network, ip, "i-00000000000000021", ZONES[0])
        controls(host, ip)
    finally:
        docker("rm", "-fv", host, check=False)
        docker("network", "rm", network)
