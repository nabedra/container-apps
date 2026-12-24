"""VAWS-002, a refusal is told and costs nothing. EXPECTED.md says what counts.

    python3 -u run.py a|b|c|d|e|control|d-off

a: cases 1 and 2. b: cases 3 and 6. c: case 4. d: case 5. e: sentence 8. All of these: 10.
control: the handler of 1.2.5. d-off: case 5, sentence 7 with the controller switched off.
"""

import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
import fixture  # noqa: E402

from nabedra_container_apps import Job, MachineScale, aws  # noqa: E402

PART = sys.argv[1]
WINDOW = 25 * 60  # "exactly one capacity.failed event over 25 minutes"
END_BY_ITSELF = 10 * 60
OLD = "30f96d2e99776aecd117b145b9fe0b5f2ba536c8"  # release/1.2.5
REPOSITORY = "https://github.com/nabedra/container-apps"


def helper(c, *, types=("m7i.large",), **settings):
    if "start_script" not in settings:
        settings["start_script"] = c.start_script()
    return aws.Machines(list(types), image=c.image, tags=c.tags(), **settings)


def setup(c) -> None:
    c.controller()
    c.image = c.helper_image()
    c.webhook(["capacity.failed"])
    c.cluster.deploy(MachineScale(min=0, max=4))


def event_time(event: dict) -> float:
    stamp = event["timestamp"]
    return stamp / 1000 if isinstance(stamp, (int, float)) else fixture._epoch(stamp)


def failed_events(c, shortage: str) -> list[dict]:
    return [e for e in c.events("capacity.failed") if e["data"].get("shortage_id") == shortage]


def reason_of(c, app: str) -> list[str]:
    return [p.message or "" for p in c.pods(app) if not p.ready]


def all_ended(c, number: str, names: list[str]) -> None:
    """(7) Every one of these ended within 10 min of its start, by its own shutdown."""
    for name in names:
        launched = c.ec2.machines[name]["launched"]
        c.wait(f"{name} has ended", max(0, launched + END_BY_ITSELF + 60 - time.time()), lambda: c.ec2.ended_at(name), 10)
        ended = c.ec2.ended_at(name)
        code = c.describe(name).get("StateReason", {}).get("Code", "")
        took = (ended or time.time()) - launched
        for sentence in ("7", number):
            c.sentence(sentence, ended and took <= END_BY_ITSELF and code == "Client.InstanceInitiatedShutdown",
                       f"case {number}: {name} {'ended' if ended else 'still runs'} {took:.0f} s after its start ({code})")


