"""VAWS-003 on real AWS. EXPECTED.md says how each sentence is observed. Run by aws.sh on the test
machine, which the shared fixture makes a controller."""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared-disks"))

from lib import *  # noqa: E402,F403
import fixture  # noqa: E402
from nabedra_container_apps import Cluster, Job, MachineScale, Volume, aws, errors  # noqa: E402

TYPE = "t3.medium"
GIB = 2**30
IMAGE = START = ""  # the helper's image of this commit and the script that puts nca on a worker
EFS = os.environ.get("NCA_TEST_EFS", "")
OWN = {**TAGS, "team": "vaws-disks"}  # the owner's tags: the account asks for TAGS, "team" is ours
METADATA = ["FORWARD", "-d", "169.254.169.254", "-j", "DROP"]  # the containers' way to it, one hop further
OLD_COMMIT = "30f96d2e99776aecd117b145b9fe0b5f2ba536c8"  # release/1.2.5
HERE = Path(__file__).resolve().parent
EBS = ("1", "2", "3", "4", "5", "9")
RETAINED = "a deleted retained volume is gone in EC2"

v = Verdicts({
    "1": ["three apps run on one machine at the same time", "three disks are attached to it", "gp3 and encrypted",
          "with the owner's tags"],
    "2": ["drained, the app runs on the other machine", "with the same file", "the old machine no longer has the disk"],
    "3": ["ended in EC2 without a drain, the app runs on another machine", "with the same file",
          "the ended machine no longer has the disk"],
    "4": ["4 GiB inside the pod", "without losing the file", "4 GiB in EC2"],
    "5": [RETAINED, "a volume without retain is gone with its app"],
    "6": ["the file system had no folder of this cluster", "two pods on two machines", "each reads the other's files",
          "from the first deploy on"],
    "7": ["the volume says that no file system is configured"],
    "8": ["a refused disk type is told on the volume", "a refused key is told on the volume"],
    "9": ["13 disks are attached to one machine", "all 13 write and read"],
    "control": ["the handler of 1.2.5 fails (1)", "for the reason of the row: its second disk"],
})


def volumes_helper(**settings) -> Job:
    settings.setdefault("tags", OWN)
    return aws.Volumes(image=IMAGE, **settings)


def machines_helper() -> Job:
    return aws.Machines(TYPE, start_script=START, tags=OWN, image=IMAGE)


def persistent(size: str = "1Gi", retain: bool = True, name: str = "data") -> Volume:
    return Volume(name, type="persistent", size=size, retain=retain)


def efs_listing() -> list[str]:
    """What is in the file system, three folders deep, mounted by the kernel alone: no NFS program
    is installed for the check, so none can hide that a machine lacks one."""
    at = socket.gethostbyname(f"{EFS}.efs.{os.environ['AWS_DEFAULT_REGION']}.amazonaws.com")
    mount = "/run/vaws-efs"
    subprocess.run(["sudo", "mkdir", "-p", mount], check=True)
    options = f"vers=4.1,soft,timeo=100,addr={at},clientaddr={fixture.imds('meta-data/local-ipv4')}"
    subprocess.run(["sudo", "timeout", "60", "mount", "-i", "-t", "nfs4", "-o", options, f"{at}:/", mount], check=True)
    try:
        found = subprocess.run(["sudo", "timeout", "60", "find", mount, "-mindepth", "1", "-maxdepth", "3", "-printf",
                                "%P\n"], capture_output=True, text=True, check=True)
        return sorted(found.stdout.split())
    finally:
        subprocess.run(["sudo", "umount", "-l", mount], check=False)


def new_worker(cluster: Cluster, known: set[str], limit: float = 600):
    return wait("a new worker is active", lambda: next((m for m in workers(cluster) if m.id not in known), None), limit)


def body(check: "fixture.Check") -> None:
    global IMAGE, START
    try:
        if "6" in v.parts and not EFS:
            raise fixture.Failed("no NCA_TEST_EFS from the AWS check runner")
        check.controller()
        cluster = use(check)
        # The machine's metadata service answers two hops away for the control. The product gets AWS's one.
        fixture.root("iptables", "-t", "mangle", "-I", *METADATA)
        IMAGE, START = check.helper_image(), check.start_script()
        checks(check, cluster)
    finally:
        v.report(check)


