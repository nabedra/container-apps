"""VAWS-001, machines come and go on real AWS, as configured. EXPECTED.md says what counts.

    python3 -u run.py a|a-floor-diagnostic|b|b-diagnostic|c|c-diagnostic|control

a: sentences 1 to 6 and 9. a-floor-diagnostic: preconditions and sentence 1.
b: 7. c: 8. control: the negative control.
"""

import json
import os
import re
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import fixture  # noqa: E402

from nabedra_container_apps import MachineScale, aws  # noqa: E402

PART = sys.argv[1]
MINUTES = 60
TYPES = ["m7i.large", "m7i.xlarge"]
IDLE_ONE_MINUTE = {"idle_after": {"secs": 60, "nanos": 0}}
GIB = 2**30


# -- the preconditions -------------------------------------------------------------------------


def role_actions() -> set[str]:
    """What the role of the test controller may do, from the stack's template."""
    here = fixture.ROOT / "scripts" / "aws" / "setup.yaml"
    text = here.read_text() if here.exists() else ""
    for branch in ("harness/aws-helpers", "main"):
        if "HelperMachineRole" in text:
            break
        url = f"https://raw.githubusercontent.com/nabedra/container-apps/{branch}/scripts/aws/setup.yaml"
        text = urllib.request.urlopen(url, timeout=30).read().decode()
    block = text[text.index("\n  HelperMachineRole:"):text.index("\n  HelperMachineProfile:")]
    name = re.compile(r"\b(?:ec2|elasticfilesystem|iam|s3|ssm|kms|sts|pricing):[A-Za-z*]+")
    found, listing = set(), False
    for line in block.splitlines():
        line = line.split("#")[0].rstrip()
        action = re.match(r"\s*(?:- )?Action:\s*(.*)$", line)
        if action:
            found |= set(name.findall(action[1]))
            listing = not action[1]
        elif listing and re.match(r"\s*- [a-z0-9]+:[A-Za-z*]+$", line):
            found |= set(name.findall(line))
        else:
            listing = False
    return found - {"s3:GetObject", "s3:PutObject"}  # the check's own files in its bucket


def shipped_actions() -> set[str]:
    found: set[str] = set()
    for name in ("machines.json", "volumes.json"):
        policy = json.loads((fixture.ROOT / "aws-handler" / "policies" / name).read_text())
        for statement in policy["Statement"]:
            actions = statement["Action"]
            found |= set([actions] if isinstance(actions, str) else actions)
    return found


def preconditions(c) -> None:
    release = Path("/etc/os-release").read_text()
    c.sentence("pre", 'VERSION_ID="24.04"' in release and "ID=ubuntu" in release, "the controller runs Ubuntu 24.04")
    hops = c.hop_limit()
    c.sentence("pre", hops == 1, f"its metadata service allows {hops} network hop")
    try:
        role, files = role_actions(), shipped_actions()
        c.sentence("pre", role == files, "the role holds the actions of the two policy files"
                   f" (only the role: {sorted(role - files)}; only the files: {sorted(files - role)})")
    except Exception as e:
        c.sentence("pre", False, f"the two policy files could not be compared with the role: {type(e).__name__}: {e}")


# -- shared steps ------------------------------------------------------------------------------


def helper(c, image, types=TYPES, extra: str = "", **settings):
    settings.setdefault("tags", c.tags())
    return aws.Machines(types, image=image, start_script=c.start_script(extra=extra), **settings)


def remove(c, *apps: str) -> None:
    for app in apps:
        c.cluster.apps.remove(app)


def down_to(c, workers: int, seconds: float = 900):
    return c.wait(f"back at {workers} worker(s)", seconds,
                  lambda: len(c.workers()) == workers and len(c.ec2.alive()) == workers, 10)


def only_new(c, since: float, seconds: float = 300):
    return c.wait("EC2 shows a new instance", seconds, lambda: c.ec2.since(since), 3)


def attached_disks(instance: dict) -> list[dict]:
    ids = [mapping["Ebs"]["VolumeId"] for mapping in instance.get("BlockDeviceMappings", [])
           if mapping.get("Ebs", {}).get("VolumeId")]
    if not ids:
        return []
    return fixture.awsc("ec2", "describe-volumes", "--volume-ids", *ids)["Volumes"]


