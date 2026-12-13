#!/usr/bin/env python3
"""Verify local slot identity and scratch lifecycle on the disposable live cluster."""

import copy
import json
import time
from uuid import uuid4

from nabedra_container_apps import App, Volume

from callbacks import MACHINES, MIB, poll
from v3_fixture import Http, IMAGE, code, emit, local, spec, start_fixture


VOLUMES = {"local": "/data", "scratch": "/scratch"}
INITIAL, GROWN = 128 * MIB, 192 * MIB
SCRATCH = 96 * MIB
VOL_ROOT = "/var/lib/nca/volumes"


def declaration(name):
    command = [
        "sh", "-ec",
        "for dir in /data /scratch; do "
        'if test -s "$dir/sentinel"; then echo "$dir reused"; continue; fi; '
        'dd if=/dev/zero of="$dir/sentinel" bs=1M count=64 status=none; '
        'cat /proc/sys/kernel/random/uuid >>"$dir/sentinel"; sync; '
        'echo "$dir initialized"; done; exec sleep 3600',
    ]
    app = App(
        name, image=IMAGE, port=None, command=command, stop_timeout="1s",
        reserved_cpu=0.1, reserved_memory="32Mi", scale=3,
        volumes={"/data": Volume("disk", type="local", size="128Mi", retain=False),
                 "/scratch": Volume("scratch", type="ephemeral", size="96Mi")},
    )
    return {"resources": [spec("app", app)]}


def inventory(http, name):
    return {entry["slot"]: entry for entry in http.ok("GET", f"volumes?app_id={name}")["items"]
            if entry["type"] == "local"}


def hash_at(machine, path):
    result = local(machine, "sha256sum", f"{path}/sentinel", check=False)
    if result.returncode == 0:
        return result.stdout.decode().split()[0]


def actual(name, expected):
    slots = {}
    for machine in MACHINES:
        ids = local(machine, "docker", "ps", "-q", "--filter", "label=nca.alloc").stdout.decode().split()
        if not ids:
            continue
        summary = '{{json (index .Config.Labels "nca.alloc")}} {{json .Mounts}} {{.Id}}'
        lines = local(machine, "docker", "inspect", "-f", summary, *ids).stdout.decode().splitlines()
        for line in lines:
            label, rest = line.split(" ", 1)
            instance = json.loads(label)
            if not instance.startswith(f"{name}/main/"):
                continue
            slot = int(instance.rsplit("/", 1)[1])
            assert slot not in slots, ("overlapping local writers", name, slot, machine, slots[slot])
            mounts_json, container = rest.rsplit(" ", 1)
            mounts = {mount["Destination"]: mount["Source"] for mount in json.loads(mounts_json)}
            values = {}
            for kind, destination in VOLUMES.items():
                source = mounts.get(destination)
                assert source and source.startswith(f"{VOL_ROOT}/"), source
                digest = hash_at(machine, source)
                if digest is None:
                    return None
                values[kind] = {"path": source, "sha256": digest}
            slots[slot] = {"machine": machine, "container": container[:12], **values}
    return slots if set(slots) == set(expected) else None


def get_slots(http, name, expected):
    def ready():
        pods = http.ok("GET", f"apps/{name}/pods")["items"]
        if {pod["slot"] for pod in pods if pod["ready"]} == set(expected):
            return actual(name, expected)

    return poll(ready, 90)


def allocation(http):
    return {item["id"]: item["resources"]["allocated"]["disk"]
            for item in http.ok("GET", "machines")["items"]}


def expected_charge(http, before, inventory_, size, running=(0, 1, 2)):
    expected = before.copy()
    for entry in inventory_.values():
        expected[entry["machine_id"]] += size
        if entry["slot"] in running:
            expected[entry["machine_id"]] += SCRATCH
    observed = allocation(http)
    assert observed == expected, (observed, expected)
    return observed


def gone(machine, path):
    return local(machine, "test", "!", "-e", path, check=False).returncode == 0


def compare(original, replacement, expected, *, fresh_scratch):
    for slot in expected:
        before, after = original[slot], replacement[slot]
        assert before["machine"] == after["machine"]
        assert before["local"] == after["local"]
        if fresh_scratch:
            assert before["scratch"]["sha256"] != after["scratch"]["sha256"]
            assert before["scratch"]["path"] != after["scratch"]["path"]
            poll(lambda: gone(before["machine"], before["scratch"]["path"]), 60)