def checks(check: "fixture.Check", cluster: Cluster) -> None:
    folders_before = None
    if "6" in v.parts:
        try:
            folders_before = efs_listing()
        except Exception as error:  # noqa: BLE001 - the other sentences don't need it
            v.note("6", f"the file system could not be listed: {error}")

    log("== setup: two workers from aws.Machines in the controller's subnet, aws.Volumes")
    cluster.deploy(MachineScale(min=2, max=2), machines_helper(), volumes_helper(**({"efs": EFS} if EFS else {})))
    two = wait("two workers are active", lambda: workers(cluster) if len(workers(cluster)) == 2 else None, 900)
    w1, w2 = sorted(two, key=lambda m: m.id)
    zones = {instance(m.instance_id)["Placement"]["AvailabilityZone"] for m in (w1, w2)}
    log(f"  workers: {w1.instance_type}, {w2.instance_type}, zones {sorted(zones)}")
    if len(zones) != 1:
        raise RuntimeError(f"the two workers are in {len(zones)} zones: the setup asks for one")
    if "6" in v.parts:
        shared_volume(cluster, w1, w2, folders_before)
    if "1" in v.parts:
        ebs_lifecycle(cluster, w1, w2)
    else:
        if "4" in v.parts:
            growth_only(cluster, w2)
        if "9" in v.parts:
            many_volumes(cluster, w2)
        if "3" in v.parts:
            abrupt_loss_only(cluster, w1, w2)
        if "9" in v.parts:
            # Keep the 13 attached disks quiet during abrupt recovery, then remove the app.
            with v.step():
                cluster.apps.remove("vaws-many")
    if "7" in v.parts:
        missing_efs(cluster)
    if "8" in v.parts:
        provider_refusals(cluster)
    if "control" in v.parts:
        with v.step():
            cluster.deploy(volumes_helper(**({"efs": EFS} if EFS else {})))
        control(check, cluster)


def pin_worker(cluster: Cluster, label: str):
    worker = need("an active t3.medium for " + label,
                  lambda: next((m for m in workers(cluster) if m.instance_type == TYPE), None), 600)
    cluster.machines.label(worker.id, {label: "here"})
    return worker


def shared_volume(cluster: Cluster, w1, w2, folders_before: list[str] | None) -> None:
    cluster_id = cluster.status().id
    for m in (w1, w2):
        cluster.machines.label(m.id, {"vaws-share": "yes"})

    # (6) first, so that it is the first deploy of a shared volume on the file system.
    with v.step("6"):
        if folders_before is not None:
            v.part("6", "the file system had no folder of this cluster", not [p for p in folders_before if cluster_id in p],
                   f"before the first deploy it held {folders_before or 'nothing'}")
        began = time.monotonic()
        cluster.deploy(test_app("vaws-share", {"/share": Volume("files", type="shared")},
                                requires={"vaws-share": "yes"}, scale=2, hello=True, cpu=1.2))
        try:
            ready = wait("two pods of the shared app are ready",
                         lambda: ready_on(cluster, "vaws-share", {w1.id, w2.id}, 2), 600)
        except Missed as missed:
            raise Missed(f"{missed}; the cluster says: {said_about(cluster, 'vaws-share')}") from None
        v.part("6", "two pods on two machines", {p.machine_id for p in ready} == {w1.id, w2.id},
               f"{len(ready)} ready pods on {len({p.machine_id for p in ready})} machines")
        v.part("6", "from the first deploy on", True, f"ready {took(began)} after the first deploy, nothing done by hand")

        def both() -> dict | None:
            seen = {}
            for _ in range(30):
                answer = ask("vaws-share", timeout=3)
                seen[answer["host"]] = answer
                if len(seen) == 2:
                    return seen
            return None

        def crossed() -> str | None:
            seen = wait("both pods answer", both, 120, every=3)
            a, b = sorted(seen)
            for reader, writer in ((a, b), (b, a)):
                for name, digest in seen[writer]["written"].items():
                    if seen[reader]["dirs"]["/share"]["files"].get(name) != digest:
                        return None
            names = sorted(seen[a]["dirs"]["/share"]["files"])
            return f"each pod reads the other's files with the same SHA-256 ({len(names)} files, type {seen[a]['dirs']['/share']['type']})"

        first = wait("each pod reads what the other wrote at its start", crossed, 180)
        late = answer_of("vaws-share", "POST", "/write?dir=/share&name=later&mib=4")
        wait("a later file is read by both",
             lambda: (s := both()) and all(i["dirs"]["/share"]["files"].get("later") == late["sha256"] for i in s.values()), 120, every=3)
        v.part("6", "each reads the other's files", True, f"{first}; a 4 MiB file written later is read by both")
        log(f"  the file system now holds {efs_listing()}")
    with v.step():
        cluster.apps.remove("vaws-share")