def nothing_left(c) -> None:
    """(9) The product itself removes what it made: with no minimum, every idle worker goes."""
    c.cluster.deploy(MachineScale(min=0, max=4))
    c.sentence("9", down_to(c, 0), f"with no minimum, EC2 has {len(c.ec2.alive())} and NCA {len(c.workers())} workers within 15 min")
    cluster = c.cluster.status().id
    live = "Name=instance-state-name,Values=pending,running,shutting-down,stopping,stopped"
    for label, tag in (("this run's", f"Name=tag:nca-run,Values={fixture.MARK}"),
                       ("this cluster's", f"Name=tag:nca-cluster,Values={cluster}")):
        def left():
            found = fixture.awsc("ec2", "describe-instances", "--filters", tag, live)
            instances = [i for r in found["Reservations"] for i in r["Instances"]]
            volumes = fixture.awsc("ec2", "describe-volumes", "--filters", tag)["Volumes"]
            return len(instances), len(volumes)

        c.wait(f"nothing with {label} tag", 180, lambda: left() == (0, 0), 10)
        instances, volumes = left()
        c.sentence("9", (instances, volumes) == (0, 0), f"{instances} instances and {volumes} disks with {label} tag are left")
    tagged = [n for n, m in c.ec2.machines.items() if m["tags"].get("nca-cluster") != cluster]
    c.sentence("9", c.ec2.machines and not tagged, f"every instance carried nca-cluster (without it: {tagged})")


# -- part a: sentences 1 to 6 and 9 ------------------------------------------------------------


def observe_floor(c) -> None:
    c.prepare()
    preconditions(c)
    # The three machine responders reserve 0.1 CPU each, leaving 0.1 for apps.
    c.controller(config=IDLE_ONE_MINUTE, allocatable_cpu=0.4)
    image = c.helper_image()

    began = time.time()
    c.cluster.deploy(MachineScale(min=1, max=4), helper(c, image))
    joined = c.wait("one worker joined", 300, lambda: c.joined(1))
    c.sentence("1", joined and time.time() - began <= 300, f"one worker joined {time.time() - began:.0f} s after the deploy (limit 300)")
    time.sleep(30)
    new = c.ec2.since(began)
    c.sentence("1", len(new) == 1 and len(c.workers()) == 1, f"{len(new)} instance started, {len(c.workers())} worker")
    name = new[0]
    seen, facts = c.describe(name), c.facts(name) or {}
    me = fixture.awsc("ec2", "describe-instances", "--instance-ids", c.instance)["Reservations"][0]["Instances"][0]
    c.sentence("1", seen["InstanceType"] == "m7i.large", f"its type is {seen['InstanceType']}")
    c.sentence("1", facts.get("os") == "ubuntu:24.04", f"the machine says it runs {facts.get('os')}")
    c.sentence("1", seen["SubnetId"] == c.subnet == facts.get("subnet"), "it is in the controller's subnet")
    mine = sorted(g["GroupId"] for g in me["SecurityGroups"])
    theirs = sorted(g["GroupId"] for g in seen["SecurityGroups"])
    c.sentence("1", theirs == mine == sorted(facts.get("groups", [])), f"it has the controller's security groups ({len(theirs)})")
    disks = attached_disks(seen)
    c.sentence("1", disks and all(d["Encrypted"] for d in disks),
               f"its disks are encrypted: {[(d['Size'], d['Encrypted']) for d in disks]} (GiB, encrypted)")


