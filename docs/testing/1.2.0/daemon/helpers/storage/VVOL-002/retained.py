#!/usr/bin/env python3
"""Verify local retained ownership, data, disk charge and cleanup."""

import argparse
import copy
from hashlib import sha256
import json
import time
from uuid import uuid4

from nabedra_container_apps import App, Volume

from callbacks import MIB, containers, current_leader, poll, rows
from v3_fixture import Http, IMAGE, VOTERS, code, emit, local, sdk, spec, start_fixture


START = [
    "sh", "-ec",
    "if ! test -s /data/sentinel; then "
    "dd if=/dev/zero of=/data/sentinel bs=1M count=64 status=none; "
    "printf 'v3-local-fixture' >>/data/sentinel; sync; fi; "
    "sha256sum /data/sentinel; exec sleep 3600",
]
SIZE = 128 * MIB
HASH = sha256(bytes(64 * MIB) + b"v3-local-fixture").hexdigest()


def app(name, *, retain=True):
    kwargs = {} if retain else {"retain": False}
    obj = App(name, image=IMAGE, port=None, command=START, stop_timeout="1s",
              reserved_cpu=0.1, reserved_memory="32Mi",
              volumes={"/data": Volume("disk", type="local", size="128Mi", **kwargs)})
    body = {"resources": [spec("app", obj)]}
    if retain:
        # Exercise the server's default without the SDK materializing it.
        del body["resources"][0]["spec"]["volumes"]["/data"]["retain"]
    return body


def find_volumes(http, name):
    return http.ok("GET", f"volumes?app_id={name}")["items"]


def charge(http, machine):
    return http.ok("GET", f"machines/{machine}")["resources"]["allocated"]["disk"]


def get_file(machine, path):
    result = local(machine, "sha256sum", path, check=False)
    if result.returncode == 0:
        return result.stdout.decode().split()[0]


def setup(http, name, *, retain=True):
    body = app(name, retain=retain)
    before = {item["id"]: item["resources"]["allocated"]["disk"]
              for item in http.ok("GET", "machines")["items"]}
    http.ok("POST", "deploy", body)
    row, = poll(lambda: find_volumes(http, name))
    volume_id = row["volume_id"]
    machine = f"m{int(row['machine_id'])}"
    root = f"/var/lib/nca/volumes/{name}/disk/main/0.{volume_id}"
    assert poll(lambda: get_file(machine, f"{root}/sentinel") == HASH)
    observed_charge = charge(http, row["machine_id"])
    assert observed_charge == before[row["machine_id"]] + SIZE, (before, row, observed_charge)
    assert http.ok("GET", f"volumes/{volume_id}") == row
    emit("local disk live", row=row, sha256=HASH, path=root,
         before=before[row["machine_id"]], allocated=observed_charge)
    return body, row, machine, root, before[row["machine_id"]]


def retained(http, name, active, machine, path, baseline):
    http.ok("DELETE", f"apps/{name}")
    poll(lambda: not containers(name))
    row, = http.ok("GET", f"volumes?app_id={name}&state=retained")["items"]
    expected = {**active, "state": "retained"}
    assert row == expected and http.ok("GET", f"volumes/{row['volume_id']}") == row
    assert get_file(machine, f"{path}/sentinel") == HASH
    assert charge(http, row["machine_id"]) == baseline + SIZE
    emit("detached retained local disk", row=row, sha256=HASH, allocated=charge(http, row["machine_id"]))
    return row


def reject(http, label, method, path, body, expected, *, home=None, keep=None):
    before = [find_volumes(http, key) for key in home] if home else None
    status, reply, api_request = http.call(method, path, body)
    after = [find_volumes(http, key) for key in home] if home else None
    error = reply.get("error", {}) if isinstance(reply, dict) else {}
    emit("retained claim refusal", label=label, status=status, code=code(reply),
         message=error.get("message"), api_request=api_request, unchanged=before == after)
    assert status == expected and before == after, (label, status, code(reply))
    if keep is not None:
        assert keep in error.get("message", ""), error