def ebs_lifecycle(cluster: Cluster, w1, w2) -> None:
    # (1) Only w1 is labelled, so the three apps can run nowhere else.
    with v.step("1"):
        cluster.machines.label(w1.id, {"vaws": "here"})
        names = ["vaws-a", "vaws-b", "vaws-c"]
        began = time.monotonic()
        cluster.deploy(test_app("vaws-a", {"/data": persistent()}, requires={"vaws": "here"}),
                       test_app("vaws-b", {"/data": persistent()}, requires={"vaws": "here"}),
                       test_app("vaws-c", {"/data": persistent("2Gi")}, requires={"vaws": "here"}))
        try:
            wait("the three apps are ready on one machine",
                 lambda: all(ready_on(cluster, n, {w1.id}) for n in names), 600)
        except Missed as missed:
            v.part("1", "three apps run on one machine at the same time", False,
                   f"{missed}; the cluster says: {[said_about(cluster, n) for n in names]}")
        else:
            v.part("1", "three apps run on one machine at the same time", True,
                   f"all three ready {took(began)} after the deploy")
        disks = [disk_of(cluster, n) for n in names]
        seen = awscli("ec2", "describe-volumes", "--volume-ids", *disks)["Volumes"]  # one answer: the same moment
        v.part("1", "three disks are attached to it",
               len(disks) == len(set(disks)) == len(seen) == 3 and all(attached_to(d) == [w1.instance_id] for d in seen),
               f"{len(set(disks))} disks, attached to the worker: {sum(attached_to(d) == [w1.instance_id] for d in seen)}")
        v.part("1", "gp3 and encrypted", len(seen) == 3 and all(d["VolumeType"] == "gp3" and d["Encrypted"] for d in seen),
               ", ".join(f"{d['VolumeType']} {'encrypted' if d['Encrypted'] else 'NOT encrypted'} {d['Size']} GiB" for d in seen))
        missing = [sorted(k for k, val in OWN.items() if tags_of(d).get(k) != val) for d in seen]
        v.part("1", "with the owner's tags", len(missing) == 3 and not any(missing),
               f"tags {sorted(OWN)} on each disk" if len(missing) == 3 and not any(missing) else f"missing or different: {missing}")

    # (2)
    sha = sha_c = None
    drained = False
    with v.step("2"):
        need("the source app is ready on the original worker", lambda: ready_on(cluster, "vaws-a", {w1.id}), 120)
        sha = answer_of("vaws-a", "POST", "/write?dir=/data&name=blob&mib=64")["sha256"]
        disk = disk_of(cluster, "vaws-a")
        cluster.machines.label(w2.id, {"vaws": "here"})
        began = time.monotonic()
        try:
            cluster.machines.drain(w1.id, timeout="10m")
        except errors.ContainerAppsError as error:
            raise Missed(f"the drain failed: {error}") from None
        drained = True
        remaining = 600 - (time.monotonic() - began)
        if remaining <= 0:
            raise Missed("the drain and move exceeded 600 s")
        wait("the app is ready on the other machine", lambda: ready_on(cluster, "vaws-a", {w2.id}), remaining)
        v.part("2", "drained, the app runs on the other machine", True, f"ready there {took(began)} after the drain began")
        after = answer_of("vaws-a")["dirs"]["/data"]["files"].get("blob")
        v.part("2", "with the same file", after == sha, f"64 MiB, SHA-256 {'the same' if after == sha else f'{after} instead of {sha}'}")
        wait("EC2 shows the disk on the new machine only", lambda: attached_to(volume(disk)) == [w2.instance_id], 120)
        held = [b["Ebs"]["VolumeId"] for b in instance(w1.instance_id)["BlockDeviceMappings"]]
        v.part("2", "the old machine no longer has the disk", disk not in held,
               f"EC2: the disk is attached to the new machine only; the old one has {len(held)} disk(s), not it")

    # (3) The drained machine goes, a new one comes, then the one with the apps is ended in EC2.
    w3 = None
    with v.step("3"):
        if not drained:
            raise RuntimeError("the previous step did not drain the original worker")
        need("the source apps are ready on the surviving worker",
             lambda: ready_on(cluster, "vaws-a", {w2.id}) and ready_on(cluster, "vaws-c", {w2.id}), 120)
        cluster.machines.remove(w1.id)
        previous = instance(w1.instance_id)
        if previous and previous["State"]["Name"] not in ("shutting-down", "terminated"):
            terminate(w1.instance_id)
        w3 = new_worker(cluster, {w1.id, w2.id})
        replacement = instance(w3.instance_id)
        source = instance(w2.instance_id)
        if not replacement or not source or replacement["Placement"]["AvailabilityZone"] != source["Placement"]["AvailabilityZone"]:
            raise RuntimeError("the replacement and surviving worker must be in the same zone")
        disk = disk_of(cluster, "vaws-a")
        sha2 = answer_of("vaws-a", "POST", "/write?dir=/data&name=blob2&mib=16")["sha256"]
        sha_c = answer_of("vaws-c", "POST", "/write?dir=/data&name=blob&mib=16")["sha256"]
        cluster.machines.label(w3.id, {"vaws": "here"})
        observe_abrupt_loss(cluster, w2, w3, disk, sha, sha2)
        wait("the other two apps are ready there too",
             lambda: ready_on(cluster, "vaws-b", {w3.id}) and ready_on(cluster, "vaws-c", {w3.id}), 600)

    # (4)
    with v.step("4"):
        observe_growth(cluster, sha_c, requires={"vaws": "here"})

    # (5)
    if RETAINED in v.parts["5"]:
        with v.step("5"):
            disk = disk_of(cluster, "vaws-b")
            ident = next(x.id for x in cluster.volumes.list(app_id="vaws-b") if x.external_id == disk)
            cluster.apps.remove("vaws-b")
            wait("the volume is retained", lambda: cluster.volumes.get(ident).state == "retained", 300)
            kept = volume(disk) is not None
            began = time.monotonic()
            cluster.volumes.remove(ident)
            wait("EC2 no longer has the disk", lambda: volume(disk) is None, 600)
            v.part("5", RETAINED, kept,
                   f"the disk was there while retained and gone {took(began)} after the volume was deleted")
    with v.step("5"):
        target = pin_worker(cluster, "vaws-tmp")
        cluster.deploy(test_app("vaws-tmp", {"/data": persistent(retain=False)}, requires={"vaws-tmp": "here"}))
        wait("the app without retain is ready", lambda: ready_on(cluster, "vaws-tmp", {target.id}), 600)
        disk = disk_of(cluster, "vaws-tmp")
        began = time.monotonic()
        cluster.apps.remove("vaws-tmp")
        wait("EC2 no longer has its disk", lambda: volume(disk) is None, 600)
        v.part("5", "a volume without retain is gone with its app", True, f"gone {took(began)} after the app was removed")

    # (9)
    many_volumes(cluster)
    with v.step():
        cluster.apps.remove("vaws-many")