def run(http, name):
    before = allocation(http)
    body = declaration(name)
    invalid = copy.deepcopy(body)
    invalid["resources"][0]["spec"]["volumes"]["/scratch"]["retain"] = False
    status, reply, api_request = http.call("POST", "deploy", invalid)
    assert status == 400 and not inventory(http, name) and allocation(http) == before
    emit("ephemeral retain field refused", status=status, code=code(reply), api_request=api_request)
    http.ok("POST", "deploy", body)
    original = get_slots(http, name, range(3))
    owned = inventory(http, name)
    assert set(owned) == {0, 1, 2}
    assert all(value["backing"] == "local" and value["size_bytes"] == INITIAL for value in owned.values())
    assert len({slot["local"]["sha256"] for slot in original.values()}) == 3
    assert all(slot["local"]["path"].endswith(owned[ordinal]["volume_id"]) for ordinal, slot in original.items())
    emit("three live local and scratch slots", rows=owned, slots=original, baseline=before,
         allocated=expected_charge(http, before, owned, INITIAL))

    one = copy.deepcopy(body)
    one["resources"][0]["spec"]["scale"] = 1
    http.ok("POST", "deploy", one)
    parked = poll(lambda: actual(name, [0]), 60)
    compare(original, parked, [0], fresh_scratch=False)
    def detached():
        values = inventory(http, name)
        return values if all(values[i]["state"] == "detached" for i in [1, 2]) else None

    paused = poll(detached)
    for slot in (1, 2):
        state = paused[slot]
        assert state["state"] == "detached" and state["volume_id"] == owned[slot]["volume_id"]
        values = original[slot]
        assert hash_at(values["machine"], values["local"]["path"]) == values["local"]["sha256"]
        poll(lambda: gone(values["machine"], values["scratch"]["path"]), 60)
    emit("scale down left slot zero and parked slots one and two", rows=paused, slots=parked,
         allocated=expected_charge(http, before, owned, INITIAL, running=(0,)))

    http.ok("POST", "deploy", body)
    restored = get_slots(http, name, range(3))
    compare(original, restored, [1, 2], fresh_scratch=True)
    assert inventory(http, name) == owned
    emit("scale up restored local bytes and initialized new scratch", rows=owned, slots=restored)

    changed = copy.deepcopy(body)
    changed["resources"][0]["spec"]["env"] = {"FIXTURE_ROLLOUT": "replacement"}
    receipt = http.ok("POST", "deploy", changed)
    poll(lambda: http.ok("GET", f"deployments/{receipt['id']}")["state"] == "ready", 90)
    replacement = get_slots(http, name, range(3))
    compare(restored, replacement, range(3), fresh_scratch=True)
    assert inventory(http, name) == owned
    emit("rolling replacement preserved local bytes and discarded old scratch", slots=replacement)

    for machine in sorted({slot["machine"] for slot in replacement.values()}):
        local(machine, "systemctl", "restart", "nca")
        probe = Http(machine if machine != "m3" else "m2")
        poll(lambda: probe.ok("GET", "info"), 30)
    after_restart = get_slots(http, name, range(3))
    compare(replacement, after_restart, range(3), fresh_scratch=False)
    assert inventory(http, name) == owned
    emit("daemon restarts preserved local IDs and bytes", slots=after_restart)

    grown = copy.deepcopy(changed)
    grown["resources"][0]["spec"]["volumes"]["/data"]["size"] = GROWN
    http.ok("POST", "deploy", grown)
    grown_rows = inventory(http, name)
    assert all(entry["size_bytes"] == GROWN for entry in grown_rows.values())
    assert {k: entry["volume_id"] for k, entry in grown_rows.items()} == {
        k: entry["volume_id"] for k, entry in owned.items()
    }
    initial_disk = expected_charge(http, before, grown_rows, GROWN)
    emit("local growth changes reservation without replacing disks", rows=grown_rows, allocated=initial_disk)
    for label, fields in [
        ("shrink", {"size": INITIAL}),
        ("type change", {"type": "persistent"}),
        ("oversize growth", {"size": 2 ** 50}),
    ]:
        bad = copy.deepcopy(grown)
        bad["resources"][0]["spec"]["volumes"]["/data"].update(fields)
        status, reply, api_request = http.call("POST", "deploy", bad)
        assert status in (400, 409) and allocation(http) == initial_disk
        assert inventory(http, name) == grown_rows
        emit("local storage change refusal", label=label, status=status, code=code(reply),
             message=reply.get("error", {}).get("message"), api_request=api_request,
             allocated=initial_disk)

    http.ok("DELETE", f"apps/{name}")
    start = time.monotonic()
    poll(lambda: not inventory(http, name) and all(
        gone(slot["machine"], value["path"])
        for slot in replacement.values()
        for kind, value in slot.items() if kind in VOLUMES
    ), 60)
    assert allocation(http) == before
    emit("local and scratch cleanup", elapsed_s=round(time.monotonic() - start, 3), allocated=before)


def main():
    start_fixture()
    run(Http("m2"), f"vvol-slots-{uuid4().hex[:8]}")


if __name__ == "__main__":
    main()