def modified(body, change):
    case = copy.deepcopy(body)
    change(case["resources"][0]["spec"])
    return case


def adoption(http, read, name):
    body, row, home, path, baseline = setup(http, name)
    volume = row["volume_id"]
    adopt = {**body, "adopt": [volume]}
    reject(http, "live volume cannot be adopted", "POST", "deploy", adopt, 409, home=[name])
    reject(http, "live volume cannot be disposed", "DELETE", f"volumes/{volume}", None, 409, home=[name])
    active = retained(http, name, row, home, path, baseline)
    local(home, "systemctl", "restart", "nca")
    poll(lambda: http.ok("GET", f"volumes/{volume}") == active)
    assert get_file(home, f"{path}/sentinel") == HASH
    assert charge(http, active["machine_id"]) == baseline + SIZE
    emit("restart preserves retained charge and bytes", machine=home, row=active, sha256=HASH,
         allocated=charge(http, active["machine_id"]))
    reject(http, "drain names retained physical ID", "POST", f"machines/{active['machine_id']}:drain",
           {}, 409, home=[name], keep=volume)
    reject(http, "name collision requires exact retained IDs", "POST", "deploy",
           body, 409, home=[name], keep=volume)
    reject(read, "non-admin adoption", "POST", "deploy", adopt, 403, home=[name])
    reject(read, "non-admin disposal", "DELETE", f"volumes/{volume}", None, 403, home=[name])

    def set_size(declaration):
        declaration["volumes"]["/data"]["size"] = 192 * MIB

    def set_type(declaration):
        declaration["volumes"]["/data"]["type"] = "persistent"

    def set_slot(declaration):
        declaration["scale"] = 0

    def set_location(declaration):
        declaration["requires"] = {"unmatched-fixture-location": "required"}

    for label, change in [
        ("wrong size", set_size), ("wrong type", set_type), ("wrong slot", set_slot),
        ("wrong location", set_location),
        ("wrong app ID", lambda declaration: declaration.update(id=f"{name}-wrong")),
        ("wrong volume name", lambda declaration: declaration["volumes"]["/data"].update(name="other")),
    ]:
        reject(http, label, "POST", "deploy", modified(adopt, change), 409, home=[name, f"{name}-wrong"])
    reject(http, "duplicate claim in one batch", "POST", "deploy",
           {**adopt, "adopt": [volume, volume]}, 409, home=[name])

    before_rev = http.ok("GET", "cluster/status")["revision"]
    preview = http.ok("POST", "deploy", {**adopt, "dry_run": True})
    expected = {"app": name, "volume": "disk", "slot": 0}
    bindings = [change for change in preview["changes"] if "adopt" in change["diff"]]
    assert len(bindings) == 1 and bindings[0]["resource_id"] == volume
    assert bindings[0]["diff"]["adopt"]["after"] == expected
    assert http.ok("GET", "cluster/status")["revision"] == before_rev
    assert http.ok("GET", f"volumes/{volume}") == active
    assert charge(http, active["machine_id"]) == baseline + SIZE
    emit("local adoption preview", binding=bindings[0], revision=before_rev,
         allocated=charge(http, active["machine_id"]))

    other = Http(next(node for node in VOTERS if node != "m2"))
    key = f"{name}-adoption"
    payload = {**adopt, "review_token": preview["review_token"]}
    connection = http.connection()
    try:
        request = http.send(connection, "POST", "deploy", payload, {"Idempotency-Key": key})
        sql = f"SELECT response FROM idempotency WHERE key='{key}'"
        result, = poll(lambda: rows(current_leader(), sql))
        receipt = json.loads(result["response"])["Ok"]["deployment"]
    finally:
        connection.close()
    replay = other.ok("POST", "deploy", payload, {"Idempotency-Key": key})
    assert receipt == replay and replay["revision"] == before_rev + 1
    after, = poll(lambda: find_volumes(http, name))
    assert after["volume_id"] == volume and after["app_incarnation"] == row["app_incarnation"]
    assert charge(http, active["machine_id"]) == baseline + SIZE
    assert poll(lambda: containers(name)) and get_file(home, f"{path}/sentinel") == HASH
    assert "adopt" not in http.ok("GET", f"apps/{name}")
    reject(http, "already claimed volume", "POST", "deploy", adopt, 409, home=[name])
    emit("adoption commit and lost-reply replay", receipt_id=receipt["id"], original_request=request,
         row=after, sha256=HASH, allocated=charge(http, active["machine_id"]))

    assert retained(http, name, row, home, path, baseline)["app_incarnation"] == row["app_incarnation"]
    stale = http.ok("POST", "deploy", {**adopt, "dry_run": True})
    assert http.ok("DELETE", f"volumes/{volume}")["state"] == "deleting"
    reject(http, "candidate disposed after preview", "POST", "deploy",
           {**adopt, "review_token": stale["review_token"]}, 409)
    poll(lambda: http.call("GET", f"volumes/{volume}")[0] == 404)
    assert get_file(home, f"{path}/sentinel") is None
    assert charge(http, active["machine_id"]) == baseline
    emit("confirmed adopted-disk disposal", volume=volume, allocated=baseline)