def many_volumes(cluster: Cluster, target=None) -> None:
    with v.step("9"):
        if target is None:
            target = pin_worker(cluster, "vaws-many")
        else:
            target_id = target.id
            target = need("the chosen t3.medium worker is active",
                          lambda: next((m for m in workers(cluster) if m.id == target_id and m.instance_type == TYPE), None), 600)
            cluster.machines.label(target.id, {"vaws-many": "here"})
        dirs = [f"/v{n:02}" for n in range(1, 14)]
        began = time.monotonic()
        cluster.deploy(test_app("vaws-many", {d: persistent(retain=False, name=d[1:]) for d in dirs},
                                requires={"vaws-many": "here"}))
        try:
            ready = wait("the app with 13 disks is ready",
                         lambda: ready_on(cluster, "vaws-many", {target.id}), 900)
        except Missed as missed:
            raise Missed(f"{missed}; the cluster says: {said_about(cluster, 'vaws-many')}") from None
        machine = cluster.machines.get(ready[0].machine_id)
        ids = {x.external_id for x in cluster.volumes.list(app_id="vaws-many") if x.external_id}
        held = {b["Ebs"]["VolumeId"] for b in instance(machine.instance_id)["BlockDeviceMappings"]}
        v.part("9", "13 disks are attached to one machine", len(ids) == 13 and ids <= held,
               f"{len(ids & held)} of the app's 13 on one {machine.instance_type}, which has {len(held)} disks in all; ready {took(began)} after the deploy")
        wrote = {d: answer_of("vaws-many", "POST", f"/write?dir={d}&name=f&mib=4")["sha256"] for d in dirs}
        answer = answer_of("vaws-many")
        seen = answer["dirs"]
        good = [d for d in dirs if seen[d]["files"].get("f") == wrote[d] and seen[d]["type"] == "ext4"]
        # Mount sources can be reused /proc/.../fd/N names. The kernel's device number
        # identifies the mounted filesystem.
        devices = {seen[d]["device_number"] for d in dirs}
        matches = sum(seen[d]["device_number"] == seen[d]["mount_device_number"] for d in dirs)
        root = answer["root_device_number"]
        root_ok = root == answer["root_mount_device_number"] and root not in devices
        v.part("9", "all 13 write and read", len(good) == 13 and len(devices) == 13 and matches == 13 and root_ok,
               f"{len(good)} of 13 read back what was written, on {len(devices)} different devices; "
               f"{matches} of 13 device numbers agree with mountinfo, root verified and separate: {root_ok}")