def part_a(c) -> None:
    observe_floor(c)

    began = time.time()
    c.cluster.deploy(c.app("fill", replicas=3))
    ok = c.wait("3 pods on 3 workers", 360, lambda: len({p.machine_id for p in c.running("fill")}) == 3 and len(c.joined(3) or []) >= 3)
    c.sentence("2", ok, f"3 pods of 1 CPU run on {len({p.machine_id for p in c.running('fill')})} workers "
               f"{time.time() - began:.0f} s after the deploy (limit 360)")

    began = time.time()
    c.cluster.deploy(c.app("big", cpu=3))
    ran = c.wait("the 3-CPU pod runs", 600, lambda: c.running("big"))
    kind = next((m.instance_type for m in c.workers() if ran and m.id == ran[0].machine_id), None)
    new = c.ec2.since(began)
    c.sentence("3", kind == "m7i.xlarge", f"the 3-CPU pod runs on an {kind}; started for it: {[c.ec2.machines[n]['type'] for n in new]}")
    remove(c, "big", "fill")
    c.wait("back at 1 worker before the disk pod", 900, lambda: down_to(c, 1, 0), 10)

    began = time.time()
    c.cluster.deploy(c.app("disk", cpu=0.25, disk="80Gi"))
    ran = c.wait("the 80 GiB pod runs", 600, lambda: c.running("disk"))
    c.sentence("4", ran, f"the pod that reserves 80 GiB runs after {time.time() - began:.0f} s")
    time.sleep(180)
    new = c.ec2.since(began)
    c.sentence("4", len(new) == 1, f"{len(new)} machine(s) started for it, watched 3 min past its start")
    if new:
        c.sentence("4", c.running("disk") and c.machine_of(new[0]) and c.running("disk")[0].machine_id == c.machine_of(new[0]).id,
                   f"it runs on that machine, whose disk has {[d['Size'] for d in attached_disks(c.describe(new[0]))]} GiB")
    remove(c, "disk")
    down_to(c, 1)

    c.cluster.deploy(c.app("fill", replicas=12))
    began = time.time()
    c.wait("4 workers", 600, lambda: len(c.joined(4) or []) == 4)
    time.sleep(600)
    window = [len(alive) for at, alive in c.ec2.samples if at >= began]
    c.sentence("5", max(window, default=0) == 4 and c.ec2.most <= 4,
               f"EC2 showed at most {max(window, default=0)} pending or running in {len(window)} looks, {c.ec2.most} in the whole run")
    waiting = [p for p in c.pods("fill") if not p.ready]
    said = {p.message for p in waiting}
    c.sentence("5", waiting and all("at its maximum of 4 machines" in (p.message or "") for p in waiting),
               f"{len(waiting)} pods are left over and say: {sorted(m or '' for m in said)[:2]}")

    began = time.time()
    remove(c, "fill")
    back = down_to(c, 1)
    c.sentence("6", back, f"{len(c.workers())} worker and {len(c.ec2.alive())} instance {time.time() - began:.0f} s after the apps went (limit 900)")
    alive = c.ec2.alive()
    others = {n: c.ec2.state(n) for n in c.ec2.machines if n not in alive}
    c.wait("the others are terminated", 120, lambda: all(c.ec2.state(n) == "terminated" for n in others), 10)
    others = {n: c.ec2.state(n) for n in others}
    c.sentence("6", others and set(others.values()) == {"terminated"}, f"every other instance ended: {others}")
    c.sentence("6", len(alive) == 1 and c.machine_of(alive[0]) is not None, "the instance left is the worker NCA lists")

    nothing_left(c)


# -- part b: sentence 7 ------------------------------------------------------------------------


def newest_image(owner: str, name: str) -> str:
    images = fixture.awsc("ec2", "describe-images", "--owners", owner, "--filters", f"Name=name,Values={name}")["Images"]
    return max(images, key=lambda i: i["CreationDate"])["ImageId"]


def part_b(c) -> None:
    c.controller(config=IDLE_ONE_MINUTE)
    image = c.helper_image()
    subnet = next(s for s in fixture.SUBNETS if s != c.subnet)
    groups = [fixture.GROUP, fixture.OTHER_GROUP]
    profile = fixture.WORKER_PROFILE.rsplit("/", 1)[-1]
    ami = newest_image("136693071363", "debian-13-amd64-*")
    variants = [
        ("os", {"os": "ubuntu:26.04"}, "ubuntu:26.04"),
        ("ami", {"ami": ami}, "debian:13"),
        ("template", {"launch_template": fixture.TEMPLATE}, "ubuntu:24.04"),
    ]
    c.cluster.deploy(MachineScale(min=0, max=4))
    for label, settings, system in variants:
        if PART == "b-diagnostic" and label == "os":
            continue
        try:
            machine_variant(c, image, subnet, groups, profile, label, settings, system)
        finally:
            remove(c, f"v-{label}")
            if not down_to(c, 0):
                c.sentence("7", False, f"[{label}] the idle machine was not ended within 15 min")
                c.end_workers()
                if not down_to(c, 0, 0):
                    raise fixture.Failed(f"[{label}] workers remain after fixture cleanup")