def case(c, number: str, *, broken: dict, repaired: dict, pod: dict, names: list[str], limit: float,
         machines: bool = False) -> None:
    app = f"case{number}"
    fixture.log(f"---- case {number}")
    last = max((e["id"] for e in c.events("capacity.needed")), default=0)
    c.cluster.deploy(helper(c, **broken))
    began = time.time()
    c.cluster.deploy(c.app(app, **pod))
    needed = c.wait("capacity.needed", 300, lambda: [e for e in c.events("capacity.needed") if e["id"] > last], 3)
    if not needed:
        c.sentence(number, False, f"case {number}: no capacity.needed within 300 s")
        c.cluster.apps.remove(app)
        return
    first, shortage = event_time(needed[0]), needed[0]["data"]["shortage_id"]

    def told():
        problem, failed = c.problem(), failed_events(c, shortage)
        return problem and failed and any(problem in m for m in reason_of(c, app)) and (problem, failed)

    got = c.wait("the reason is in all three places", max(0, first + limit - time.time()) + 90, told, 3)
    took = time.time() - first
    failed = failed_events(c, shortage)
    text = failed[0]["data"]["message"] if failed else (c.problem() or "")
    fixture.log(f"case {number}: the message is: {text}")
    c.sentence(number, got and took <= limit,
               f"case {number}: the reason is on the pod, in the machine scale and in an event "
               f"{took:.0f} s after the first capacity.needed (limit {limit:.0f})" if got else
               f"case {number}: after {took:.0f} s: problem={c.problem()!r} events={len(failed)} pod={reason_of(c, app)}")
    c.sentence(number, text and c.problem() == text and any(text in m for m in reason_of(c, app)),
               f"case {number}: all three hold the same text")
    c.sentence(number, text and all(re.search(n, text, re.I) for n in names), f"case {number}: it names what to change: {text!r}")

    problems, pods = set(), set()
    while time.time() < min(first + WINDOW, c.deadline):
        problems.add(c.problem())
        pods.update(reason_of(c, app))
        time.sleep(30)
    failed = failed_events(c, shortage)
    delivered = [h for h in c.hooks("capacity.failed") if h["event"]["data"].get("shortage_id") == shortage]
    repeats = [e for e in c.events("capacity.needed") if e["data"].get("shortage_id") == shortage]
    c.sentence(number, time.time() >= first + WINDOW and len(failed) == 1 and len(delivered) == 1,
               f"case {number}: {len(failed)} capacity.failed event(s), {len(delivered)} at the webhook, "
               f"over {(time.time() - first) / 60:.0f} min with {len(repeats)} capacity.needed: "
               f"{[e['data']['message'] for e in failed][:3]}")
    c.sentence(number, problems == {text} and pods and all(text in m for m in pods),
               f"case {number}: the machine scale and the pod said it all the time: {sorted(map(str, problems))[:3]} {sorted(pods)[:3]}")

    started = c.ec2.since(began)
    if machines:
        c.sentence("7", started, f"case {number}: {len(started)} machine(s) were started and failed to join")
        all_ended(c, number, started)
        c.sentence("7", not c.workers(), f"case {number}: none of them joined")
        switched_off(c, number)
    else:
        c.sentence(number, not started, f"case {number}: no machine was started ({len(started)})")

    fixture.log(f"case {number}: repairing")
    repair = time.time()
    c.cluster.deploy(helper(c, **repaired))
    ran = c.wait("the pod runs", 1200, lambda: c.running(app))
    gone = ran and c.wait("the reason is gone", 60, lambda: c.problem() is None
                          and (not text or not any(text in (p.message or "") for p in c.pods(app))))
    c.sentence("9", ran and gone, f"case {number}: repaired, the pod runs={bool(ran)} after {time.time() - repair:.0f} s, "
               f"problem={c.problem()!r}")
    c.cluster.apps.remove(app)
    c.end_workers()


def switched_off(c, number: str) -> None:
    """(7) The next machine of this shortage ends by itself with the controller switched off."""
    moment = time.time()
    new = c.wait("the next machine of this shortage starts", 660, lambda: c.ec2.since(moment), 3)
    if not new:
        c.unseen("7", f"case {number}: no further machine started to watch with the controller off")
        return
    c.stop_controller()
    off = time.time()
    try:
        name = new[0]
        launched = c.ec2.machines[name]["launched"]
        c.wait(f"{name} ends by itself", launched + END_BY_ITSELF + 60 - time.time(), lambda: c.ec2.ended_at(name), 10)
        ended = c.ec2.ended_at(name)
        code = c.describe(name).get("StateReason", {}).get("Code", "")
        c.sentence("7", ended and ended - launched <= END_BY_ITSELF and code == "Client.InstanceInitiatedShutdown",
                   f"case {number}: with the controller off from {off - launched:.0f} s after its start, {name} ended "
                   f"after {(ended or time.time()) - launched:.0f} s ({code})")
    finally:
        c.start_controller()


def no_secrets(c) -> None:
    hits = c.secrets_seen()
    c.sentence("10", not hits, "no join token, API key or AWS key in a console, the log, the store, events, "
               f"API answers, run logs or webhooks: {hits[:10] or 'none'}")


def part_a(c) -> None:
    setup(c)
    pod = {"cpu": 1}
    case(c, "1", broken={"types": ["m7i.2xlarge"]}, repaired={}, pod=pod, limit=60,
         names=[r"RunInstances|not allowed|permission|policy"])
    big = {"cpu": 1, "memory": "12Gi"}
    case(c, "2", broken={}, repaired={"types": ["m7i.large", "m7i.xlarge"]}, pod=big, limit=60,
         names=[r"m7i\.large", r"memory|GiB?\b"])
    no_secrets(c)


def part_b(c) -> None:
    setup(c)
    pod = {"cpu": 1}
    case(c, "3", broken={"types": ["m7i.giant"]}, repaired={}, pod=pod, limit=60, names=[r"m7i\.giant"])
    case(c, "6", broken={"launch_template": "nca-no-such-template"}, repaired={}, pod=pod, limit=60,
         names=[r"nca-no-such-template"])
    no_secrets(c)