def local_discard(http, name):
    _, row, home, path, baseline = setup(http, name, retain=False)
    start = time.monotonic()
    http.ok("DELETE", f"apps/{name}")
    poll(lambda: http.call("GET", f"volumes/{row['volume_id']}")[0] == 404, 60)
    assert get_file(home, f"{path}/sentinel") is None
    assert charge(http, row["machine_id"]) == baseline
    emit("retain-false discard", volume=row["volume_id"], elapsed_s=round(time.monotonic() - start, 3),
         allocated=baseline)


def offline_disposal(http, name):
    body, row, home, path, baseline = setup(http, name)
    volume = row["volume_id"]
    retained(http, name, row, home, path, baseline)
    if home == "m2":
        http = Http("m4")
    local(home, "systemctl", "stop", "nca")
    try:
        poll(lambda: http.ok("GET", "cluster/status")["quorum_available"])
        assert http.ok("DELETE", f"volumes/{volume}") == {"state": "deleting"}
        start = time.monotonic()
        adopt = {**body, "adopt": [volume]}
        reject(http, "local cleanup pending", "POST", "deploy", adopt, 409, home=[name])
        samples = []
        statuses = []
        for _ in range(5):
            entry = poll(lambda: http.ok("GET", f"volumes/{volume}"))
            assert entry["state"] == "deleting" and entry["volume_id"] == volume
            allocated = poll(lambda: charge(http, row["machine_id"]))
            assert allocated == baseline + SIZE
            assert get_file(home, f"{path}/sentinel") == HASH
            samples.append(allocated)
            statuses.append(entry)
            time.sleep(4)
        emit("cleanup held while pinned daemon stopped", volume=volume, samples=samples,
             statuses=statuses, elapsed_s=round(time.monotonic() - start, 3))
    finally:
        local(home, "systemctl", "start", "nca")
    poll(lambda: http.call("GET", f"volumes/{volume}")[0] == 404)
    assert get_file(home, f"{path}/sentinel") is None
    assert charge(http, row["machine_id"]) == baseline
    emit("pinned daemon returns and confirms cleanup", volume=volume, allocated=baseline)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline-only", action="store_true")
    args = parser.parse_args()
    start_fixture()
    prefix = f"vvol-local-{uuid4().hex[:8]}"
    http = Http("m2")
    if args.offline_only:
        offline_disposal(http, f"{prefix}-offline")
        return
    with sdk() as cluster:
        token = cluster.tokens.create(scope="read", expires_in="15m")
        try:
            adoption(http, Http("m2", token.value, tls_key=http.key), f"{prefix}-adopt")
            local_discard(http, f"{prefix}-discard")
            offline_disposal(http, f"{prefix}-offline")
        finally:
            cluster.tokens.revoke(token.id)


if __name__ == "__main__":
    main()