def growth_only(cluster: Cluster, target) -> None:
    # (4) independently of a loss or drain, on the worker that survives the focused loss.
    with v.step("4"):
        requires = {"vaws-grow": "here"}
        cluster.machines.label(target.id, requires)
        cluster.deploy(test_app("vaws-c", {"/data": persistent("2Gi")}, requires=requires))
        need("the 2 GiB app is ready on its original worker", lambda: ready_on(cluster, "vaws-c", {target.id}), 600)
        disk = need("the growth app has its persistent disk", lambda: disk_of(cluster, "vaws-c"), 120)
        need("EC2 shows a 2 GiB disk on the original worker only",
             lambda: (d := volume(disk)) and d["Size"] == 2 and attached_to(d) == [target.instance_id], 120)
        try:
            sha_c = answer_of("vaws-c", "POST", "/write?dir=/data&name=blob&mib=16")["sha256"]
        except Missed as missed:
            raise RuntimeError(f"the step could not start: {missed}") from None
        need("the original 16 MiB file reads back with its SHA-256",
             lambda: ask("vaws-c")["dirs"]["/data"]["files"].get("blob") == sha_c, 120)
        observe_growth(cluster, sha_c, requires=requires, disk=disk)


def observe_growth(cluster: Cluster, sha_c: str | None, *, requires: dict[str, str], disk: str | None = None) -> None:
    need("the 2 GiB app is ready", lambda: ready_on(cluster, "vaws-c", {m.id for m in workers(cluster)}), 120)
    before = answer_of("vaws-c")["dirs"]["/data"]
    if sha_c is None:
        sha_c = answer_of("vaws-c", "POST", "/write?dir=/data&name=blob&mib=16")["sha256"]
    if disk is None:
        disk = disk_of(cluster, "vaws-c")
    began = time.monotonic()
    cluster.deploy(test_app("vaws-c", {"/data": persistent("4Gi")}, requires=requires))
    # ext4 keeps a few percent for itself: 2 GiB show as 1.9, 4 GiB as 3.9.
    grown = wait("the pod shows the new size",
                 lambda: (d := ask("vaws-c")["dirs"]["/data"]) and d["bytes"] > 3.6 * GIB and d, 900)
    v.part("4", "4 GiB inside the pod", 1.8 * GIB < before["bytes"] <= 2 * GIB and grown["bytes"] <= 4 * GIB,
           f"{before['bytes'] / GIB:.2f} GiB before, {grown['bytes'] / GIB:.2f} GiB {took(began)} after the deploy")
    after = grown["files"].get("blob")
    v.part("4", "without losing the file", after == sha_c,
           "same SHA-256" if after == sha_c else f"{after} instead of {sha_c}")
    size = volume(disk)["Size"]
    v.part("4", "4 GiB in EC2", size == 4 and disk_of(cluster, "vaws-c") == disk, f"{size} GiB, the same disk")