def machine_variant(c, image, subnet, groups, profile, label, settings, system) -> None:
    owner_tags = c.tags(team="platform", case=label)
    began = time.time()
    c.cluster.deploy(helper(c, image, types=["m7i.large"], extra="echo owner >/var/lib/nca-check/owner-script",
                            disk="60Gi", subnets=[subnet], security_groups=groups, role=profile, spot=True,
                            tags=owner_tags, **settings))
    c.cluster.deploy(c.app(f"v-{label}"))
    new = only_new(c, began)
    if not new:
        c.sentence("7", False, f"[{label}] no machine was started: {c.problem()}")
        return
    name = new[0]
    ran = c.wait(f"[{label}] the pod runs", 600, lambda: c.running(f"v-{label}"))
    c.sentence("7", ran, f"[{label}] the machine joined and runs the pod after {time.time() - began:.0f} s")
    c.wait(f"[{label}] the machine reports after the join", 90,
           lambda: (c.facts(name) or {}).get("daemon") == "active")
    facts = c.facts(name) or {}
    try:
        seen = c.describe(name)
    except (fixture.Failed, IndexError, KeyError) as error:
        c.sentence("7", False, f"[{label}] instance inspection failed: {error}")
        seen = {}
    try:
        disks = attached_disks(seen)
    except fixture.Failed as error:
        c.sentence("7", False, f"[{label}] attached disk inspection failed: {error}")
        disks = []

    def has(ok, text):
        c.sentence("7", ok, f"[{label}] {text}")

    has(facts.get("os") == system, f"the machine runs {facts.get('os')}")
    if label == "ami":
        has(seen.get("ImageId") == settings["ami"], "EC2 started it from the given image")
    has(len(disks) == 1 and disks[0]["Size"] == 60 and disks[0]["Encrypted"] and 59 * GIB <= facts.get("disk_bytes", 0) <= 61 * GIB,
        f"disk: EC2 {[(d['Size'], d['Encrypted']) for d in disks]}, machine {facts.get('disk_bytes', 0) / GIB:.0f} GiB")
    has(seen.get("SubnetId") == subnet == facts.get("subnet"), "it is in the given subnet, not the controller's")
    has(sorted(g["GroupId"] for g in seen.get("SecurityGroups", [])) == sorted(groups) == sorted(facts.get("groups", [])),
        f"it has the {len(groups)} given security groups")
    has(seen.get("IamInstanceProfile", {}).get("Arn", "").rsplit("/", 1)[-1] == profile == facts.get("profile"),
        "it has the given instance profile, in EC2 and on the machine")
    has(seen.get("InstanceLifecycle") == "spot" and facts.get("lifecycle") == "spot",
        f"spot: EC2 {seen.get('InstanceLifecycle')}, machine {facts.get('lifecycle')}")
    has("/var/lib/nca-check/owner-script" in facts.get("files", []), "the given start script ran")
    have = fixture.tag_map(seen.get("Tags"))
    has(all(have.get(k) == v for k, v in owner_tags.items()), f"the instance has the tags {sorted(owner_tags)}")
    has(disks and all(all(fixture.tag_map(d.get("Tags")).get(k) == v for k, v in owner_tags.items()) for d in disks),
        "its disks have them too")
    if label == "template":
        has("/var/lib/nca-test-template" in facts.get("files", []), "the template's own start script ran too")
        has(seen.get("InstanceType") == "m7i.large", f"types won over the template's t3.small: {seen.get('InstanceType')}")
        has(disks and disks[0].get("Throughput") == 150, f"the template's 150 MB/s stands: {disks and disks[0].get('Throughput')}")
        has(facts.get("tags_in_metadata"), "the template's metadata option (tags on the machine) stands")


# -- part c: sentence 8 ------------------------------------------------------------------------

# As release.yml builds: on Ubuntu 22.04, stripped. The workers are older systems than the runner that
# built $NCA_BIN, and one is ARM, which the tool does not build.
BUILD = r"""
set -e
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq curl ca-certificates build-essential cmake pkg-config gcc-aarch64-linux-gnu libc6-dev-arm64-cross >/dev/null
channel=$(sed -n 's/^channel *= *"\(.*\)"/\1/p' /src/rust-toolchain.toml)
curl -fsSL https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain "$channel" >/dev/null 2>&1
. "$HOME/.cargo/env"
rustup target add aarch64-unknown-linux-gnu >/dev/null 2>&1
cp -r /src /build && cd /build/daemon
export CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc
export CC_aarch64_unknown_linux_gnu=aarch64-linux-gnu-gcc AR_aarch64_unknown_linux_gnu=aarch64-linux-gnu-ar
cargo build --release --locked --quiet
strip --strip-all -o /out/nca-x86_64 target/release/nca
rm -rf target/release
cargo build --release --locked --quiet --target aarch64-unknown-linux-gnu
aarch64-linux-gnu-strip --strip-all -o /out/nca-aarch64 target/aarch64-unknown-linux-gnu/release/nca
"""


