#!/usr/bin/env python3
"""Drive the live volume protocol with a local, single-loop-device provider."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import random
import subprocess
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume

from v3_fixture import FIXTURE, Http, IMAGE, VOTERS, code, emit, local, sdk, spec, start_fixture


OPS = ("create", "resize", "detach", "attach", "delete")
MACHINES = (*VOTERS, "m3")
MIB = 2 ** 20
LIVE_COMMAND = [
    "sh", "-ec",
    "if ! test -s /data/sentinel; then "
    "dd if=/dev/zero of=/data/sentinel bs=1M count=64 status=none; "
    "printf 'v3-block-fixture' >>/data/sentinel; sync; fi; "
    "sha256sum /data/sentinel; exec sleep 3600",
]


def poll(read, seconds=45):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = read()
        except (OSError, AssertionError):
            result = None
        if result:
            return result
        time.sleep(0.25)
    raise AssertionError(f"condition did not settle within {seconds}s")


def rows(machine, sql):
    output = local(machine, "sqlite3", "-readonly", "-json", "/var/lib/nca/state.db", sql).stdout
    return json.loads(output or b"[]")


def current_leader(node="m2"):
    value = Http(node).ok("GET", "cluster/status")["leader_id"]
    return f"m{int(value)}" if value else None


def open_operation(http, app, op, excluded=()):
    def fetch():
        events = http.ok("GET", f"events?types=volume.{op}")["items"]
        event = next((e for e in reversed(events) if e["data"]["app_id"] == app
                      and e["data"]["request_id"] not in excluded), None)
        if not event:
            return None
        data = event["data"]
        row = http.ok("GET", f"volumes/{data['volume_id']}")
        return (event, row) if row["request_id"] == data["request_id"] else None

    event, row = poll(fetch)
    emit("current provider event", event=event, row=row)
    assert len({str(event["id"]), row["request_id"], row["volume_id"]}) == 3
    return event, row


def containers(app, running=True):
    result = []
    for machine in MACHINES:
        args = ["docker", "ps"]
        if not running:
            args.append("-a")
        res = local(machine, *args, "--filter", f"label=nca.alloc={app}/main/0", "-q")
        result.extend((machine, container) for container in res.stdout.decode().split())
    return result


def mounts(volume):
    return [machine for machine in MACHINES if local(
        machine, "findmnt", "--mountpoint", f"/var/lib/nca/volumes/_mounts/{volume}", check=False,
    ).returncode == 0]


def refuse(http, label, request, body, expected, *, action="done", protected=None):
    before = http.ok("GET", f"volumes/{protected}") if protected else None
    key = f"rejected-callback-{uuid4().hex}"

    def submit():
        result = http.call("POST", f"volumes/{request}:{action}", body, {"Idempotency-Key": key})
        if result[0] in (502, 503, 504):
            emit("temporary callback reply", label=label, status=result[0], error=code(result[1]),
                 api_request=result[2])
            return None
        return result

    status, reply, api_request = poll(submit, 25)
    after = http.ok("GET", f"volumes/{protected}") if protected else None
    observed_mounts = mounts(protected) if protected else None
    emit("rejected callback", label=label, operation_request=request, status=status,
         error=code(reply), api_request=api_request, unchanged=before == after, mounts=observed_mounts)
    assert status == expected and before == after, (label, status, code(reply))


def terminal(http, infra_key, event, body, *, action="done"):
    request = event["data"]["request_id"]
    volume = event["data"]["volume_id"]
    path = f"volumes/{request}:{action}"
    old = current_leader()
    rng = random.Random(request)
    survivors = [node for node in VOTERS if node != old]
    rng.shuffle(survivors)
    origin = Http(survivors[0], infra_key, tls_key=http.key)
    receipt_sql = f"SELECT op,receipt FROM volume_operation WHERE request_id='{request}' AND receipt IS NOT NULL"
    connection = origin.connection()
    try:
        api_request = origin.send(connection, "POST", path, body)
        initial = poll(lambda: rows(old, receipt_sql), 15)
    finally:
        # Deliberately discard the response once the operation receipt exists.
        connection.close()

    local(old, "systemctl", "stop", "nca")
    try:
        def elected():
            candidate = current_leader(survivors[0])
            return candidate if candidate in survivors else None

        updated_leader = poll(elected, 30)

        def snapshot():
            reader = Http(survivors[0])
            status, state, _ = reader.call("GET", f"volumes/{volume}")
            assert status in (200, 404), (status, code(state))
            log = reader.ok("GET", f"events?types={event['type']}")["items"]
            return (status, state if status == 200 else code(state),
                    [x["id"] for x in log if x["data"]["request_id"] == request])

        before = snapshot()
        with ThreadPoolExecutor(max_workers=5) as executor:
            replies = list(executor.map(
                lambda node: Http(node, infra_key, tls_key=http.key).call("POST", path, body),
                [*survivors, *survivors, survivors[0]],
            ))
        after = snapshot()
        assert all(status == 200 and result == {"applied": True} for status, result, _ in replies), replies
        assert before == after, (before, after)
        assert rows(updated_leader, receipt_sql) == initial and len(initial) == 1
        emit("terminal receipt after lost reply and failover", event=event["id"], operation_request=request,
             original_api_request=api_request, initial=initial, replay_replies=replies,
             previous_leader=old, leader=updated_leader, controllers=survivors,
             state=after, mounts=mounts(volume))
    finally:
        local(old, "systemctl", "start", "nca")
    poll(lambda: rows(old, receipt_sql) == initial and Http(old).ok("GET", "cluster/status")["quorum_available"], 25)


class Device:
    def __init__(self, marker):
        self.marker = marker
        self.image = f"/var/lib/nca/{marker}.img"
        self.nodes = {}

    def allocate(self, machine):
        assert not self.nodes, self.nodes
        with TemporaryDirectory(prefix="vvol-block-") as tmp:
            image = f"{tmp}/block.img"
            with open(image, "wb") as stream:
                stream.truncate(192 * MIB)
            subprocess.run(["mkfs.ext4", "-q", "-F", "-L", self.marker[:16], image], check=True)
            self.upload(machine, image)
        return self.bind(machine)

    def upload(self, machine, file):
        with open(file, "rb") as stream:
            subprocess.run(["docker", "exec", "-i", f"{FIXTURE}-{machine}",
                            "sh", "-ec", 'cat > "$1"', "upload", self.image],
                           stdin=stream, check=True, timeout=60)

    def bind(self, machine):
        assert machine not in self.nodes
        node = local(machine, "losetup", "--find", "--show", self.image).stdout.decode().strip()
        assert node.startswith("/dev/loop"), node
        self.nodes[machine] = node
        fs = local(machine, "blkid", "-p", "-s", "UUID", "-o", "value", node).stdout.decode().strip()
        emit("provider attach", machine=machine, device=node, filesystem_uuid=fs)
        return node, fs

    def release(self, machine, volume):
        assert not mounts(volume), mounts(volume)
        node = self.nodes.pop(machine)
        state = local(machine, "losetup", "-j", self.image).stdout.decode()
        assert state.startswith(f"{node}:"), state
        local(machine, "losetup", "-d", node)
        emit("provider detach", machine=machine, device=node)

    def transfer(self, previous, next_machine):
        if previous != next_machine:
            with TemporaryDirectory(prefix="vvol-block-") as tmp:
                image = f"{tmp}/block.img"
                with open(image, "wb") as stream:
                    subprocess.run(["docker", "exec", f"{FIXTURE}-{previous}", "cat", self.image],
                                   stdout=stream, check=True, timeout=60)
                self.upload(next_machine, image)
            self.remove_file(previous)

    def remove_file(self, machine):
        assert machine not in self.nodes
        local(machine, "rm", "-f", "--", self.image)


def physical_hash(app, expected_machine):
    machine, container = poll(lambda: containers(app))[0]
    assert machine == expected_machine and len(containers(app)) == 1

    def read():
        result = local(machine, "docker", "exec", container, "sha256sum", "/data/sentinel", check=False)
        if result.returncode == 0:
            return result.stdout.decode().split()[0]

    return poll(read)


def declaration(app_id, size):
    return App(app_id, image=IMAGE, port=None, command=LIVE_COMMAND, stop_timeout="1s",
               reserved_cpu=0.1, reserved_memory="32Mi",
               volumes={"/data": Volume("disk", type="persistent", size=size)})


def block_flow(http, infra, read, name):
    provider = Device(name)
    app = declaration(name, "128Mi")
    http.ok("POST", "deploy", {"resources": [spec("app", app)]})
    create, opened = open_operation(http, name, "create")
    volume = opened["volume_id"]
    create_id = opened["request_id"]
    machine = f"m{int(opened['machine_id'])}"
    external = f"fixture-{name}"
    assert not containers(name, running=False) and not mounts(volume)
    for label, body in [
        ("missing external ID", {}),
        ("NFS supplied for block", {"external_id": external, "nfs": "fixture:/x"}),
        ("non-normalized device", {"external_id": external, "device": "/dev/../disk"}),
        ("irrelevant argument", {"external_id": external, "target": "other-machine"}),
    ]:
        refuse(infra, label, create_id, body, 400, protected=volume)
    refuse(infra, "volume ID in place of request", volume, {}, 404, protected=volume)
    refuse(infra, "unknown request", f"vr-missing-{name}", {}, 404, protected=volume)
    # Read credentials cannot access the callback. Inspect the same row as admin.
    refuse(read, "read-only principal", create_id, {"external_id": external}, 403, protected=volume)
    assert not containers(name, running=False) and not mounts(volume)

    node, filesystem = provider.allocate(machine)
    terminal(http, infra.key, create, {"external_id": external, "device": node})
    sentinel = physical_hash(name, machine)
    assert sentinel == sha256(bytes(64 * MIB) + b"v3-block-fixture").hexdigest()
    assert mounts(volume) == [machine], mounts(volume)
    emit("create mounted sentinel", volume=volume, device=node, filesystem_uuid=filesystem,
         machine=machine, sha256=sentinel)
    app = declaration(name, "192Mi")
    http.ok("POST", "deploy", {"resources": [spec("app", app)]})
    resize, resize_row = open_operation(http, name, "resize")
    refuse(infra, "resize rejects provisioning fields", resize_row["request_id"],
           {"external_id": external}, 400, protected=volume)
    terminal(http, infra.key, resize, {})
    assert http.ok("GET", f"volumes/{volume}")["size_bytes"] == 192 * MIB
    assert physical_hash(name, machine) == sentinel

    http.ok("DELETE", f"apps/{name}")
    detach, detach_row = open_operation(http, name, "detach")
    assert not containers(name) and not mounts(volume)
    refuse(infra, "detach rejects provisioning fields", detach_row["request_id"],
           {"external_id": external}, 400, protected=volume)
    provider.release(machine, volume)
    terminal(http, infra.key, detach, {})
    retained = http.ok("GET", f"volumes/{volume}")
    assert retained["state"] == "retained" and retained["external_id"] == external
    adopt_and_delete(http, infra, provider, app, retained, machine, filesystem, sentinel,
                     [create_id, resize_row["request_id"], detach_row["request_id"]])


def adopt_and_delete(http, infra, provider, app, retained, machine, filesystem, sentinel, previous):
    name = app.id
    volume = retained["volume_id"]
    external = retained["external_id"]
    adopted = {"resources": [spec("app", app)], "adopt": [volume]}
    preview = http.ok("POST", "deploy", {**adopted, "dry_run": True})
    assert http.ok("GET", f"volumes/{volume}") == retained
    changes = [change for change in preview["changes"] if "adopt" in change["diff"]]
    assert len(changes) == 1 and changes[0]["resource_id"] == volume
    http.ok("POST", "deploy", {**adopted, "review_token": preview["review_token"]})
    attach, attach_row = open_operation(http, name, "attach")
    assert not containers(name, running=False) and not mounts(volume)
    next_machine = f"m{int(attach_row['machine_id'])}"
    refuse(infra, "wrong attach identity", attach_row["request_id"],
           {"external_id": f"{external}-wrong"}, 409, protected=volume)
    refuse(infra, "conflicting superseded create", previous[0],
           {"external_id": f"{external}-wrong"}, 409, protected=volume)
    provider.transfer(machine, next_machine)
    attached, reattached_fs = provider.bind(next_machine)
    assert filesystem == reattached_fs
    terminal(http, infra.key, attach, {"external_id": external, "device": attached})
    assert physical_hash(name, next_machine) == sentinel
    assert mounts(volume) == [next_machine], mounts(volume)
    emit("adopted block sentinel", volume=volume, device=attached, filesystem_uuid=reattached_fs,
         size=attach_row["size_bytes"], machine=next_machine, sha256=sentinel,
         incarnation=attach_row["app_incarnation"], preview=changes)

    http.ok("DELETE", f"apps/{name}")
    next_detach, next_detach_row = open_operation(http, name, "detach", previous)
    assert not containers(name) and not mounts(volume)
    provider.release(next_machine, volume)
    infra.ok("POST", f"volumes/{next_detach_row['request_id']}:done", {})
    http.ok("DELETE", f"volumes/{volume}")
    delete, delete_row = open_operation(http, name, "delete")
    assert http.ok("GET", f"volumes/{volume}")["state"] == "deleting"
    refuse(infra, "late conflicting detach during delete", next_detach["data"]["request_id"],
           {"message": "synthetic late detach"}, 409, action="failed", protected=volume)
    refuse(infra, "delete rejects provisioning fields", delete_row["request_id"],
           {"external_id": external}, 400, protected=volume)
    refuse(infra, "late conflicting attach during delete", attach_row["request_id"],
           {"external_id": external, "device": "/dev/wrong"}, 409, protected=volume)
    assert infra.ok("POST", f"volumes/{next_detach_row['request_id']}:done", {}) == {"applied": True}
    assert http.ok("GET", f"volumes/{volume}") == delete_row
    provider.remove_file(next_machine)
    terminal(http, infra.key, delete, {})
    assert http.call("GET", f"volumes/{volume}")[0] == 404
    assert not mounts(volume) and not containers(name)
    ids = [*previous, *(row["request_id"] for row in [attach_row, next_detach_row, delete_row])]
    assert len(set(ids)) == 6
    emit("operation identities and final absence", volume=volume, requests=ids)


def shared_failure_flow(http, infra, name):
    app = App(name, image=IMAGE, port=None, command=["sleep", "1800"],
              stop_timeout="1s", reserved_cpu=0.1, reserved_memory="32Mi",
              volumes={"/data": Volume("shared", type="shared", size="128Mi", retain=False)})
    body = {"resources": [spec("app", app)]}
    http.ok("POST", "deploy", body)
    create, row = open_operation(http, name, "create")
    request, volume = row["request_id"], row["volume_id"]
    external = f"fixture-{name}"
    for label, provisioning in [
        ("shared create missing NFS", {"external_id": external}),
        ("shared create malformed NFS", {"external_id": external, "nfs": "fixture:/../bad"}),
        ("shared create accepts no device", {"external_id": external, "device": "/dev/loop0",
                                            "nfs": "fixture:/valid"}),
    ]:
        refuse(infra, label, request, provisioning, 400, protected=volume)
    assert not containers(name, running=False)
    message = f"synthetic-confidential-{uuid4().hex}"
    terminal(http, infra.key, create, {"message": message}, action="failed")
    failed = http.ok("GET", f"volumes/{volume}")
    expected = f"provider reported a permanent create failure (reference {sha256(message.encode()).hexdigest()[:12]})"
    assert failed["state"] == "failed" and failed["message"] == expected
    emit("sanitized permanent failure", row=failed)
    refuse(infra, "conflicting permanent failure", request, {"message": "different"}, 409,
           action="failed", protected=volume)
    refuse(infra, "conflicting successful terminal answer", request,
           {"external_id": external, "nfs": "fixture:/valid"}, 409, protected=volume)
    body["resources"][0]["spec"]["env"] = {"FIXTURE_GENERATION": "2"}
    http.ok("POST", "deploy", body)
    fresh, next_row = open_operation(http, name, "create", [request])
    assert next_row["volume_id"] != volume
    assert infra.ok("POST", f"volumes/{request}:failed", {"message": message}) == {"applied": True}
    assert http.ok("GET", f"volumes/{next_row['volume_id']}") == next_row
    http.ok("DELETE", f"apps/{name}")
    infra.ok("POST", f"volumes/{fresh['data']['request_id']}:failed", {"message": "fixture cleanup"})
    poll(lambda: http.ok("GET", f"volumes?app_id={name}")["items"] == [])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--resume-retained", help="resume this script's retained block fixture by app ID")
    mode.add_argument("--shared-only", help="resume this script's shared failure fixture by responder job ID")
    args = parser.parse_args()
    def available():
        return all(Http(node).ok("GET", "cluster/status")["quorum_available"] for node in VOTERS)

    poll(available)
    start_fixture()
    name = (args.resume_retained.removesuffix("-block") if args.resume_retained else
            args.shared_only or f"vvol-cb-{uuid4().hex[:8]}")
    assert name.startswith("vvol-cb-")
    http = Http("m2")
    with sdk() as cluster:
        infra_token = cluster.tokens.create(scope="infrastructure", expires_in="20m")
        read_token = cluster.tokens.create(scope="read", expires_in="20m")
        infra = Http("m2", infra_token.value, tls_key=http.key)
        read = Http("m2", read_token.value, tls_key=http.key)
        controller_job = Job(
            name, image=IMAGE, on=[f"volume.{op}" for op in OPS], infrastructure=True,
            command=["sh", "-ec", "printf '%s\n' \"$NCA_EVENT\"; sleep 2"],
            reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s", timeout="15s",
        )
        cluster.deploy(controller_job)
        try:
            if args.resume_retained:
                marker = args.resume_retained
                assert marker.startswith("vvol-cb-") and marker == f"{name}-block"
                retained, = http.ok("GET", f"volumes?app_id={marker}&state=retained")["items"]
                provider = Device(marker)
                machine, = [node for node in MACHINES if local(
                    node, "test", "-f", provider.image, check=False,
                ).returncode == 0]
                filesystem = local(machine, "blkid", "-p", "-s", "UUID", "-o", "value",
                                   provider.image).stdout.decode().strip()
                queries = rows(current_leader(), "SELECT request_id FROM volume_operation "
                               f"WHERE volume_id='{retained['volume_id']}' ORDER BY request_id")
                previous = [entry["request_id"] for entry in queries]
                sentinel = sha256(bytes(64 * MIB) + b"v3-block-fixture").hexdigest()
                adopt_and_delete(http, infra, provider, declaration(marker, retained["size_bytes"]),
                                 retained, machine, filesystem, sentinel, previous)
            elif not args.shared_only:
                block_flow(http, infra, read, f"{name}-block")
            shared_failure_flow(http, infra, f"{name}-shared")
        finally:
            for token in [infra_token, read_token]:
                cluster.tokens.revoke(token.id)
            pending = [row for row in http.ok("GET", "volumes")["items"]
                       if row["app_id"].startswith(f"{name}-")]
            if pending:
                emit("remaining fixture inventory", entries=pending)
            else:
                poll(lambda: http.ok("DELETE", f"jobs/{name}"))


if __name__ == "__main__":
    main()