def part_c(c) -> None:
    setup(c)
    case(c, "4", broken={"start_script": c.start_script(extra="echo 'nca check: this script fails on purpose'; exit 1")},
         repaired={}, pod={"cpu": 1}, limit=720, machines=True, names=[r"start[ _-]?script"])
    no_secrets(c)


def case5_common(c) -> dict:
    # Such a machine can't reach this controller, so the program under test comes from the bucket.
    profile = fixture.WORKER_PROFILE.rsplit("/", 1)[-1]
    return {"start_script": c.start_script(s3=True), "role": profile}


def part_d(c) -> None:
    setup(c)
    common = case5_common(c)
    case(c, "5", broken={**common, "security_groups": [fixture.OTHER_GROUP]}, repaired=common, pod={"cpu": 1},
         limit=720, machines=True, names=[r"security[ _]?groups?|reach|7400|network"])
    no_secrets(c)


def part_d_off(c) -> None:
    """The remaining controller-off observation of (7), with its own fresh shortage."""
    setup(c)
    c.cluster.deploy(helper(c, **case5_common(c), security_groups=[fixture.OTHER_GROUP]))
    app = "case5-off"
    last = max((e["id"] for e in c.events("machine.joined")), default=0)
    began = time.time()
    c.cluster.deploy(c.app(app, cpu=1))
    new = c.wait("the machine of the fresh shortage starts", 660, lambda: c.ec2.since(began), 3)
    if not new:
        c.unseen("7", "case 5: no machine started to watch with the controller off")
        return

    name = new[0]
    launched = c.ec2.machines[name]["launched"]
    c.stop_controller()
    off = time.time()
    fixture.log(f"case 5: controller stopped at {off - launched:.0f} s after {name} started")
    try:
        # Check the group read from the EC2 poll, not merely the requested setting.
        groups = {g["GroupId"] for g in c.ec2.machines[name]["raw"].get("SecurityGroups", [])}
        inactive = fixture.root("systemctl", "is-active", "nca", check=False).strip()
        if len(new) != 1 or groups != {fixture.OTHER_GROUP} or inactive != "inactive" or c.ec2.ended_at(name) is not None:
            c.unseen("7", f"case 5: {len(new)} machine(s), isolated group={groups == {fixture.OTHER_GROUP}}, "
                     f"controller={inactive}, machine state={c.ec2.state(name)} at switch-off; "
                     "could not establish a live, isolated worker with the controller off")
            return

        c.wait(f"{name} terminates by itself", max(0, launched + END_BY_ITSELF + 60 - time.time()),
               lambda: c.ec2.state(name) == "terminated", 10)
        terminated = next((t for t, state in c.ec2.machines[name]["states"] if state == "terminated"), None)
        ended = c.ec2.ended_at(name)
        code = c.describe(name).get("StateReason", {}).get("Code", "")
        inactive = fixture.root("systemctl", "is-active", "nca", check=False).strip()
        if inactive != "inactive":
            c.unseen("7", f"case 5: controller state at the end was {inactive}")
            return
        shutdown_ok = (terminated and terminated - launched <= END_BY_ITSELF and ended and ended > off
                       and code == "Client.InstanceInitiatedShutdown")
        shutdown_result = (f"case 5: isolated group confirmed; controller inactive from {off - launched:.0f} s; "
                           f"{name} {c.ec2.state(name)} at {(terminated or time.time()) - launched:.0f} s after start ({code})")
        fixture.log(shutdown_result)
        if not shutdown_ok:
            c.sentence("7", False, shutdown_result)
    finally:
        c.start_controller()
        c.cluster.apps.remove(app)

    joined = [e for e in c.events("machine.joined") if e["id"] > last and e["data"].get("role") == "worker"]
    workers = c.workers()
    c.sentence("7", shutdown_ok and not joined and not workers,
               f"{shutdown_result}; {len(joined)} worker join event(s), "
               f"{len(workers)} worker(s) listed after controller restart")