def abrupt_loss_only(cluster: Cluster, source, target) -> None:
    # (3) alone: both original workers are active in the same zone. No drain or replacement is needed.
    with v.step("3"):
        cluster.machines.label(source.id, {"vaws": "here"})
        cluster.deploy(test_app("vaws-a", {"/data": persistent()}, requires={"vaws": "here"}))
        need("the source app is ready on the original worker", lambda: ready_on(cluster, "vaws-a", {source.id}), 600)
        disk = need("the source app has its persistent disk", lambda: disk_of(cluster, "vaws-a"), 120)
        need("EC2 shows the disk on the source machine only",
             lambda: attached_to(volume(disk)) == [source.instance_id], 120)
        try:
            sha = answer_of("vaws-a", "POST", "/write?dir=/data&name=blob&mib=64")["sha256"]
            sha2 = answer_of("vaws-a", "POST", "/write?dir=/data&name=blob2&mib=16")["sha256"]
        except Missed as missed:
            raise RuntimeError(f"the step could not start: {missed}") from None
        need("both original files read back with their SHA-256",
             lambda: (files := ask("vaws-a")["dirs"]["/data"]["files"])
             and files.get("blob") == sha and files.get("blob2") == sha2, 120)
        cluster.machines.label(target.id, {"vaws": "here"})
        need("the other worker is active and eligible",
             lambda: (m := cluster.machines.get(target.id)).state == "active" and m.labels.get("vaws") == "here", 120)
        observe_abrupt_loss(cluster, source, target, disk, sha, sha2, check_identity=True)


def observe_abrupt_loss(cluster: Cluster, source, target, disk: str, sha: str, sha2: str, *, check_identity: bool = False) -> None:
    need("the source app is still on the worker to be ended", lambda: ready_on(cluster, "vaws-a", {source.id}), 120)
    began = time.monotonic()
    terminate(source.instance_id)
    # Unreachable after 60 s, a forced detach after 5 minutes unless the machine is removed first.
    remaining = 720 - (time.monotonic() - began)
    if remaining <= 0:
        raise Missed("the abrupt loss and move exceeded 720 s")
    wait("the app is ready on the new machine", lambda: ready_on(cluster, "vaws-a", {target.id}), remaining)
    v.part("3", "ended in EC2 without a drain, the app runs on another machine", True,
           f"ready {took(began)} after the instance was ended")
    files = answer_of("vaws-a")["dirs"]["/data"]["files"]
    same = files.get("blob2") == sha2 and files.get("blob") == sha
    v.part("3", "with the same file", same, "both files have their SHA-256" if same else f"found {files}")
    now = wait("EC2 shows the disk on the new machine only",
               lambda: (d := volume(disk)) and attached_to(d) == [target.instance_id] and d, 120)
    ended = instance(source.instance_id)
    state = ended["State"]["Name"] if ended else "not found"
    held = source.instance_id not in attached_to(now) and state in ("shutting-down", "terminated")
    measured = f"the ended instance is {state}, the disk is attached to the new one only"
    if check_identity:
        same_disk = disk_of(cluster, "vaws-a") == disk
        held = held and same_disk
        measured += "; the same disk ID" if same_disk else "; the app's disk ID changed"
    v.part("3", "the ended machine no longer has the disk", held, measured)