def build_like_the_release(c) -> None:
    out = c.work / "release"
    out.mkdir(exist_ok=True)
    began = time.time()
    fixture.run_command(["docker", "run", "--rm", "--name", "vaws-build", "-v", f"{fixture.ROOT}:/src:ro", "-v", f"{out}:/out",
                         "ubuntu:22.04", "bash", "-c", BUILD], timeout=2400)
    c.server.binaries.update({arch: out / f"nca-{arch}" for arch in ("x86_64", "aarch64")})
    fixture.log(f"built for both processors as the release does, in {time.time() - began:.0f} s")


def part_c(c) -> None:
    from typing import get_args

    from nabedra_container_apps.aws import _System

    accepted = list(get_args(_System))
    newest = {n: max(v for v in accepted if v.startswith(n + ":")) for n in accepted if ":" not in n}

    def says(value: str) -> str:
        value = newest.get(value, value)
        return value.replace("amazon-linux", "amzn")

    c.controller(config=IDLE_ONE_MINUTE)
    image = c.helper_image()
    build_like_the_release(c)
    cases = [(v, ["m7i.large"], {"os": v}, says(v), "x86_64") for v in accepted]
    if PART == "c-diagnostic":
        cases = [case for case in cases if case[0].split(":")[0] in {"debian", "amazon-linux"}]
    else:
        # The ARM worker is in the first batch: what only it can show shows early.
        cases.insert(2, ("arm", ["t4g.medium"], {}, "ubuntu:24.04", "aarch64"))
    for first in range(0, len(cases), 3):
        batch = cases[first:first + 3]
        started = []
        for count, (label, types, settings, system, arch) in enumerate(batch, 1):
            began = time.time()
            c.cluster.deploy(MachineScale(min=count, max=4), helper(c, image, types=types, **settings))
            new = only_new(c, began)
            if not new:
                c.sentence("8", False, f"[{label}] no machine was started: {c.problem()}")
                break
            started.append((new[0], label, system, arch))
        c.wait(f"{len(started)} workers joined", 600, lambda: started and len(c.joined(len(started)) or []) == len(started))
        app = f"os{first}"
        c.cluster.deploy(c.app(app, replicas=len(batch)))
        c.wait("a pod on each", 240, lambda: len({p.machine_id for p in c.running(app)}) == len(started))
        used = {p.machine_id for p in c.running(app)}
        for name, label, system, arch in started:
            machine, facts = c.machine_of(name), c.facts(name) or {}
            c.sentence("8", machine is not None and machine.state == "active" and machine.id in used
                       and facts.get("os") == system and facts.get("arch") == arch,
                       f"[{label}] joined={machine is not None} runs a pod={bool(machine and machine.id in used)} "
                       f"os={facts.get('os')} (wanted {system}) arch={facts.get('arch')}")
        for count, (label, *_) in enumerate(batch, 1):
            if count > len(started):
                c.sentence("8", False, f"[{label}] not observed on a machine")
        remove(c, app)
        c.cluster.deploy(MachineScale(min=0, max=4))
        if not down_to(c, 0):
            c.end_workers()
    nothing_left(c)


# -- the negative control ----------------------------------------------------------------------


def part_control(c) -> None:
    c.controller(config=IDLE_ONE_MINUTE)
    began = time.time()
    c.cluster.deploy(MachineScale(min=1, max=4), c.app("fill", replicas=3))
    time.sleep(600)
    pods = c.pods("fill")
    c.sentence("control", pods and not any(p.ready for p in pods),
               f"{len(pods)} pods still wait after {time.time() - began:.0f} s: {sorted({p.message or '' for p in pods})}")
    c.sentence("control", not c.ec2.machines and len(c.ec2.samples) >= 50 and not c.workers(),
               f"nothing started: {len(c.ec2.machines)} instances in {len(c.ec2.samples)} looks, {len(c.workers())} workers")


PARTS = {
    "a": (part_a, ["pre", "1", "2", "3", "4", "5", "6", "9"], 78),
    "a-floor-diagnostic": (observe_floor, ["pre", "1"], 78),
    "b": (part_b, ["7"], 65),
    "b-diagnostic": (part_b, ["7"], 65),
    "c": (part_c, ["8", "9"], 78),
    "c-diagnostic": (part_c, ["8", "9"], 78),
    "control": (part_control, ["control"], 25),
}

body, sentences, minutes = PARTS[PART]
fixture.run("VAWS-001", sentences, body, minutes=minutes)