def part_e(c) -> None:
    setup(c)
    # A machine that joins and then has less room than its type promises: nca keeps a config it finds.
    small = ("install -d -m 700 /etc/nca && "
             "echo '{\"reserve\":{\"memory_bytes\":6442450944}}' >/etc/nca/config.json")
    c.cluster.deploy(helper(c, start_script=c.start_script(before=small)))
    began = time.time()
    c.cluster.deploy(c.app("small", cpu=1, memory="5Gi"))
    joined = c.wait("the machine joins", 600, lambda: c.joined(1))
    if joined:
        room = joined[0].resources.allocatable.memory
        fixture.log(f"the worker has {room / 2**30:.1f} GiB for pods; the pod needs 5")
        if room >= 5 * 2**30:
            c.unseen("8", "the machine did not turn out too small: the check could not make the case")
    ran = False
    while time.time() < min(began + 35 * 60, c.deadline):
        ran = ran or bool(c.running("small"))
        time.sleep(30)
    started = c.ec2.since(began)
    needed = c.events("capacity.needed")
    c.sentence("8", time.time() >= began + 35 * 60 and joined and len(started) == 1 and not ran,
               f"{len(started)} machine(s) of types {[c.ec2.machines[n]['type'] for n in started]} started for the pod over "
               f"{(time.time() - began) / 60:.0f} min with {len(needed)} capacity.needed; the pod ran={ran}")
    fixture.log(f"the reason now: {c.problem()!r}; the pod: {reason_of(c, 'small')}")
    no_secrets(c)


def part_control(c) -> None:
    c.controller(allocatable_cpu=0.2)
    c.sentence("control", c.hop_limit() == 2, f"the old handler gets {c.hop_limit()} hops to the metadata service")
    old = c.work / "old"
    old.mkdir(exist_ok=True)
    fixture.run_command(["git", "-C", fixture.ROOT, "fetch", "-q", "--depth", "1", REPOSITORY, OLD])
    fixture.run_command(["bash", "-c", f"git -C '{fixture.ROOT}' archive {OLD} aws-handler sdk/python | tar x -C '{old}'"])
    patch = Path(__file__).with_name("old-handler.patch")
    fixture.run_command(["patch", "-p1", "-d", old, "-i", patch])
    image = c.helper_image(context=old, name="nca-aws-old")

    images = fixture.awsc("ec2", "describe-images", "--owners", "099720109477", "--filters",
                          "Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*")["Images"]
    # What the launch template of an owner did for the old handler: a system with Docker. And nca.
    prelude = c.start_script(before="export DEBIAN_FRONTEND=noninteractive; apt-get update -qq && "
                                    "apt-get install -y -qq docker.io >/dev/null", report=False)
    job = Job("aws", image=image, on=["capacity.needed", "machine.idle"], infrastructure=True, reserved_cpu=0.1,
              reserved_memory="128Mi", timeout="15m",
              env={"AWS_DEFAULT_REGION": fixture.REGION, "INSTANCE_TYPES": "m7i.large", "SUBNETS": c.subnet,
                   "CHECK_TAGS": json.dumps(c.tags()), "CHECK_GROUP": fixture.GROUP,
                   "CHECK_IMAGE": max(images, key=lambda i: i["CreationDate"])["ImageId"], "CHECK_PRELUDE": prelude})
    c.cluster.deploy(MachineScale(min=0, max=2), job)
    began = time.time()
    c.cluster.deploy(c.app("control", cpu=0.25, disk="80Gi"))
    joined_at = []

    def two():
        if not joined_at and c.joined(1):
            joined_at.append(time.time())
        return len(c.ec2.since(began)) >= 2 and c.ec2.since(began)

    started = c.wait("a second machine for the same pod", 1500, two, 5) or c.ec2.since(began)
    after_join = bool(joined_at) and len(started) >= 2 and c.ec2.machines[started[1]]["launched"] >= joined_at[0] - 30
    c.sentence("control", len(started) >= 2 and after_join and not c.running("control"),
               f"the handler of 1.2.5 started {len(started)} machines for the pod of 80 GiB, the second after the first "
               f"had joined={after_join}; the pod runs={bool(c.running('control'))}")
    c.cluster.apps.remove("control")


PARTS = {
    "a": (part_a, ["1", "2", "9", "10"], 80),
    "b": (part_b, ["3", "6", "9", "10"], 80),
    "c": (part_c, ["4", "7", "9", "10"], 78),
    "d": (part_d, ["5", "7", "9", "10"], 78),
    "d-off": (part_d_off, ["7"], 33),
    "e": (part_e, ["8", "10"], 55),
    "control": (part_control, ["control"], 45),
}

body, sentences, minutes = PARTS[PART]
fixture.run("VAWS-002", sentences, body, minutes=minutes)