def missing_efs(cluster: Cluster) -> None:
    # (7)
    with v.step("7"):
        pin_worker(cluster, "vaws-noefs")
        cluster.deploy(volumes_helper())  # without efs=
        began = time.monotonic()
        cluster.deploy(test_app("vaws-noefs", {"/share": Volume("files", type="shared", retain=False)}, requires={"vaws-noefs": "here"}))
        pattern = re.compile(r"no .{0,20}file ?system|file ?system.{0,40}(not |no )(configured|given|set)|efs=", re.I)
        told = wait("the volume says so",
                    lambda: next((x.message for x in cluster.volumes.list(app_id="vaws-noefs")
                                  if x.message and pattern.search(x.message)), None), 300)
        v.part("7", "the volume says that no file system is configured", True, f"after {took(began)}: {told!r}")
    with v.step():
        log(f"  vaws-noefs: {said_about(cluster, 'vaws-noefs')}")
        cluster.apps.remove("vaws-noefs")


def provider_refusals(cluster: Cluster) -> None:
    # (8) The account allows gp3 only, so AWS refuses io2. No key has this alias.
    for part, app, settings, pattern in (
        ("a refused disk type is told on the volume", "vaws-badtype", {"type": "io2", "iops": 100},
         r"io2|volume ?type|disk type|UnauthorizedOperation|not authorized"),
        ("a refused key is told on the volume", "vaws-badkey", {"kms_key": "alias/nca-vaws-no-such-key"}, r"kms|\bkey\b"),
    ):
        with v.step("8"):
            pin_worker(cluster, app)
            before = {d["VolumeId"] for d in volumes_of_run()}
            cluster.deploy(volumes_helper(**settings))
            began = time.monotonic()
            cluster.deploy(test_app(app, {"/data": persistent("4Gi", retain=False)}, requires={app: "here"}))
            try:
                told = wait("the volume says why",
                            lambda: next((f"{x.state}: {x.message}" for x in cluster.volumes.list(app_id=app)
                                          if x.message and re.search(pattern, x.message, re.I)), None), 600)
            except Missed as missed:
                raise Missed(f"{missed}; the cluster says: {said_about(cluster, app)}") from None
            said = took(began)
            time.sleep(60)  # a disk that AWS accepts and then drops is gone by now
            left = {d["VolumeId"] for d in volumes_of_run() if d["Size"] == 4} - before  # not a system disk
            ready = sum(p.ready for p in pods(cluster, app))
            v.part("8", part, not left and not ready,
                   f"after {said}: {told[:300]!r}; {len(left)} new disks in EC2; {ready} ready pods")
        with v.step():
            log(f"  {app}: {said_about(cluster, app)}")
            cluster.apps.remove(app)


def old_handler_image(check: "fixture.Check") -> str:
    """The handler of 1.2.5 with the SDK it shipped with, changed only as control-tags.patch says."""
    work = check.work / "old-handler"
    for command in (["git", "init", "-q", str(work)],
                    ["git", "-C", str(work), "fetch", "-q", "--depth", "1", "https://github.com/nabedra/container-apps", OLD_COMMIT],
                    ["git", "-C", str(work), "checkout", "-q", "FETCH_HEAD"],
                    ["git", "-C", str(work), "apply", str(HERE / "control-tags.patch")]):
        subprocess.run(command, check=True)
    return check.helper_image(context=work, name="nca-aws-125")


def control(check: "fixture.Check", cluster: Cluster) -> None:
    with v.step("control"):
        ref = old_handler_image(check)
        job = "aws-volumes"
        for app in cluster.apps.list():
            if app.id.startswith("vaws-"):
                cluster.apps.remove(app.id)
        requested = set()

        def clean_worker():
            volumes = cluster.volumes.list()
            for item in volumes:
                if item.state == "retained" and item.id not in requested:
                    cluster.volumes.remove(item.id)
                    requested.add(item.id)
            active = any(cluster.jobs.runs.list(job, state=state, limit=1)
                         for state in ("pending", "running"))
            if volumes or active:
                return None
            return next((m for m in workers(cluster)
                         if len(instance(m.instance_id)["BlockDeviceMappings"]) == 1), None)

        try:
            clean = need("no product volumes or volume jobs remain and a worker has only its system disk",
                         clean_worker, 600)
        except RuntimeError as error:
            states = sorted(item.state for item in cluster.volumes.list())
            raise RuntimeError(f"{error}; remaining volume states: {states}") from None

        # The old handler reads its keys from the metadata service itself, two hops away.
        fixture.root("iptables", "-t", "mangle", "-D", *METADATA)
        cluster.deploy(Job(job, image=ref, on=["volume.*"], infrastructure=True, timeout="15m",
                           env={"AWS_DEFAULT_REGION": os.environ["AWS_DEFAULT_REGION"], "VAWS_TAGS": json.dumps(TAGS)},
                           reserved_cpu=0.1, max_cpu=1, reserved_memory="128Mi", max_memory="256Mi"))
        if cluster.jobs.get(job).image != ref:
            raise RuntimeError("the volume job did not switch to the 1.2.5 image")
        before_apps = last_event(cluster)
        cluster.machines.label(clean.id, {"vaws-old": "yes"})
        names = ["vaws-old-a", "vaws-old-b", "vaws-old-c"]
        cluster.deploy(*(test_app(n, {"/data": persistent()}, requires={"vaws-old": "yes"}) for n in names))
        try:
            wait("all three apps of the control are ready", lambda: all(ready_on(cluster, n, {clean.id}) for n in names), 300)
            ran = 3
        except Missed:
            ran = sum(bool(ready_on(cluster, n, {clean.id})) for n in names)
        said = [said_about(cluster, n) for n in names]
        held = len(instance(clean.instance_id)["BlockDeviceMappings"]) - 1
        v.part("control", "the handler of 1.2.5 fails (1)", ran < 3 and held < 3,
               f"after 5 minutes {ran} of 3 apps ready, {held} of 3 disks attached to the one machine")
        creation_events = {event["id"] for event in events(cluster, "volume.create")
                           if event["id"] > before_apps and event["data"].get("app_id") in names}
        runs = [run for run in cluster.jobs.runs.list(job) if run.event_id in creation_events]
        control_logs = []
        for run in runs:
            try:
                with cluster.jobs.runs.logs(run.id) as stream:
                    control_logs.extend(line.message for line in stream)
            except errors.ContainerAppsError as error:
                log(f"  no log of an old-handler run: {error}")
        reason = next((line for line in control_logs
                       if re.search(r"create failed:.*(?:/dev/sdf|device.{0,80}already in use)", line, re.I)), None)
        v.part("control", "for the reason of the row: its second disk", held >= 1 and reason is not None,
               f"{len(creation_events)} control create events, {len(runs)} corresponding handler runs, "
               f"{(reason or control_logs or said)!s:.400}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="+", choices=["ebs", "3", "4", "7", "8", "9", "control"],
                        help="rerun the EBS lifecycle (1–4, 5b, 9), abrupt loss, growth, missing EFS, provider refusals, 13 disks or negative control")
    args = parser.parse_args()
    if args.only:
        selected = {number for group in args.only for number in (EBS if group == "ebs" else (group,))}
        for number in v.parts:
            if number not in selected:
                log(f"NOT SELECTED VAWS-003 ({number})")
        selected_parts = {number: list(parts) for number, parts in v.parts.items() if number in selected}
        if "ebs" in args.only:
            log("NOT SELECTED VAWS-003 (5a): retained volume deletion already observed")
            selected_parts["5"].remove(RETAINED)
        v = Verdicts(selected_parts)
    fixture.run("VAWS-003", list(v.parts), body, minutes=90)
