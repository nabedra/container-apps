"""VAWS-005 on real AWS. EXPECTED.md says how each sentence is observed. Run by aws.sh on the test
machine, which the shared fixture makes a controller."""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared-disks"))

from lib import *  # noqa: E402,F403
import fixture  # noqa: E402
from nabedra_container_apps import Cluster, Job, MachineScale, Secret, Volume, Webhook, aws, errors, webhook  # noqa: E402

TYPE = "t3.medium"
IMAGE = ""  # the helper's image of this commit
ROOT = HERE.parents[5]
CUT_PORT, CUT_SECONDS = 8098, 300  # 8099 and 9443 are the fixture's
ONE_WORKER = 1.2  # CPUs: a t3.medium has 2, so each replica takes a worker of its own
INSTALL_DOCKER = ("apt-get -o DPkg::Lock::Timeout=300 update -qq && "
                  "DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=300 install -y -qq docker.io >/dev/null")
REFUSAL = "vaws5: no machine of that kind here; remove the label vaws5=refused from the app"
HOOKED = ("machine.joined", "machine.left", "capacity.failed")
FROM_AWS_ROLE = ("AWS_REGION", "AWS_DEFAULT_REGION", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
                 "AWS_SESSION_TOKEN", "NCA_INSTANCE_ID")
# Names only: the values of the keys never leave the container.
PRINT_NAMES = r'''
import os, re
found = sorted(k for k, val in os.environ.items() if k.startswith("AWS_") or k == "NCA_INSTANCE_ID"
               or re.search(r"ASIA[A-Z0-9]{16}|\bi-[0-9a-f]{17}\b|[a-z]{2}-[a-z]+-[0-9]\b", val))
print("vaws5 env: [%s] of %d variables" % (",".join(found), len(os.environ)), flush=True)
'''

v = Verdicts({
    "1": ["machine.joined exactly once for each machine that came", "machine.left exactly once for each that went",
          "capacity.failed exactly once for the refusal", "every delivery is signed"],
    "2": ["the custom job finds region and keys in its environment", "it starts a machine that joins",
          "a persistent volume works on that machine", "it ends the machine"],
    "3": ["a second handler for capacity.needed is refused by name", "a second handler for volume.* is refused by name"],
    "4": ["the reason is on the waiting pod", "in machine_scale.get().problem", "in exactly one capacity.failed event"],
    "5": ["the ended worker is removed within 5 minutes", "its pods run elsewhere", "a new machine takes its place"],
    "6": ["the cluster lost the cut-off worker", "it is not removed", "it is back, on the same instance"],
    "7": ["a job without aws_role finds none", "an infrastructure job without aws_role finds none",
          "aws_role on a job that isn't infrastructure is refused"],
    "control": ["without machine.lost, (5) fails: the ended worker stays"],
})

CUT = {"address": None, "served": 0.0}


class Cut(BaseHTTPRequestHandler):
    """Tells one worker, once, to drop its own traffic. It asks every 5 seconds."""

    def do_GET(self):
        body = b""
        if self.client_address[0] == CUT["address"] and not CUT["served"]:
            body = str(CUT_SECONDS).encode()
            CUT["served"] = time.monotonic()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def handler_image(check: "fixture.Check") -> str:
    work = check.work / "custom-handler"
    shutil.copytree(ROOT / "sdk/python", work / "sdk", ignore=shutil.ignore_patterns(".venv", "__pycache__", "tests"))
    shutil.copy(HERE / "handler.py", work / "handler.py")
    (work / "Dockerfile").write_text(
        "FROM public.ecr.aws/docker/library/python:3.13-slim\n"
        "COPY sdk /tmp/sdk\n"
        "RUN pip install --no-cache-dir boto3 /tmp/sdk && rm -rf /tmp/sdk\n"
        "COPY handler.py /app/handler.py\n"
        'ENTRYPOINT ["python", "-u", "/app/handler.py"]\n')
    return check.helper_image(context=work, dockerfile="Dockerfile", name="vaws5-handler")


def cut_agent(controller_address: str) -> str:
    """Shell lines for the start script: a helper on the worker that cuts it off when told."""
    return f"""cat >/usr/local/sbin/vaws-cut <<'VAWS_CUT'
#!/bin/sh
while sleep 5; do
  s=$(curl -fs -m 3 http://{controller_address}:{CUT_PORT}/cut) || continue
  case $s in ''|*[!0-9]*) continue ;; esac
  iptables -I INPUT 1 ! -i lo -j DROP
  iptables -I OUTPUT 1 ! -o lo -j DROP
  iptables -I FORWARD 1 ! -i lo -j DROP
  sleep "$s"
  iptables -D INPUT ! -i lo -j DROP
  iptables -D OUTPUT ! -o lo -j DROP
  iptables -D FORWARD ! -i lo -j DROP
done
VAWS_CUT
chmod 755 /usr/local/sbin/vaws-cut
systemd-run --quiet --unit=vaws-cut /usr/local/sbin/vaws-cut || true"""


def raw_deploy(cluster: Cluster, kind: str, spec: dict) -> None:
    """A deploy as the API takes it, past what the SDK would refuse or cannot say."""
    cluster._transport.request("POST", "/v3/deploy", {
        "resources": [{"kind": kind, "spec": spec}], "refresh_images": False, "dry_run": False, "adopt": []},
        write="repeatable")


def lines_of(cluster: Cluster, job: str, mark: str) -> list[str]:
    """The lines with ``mark`` in the logs of the job's finished runs, newest run first."""
    found = []
    for r in cluster.jobs.runs.list(job, limit=20):
        if r.state in ("succeeded", "failed"):
            try:
                with cluster.jobs.runs.logs(r.id) as stream:
                    found += [line.message for line in stream if mark in line.message]
            except errors.ContainerAppsError as error:
                log(f"  no log of a run of {job}: {error}")
    return found


def tagged_instances() -> list[dict]:
    found = awscli("ec2", "describe-instances", "--filters", f"Name=tag:nca-run,Values={MARK}",
                   "Name=tag-key,Values=vaws-shortage")
    return [i for r in found["Reservations"] for i in r["Instances"]]


def custom_part(cluster: Cluster, image: str, start: str, *, only_disk: bool = False) -> None:
    custom = Job("my-machines", image=image, on=["capacity.needed", "machine.idle"], infrastructure=True, aws_role=True,
                 env={"VAWS_TAGS": json.dumps(TAGS), "VAWS_START": start, "VAWS_REFUSAL": REFUSAL},
                 reserved_cpu=0.1, max_cpu=1, reserved_memory="128Mi", max_memory="256Mi", timeout="10m")
    cluster.deploy(MachineScale(min=0, max=2), custom, aws.Volumes(tags=TAGS, image=IMAGE))

    machine = None
    with v.step("2"):
        began = time.monotonic()
        cluster.deploy(test_app("vaws-db", {"/data": Volume("data", type="persistent", size="1Gi", retain=False)},
                                requires={"vaws5": "custom"}))
        machine = wait("a machine of the custom job has joined",
                       lambda: next((m for m in workers(cluster) if m.labels.get("vaws5") == "custom"), None), 900)
        said = wait("the job said what it found", lambda: lines_of(cluster, "my-machines", "environment has"), 180)[-1]
        names = said.split("environment has", 1)[1].strip().split(",")
        v.part("2", "the custom job finds region and keys in its environment", set(names) >= set(FROM_AWS_ROLE), said)
        started = [i for i in tagged_instances() if i["InstanceId"] == machine.instance_id]
        v.part("2", "it starts a machine that joins", bool(started),
               f"the {machine.instance_type} it started joined {took(began)} after the deploy")
        wait("the app is ready on it", lambda: ready_on(cluster, "vaws-db", {machine.id}), 600)
        wrote = answer_of("vaws-db", "POST", "/write?dir=/data&name=f&mib=16")["sha256"]
        read = answer_of("vaws-db")["dirs"]["/data"]
        disk = disk_of(cluster, "vaws-db")
        v.part("2", "a persistent volume works on that machine",
               read["files"].get("f") == wrote and attached_to(volume(disk)) == [machine.instance_id],
               f"16 MiB written and read back ({read['type']}), the disk is attached to that instance in EC2")

    if not only_disk:
        with v.step("7"):
            if machine is None:
                raise RuntimeError("no custom worker for the ordinary job")
            cluster.deploy(Job("vaws-env", image=PYTHON_IMAGE, command=["python3", "-c", PRINT_NAMES],
                               requires={"vaws5": "custom"}))
            done = cluster.jobs.runs.wait(cluster.jobs.run("vaws-env").id, timeout="5m")
            said = wait("the job's log", lambda: lines_of(cluster, "vaws-env", "vaws5 env:"), 120)[0]
            v.part("7", "a job without aws_role finds none", done.state == "succeeded" and "[]" in said, said)
            spec = Job("vaws-plain-role", image=PYTHON_IMAGE, command=["true"]).to_dict()
            spec["aws_role"] = True
            try:
                raw_deploy(cluster, "job", spec)
                v.part("7", "aws_role on a job that isn't infrastructure is refused", False, "the cluster accepted it")
            except errors.ContainerAppsError as error:
                exists = any(j.id == "vaws-plain-role" for j in cluster.jobs.list())
                v.part("7", "aws_role on a job that isn't infrastructure is refused", "aws_role" in str(error) and not exists,
                       f"{type(error).__name__}: {error}"[:300])

        with v.step("3"):
            before = sorted(j.id for j in cluster.jobs.list())
            for part, job, holder in (
                ("a second handler for capacity.needed is refused by name",
                 Job("other-machines", image=image, on=["capacity.needed"], infrastructure=True), "my-machines"),
                ("a second handler for volume.* is refused by name", aws.Volumes(id="other-volumes", image=IMAGE), "aws-volumes"),
            ):
                try:
                    cluster.deploy(job)
                    v.part("3", part, False, "the cluster accepted it")
                except errors.ContainerAppsError as error:
                    same = sorted(j.id for j in cluster.jobs.list()) == before
                    v.part("3", part, holder in str(error) and same, f"{type(error).__name__}: {error}"[:300])

        with v.step("4"):
            cluster.deploy(test_app("vaws-refused", {}, requires={"vaws5": "refused"}))
            began = time.monotonic()
            told = wait("the pod shows the reason",
                        lambda: next((p.message for p in pods(cluster, "vaws-refused") if p.message and REFUSAL in p.message), None), 240)
            v.part("4", "the reason is on the waiting pod", True, f"after {took(began)}: {told!r}")
            problem = wait("the machine scale shows it", lambda: cluster.machine_scale.get().problem, 60, every=5)
            v.part("4", "in machine_scale.get().problem", REFUSAL in problem, repr(problem))
            wait("the event is there", lambda: any(e["data"].get("message") == REFUSAL for e in events(cluster, "capacity.failed")), 60, every=5)
            time.sleep(90)
            failed = events(cluster, "capacity.failed")
            v.part("4", "in exactly one capacity.failed event", len(failed) == 1 and failed[0]["data"].get("message") == REFUSAL,
                   f"{len(failed)} event(s) 90 s later, the job having said it twice")
        with v.step():
            cluster.apps.remove("vaws-refused")

    with v.step("2"):
        if machine is None:
            raise RuntimeError("no machine of the custom job to end")
        cluster.apps.remove("vaws-db")
        began = time.monotonic()
        # idle_after is 60 s here.
        wait("the custom job ends the idle machine",
             lambda: instance(machine.instance_id)["State"]["Name"] in ("shutting-down", "terminated")
             and all(m.id != machine.id for m in cluster.machines.list()), 600)
        v.part("2", "it ends the machine", True, f"instance ended and machine removed {took(began)} after its app was removed")


def helper_part(cluster: Cluster, start: str) -> None:
    helper = aws.Machines(TYPE, start_script=start, tags=TAGS, image=IMAGE)
    wait("the runs of the custom job have ended",
         lambda: not [r for r in cluster.jobs.runs.list("my-machines") if r.state in ("pending", "running")], 600)
    cluster.jobs.remove("my-machines")
    for m in workers(cluster, None):  # only if the custom part stopped half way
        if m.labels.get("vaws5") == "custom":
            terminate(m.instance_id)
            cluster.machines.remove(m.id, force=True)
    watch = Job("vaws-watch", image=PYTHON_IMAGE, command=["python3", "-c", PRINT_NAMES], on=["machine.lost"],
                infrastructure=True, reserved_cpu=0.1, reserved_memory="64Mi")
    cluster.deploy(MachineScale(min=2, max=2), helper, watch)
    two = wait("two workers are active", lambda: workers(cluster) if len(workers(cluster)) == 2 else None, 900)
    cluster.deploy(test_app("vaws-spread", {}, scale=2, cpu=ONE_WORKER))
    wait("both replicas are ready", lambda: len([p for p in pods(cluster, "vaws-spread") if p.ready]) == 2, 600)
    hosting = {p.machine_id for p in pods(cluster, "vaws-spread")}
    if hosting != {m.id for m in two}:
        raise RuntimeError("the two replicas are not on the two workers, one each")
    w1, w2 = sorted(two, key=lambda m: m.id)

    # (6) w1 is only cut off.
    with v.step("6"):
        ids_before = {m.id for m in cluster.machines.list()}
        CUT["address"] = instance(w1.instance_id)["PrivateIpAddress"]
        need("the worker has taken its order", lambda: CUT["served"], 120, every=2)
        cut_at = CUT["served"]
        missing, states = 0, set()

        def look() -> bool:
            nonlocal missing
            found = next((m for m in cluster.machines.list() if m.id == w1.id), None)
            missing += found is None
            states.add(found.state if found else "gone")
            return time.monotonic() - cut_at > CUT_SECONDS + 30 and found is not None and found.state == "active"

        try:
            wait("the worker is back", look, CUT_SECONDS + 240)
            back = True
        except Missed:
            back = False
        lost = [e for e in events(cluster, "machine.lost") if e["data"].get("machine_id") == w1.id]
        v.part("6", "the cluster lost the cut-off worker", bool(lost) and "unreachable" in states,
               f"cut for {CUT_SECONDS} s; machine.lost {len(lost)} time(s), states seen {sorted(states)}")
        asked = [r for r in cluster.jobs.runs.list("aws-machines") if lost and r.event_id == lost[0]["id"] and r.state == "succeeded"]
        v.note("6", f"runs of aws-machines for that event: {[r.state for r in asked]}")
        v.part("6", "it is not removed", missing == 0 and w1.id in ids_before and bool(asked),
               f"listed at every look; the helper ran for the loss: {[r.state for r in asked]}")
        state = instance(w1.instance_id)["State"]["Name"]
        v.part("6", "it is back, on the same instance", back and state == "running",
               f"{'active again' if back else 'not active again'}, instance {state}")

    # (5) w2 is ended in EC2. Both workers are full and the cluster is at its maximum.
    with v.step("5"):
        need("both replicas are ready", lambda: len([p for p in pods(cluster, "vaws-spread") if p.ready]) == 2, 600)
        theirs = [p.id for p in pods(cluster, "vaws-spread") if p.machine_id == w2.id]
        known = {m.id for m in workers(cluster, None)}
        began = time.monotonic()
        terminate(w2.instance_id)
        wait("the ended worker is removed", lambda: all(m.id != w2.id for m in cluster.machines.list()), 300)
        v.part("5", "the ended worker is removed within 5 minutes", True, f"removed {took(began)} after its instance was ended")
        new = wait("a new worker takes its place",
                   lambda: next((m for m in workers(cluster) if m.id not in known), None), 600)
        scale = cluster.machine_scale.get()
        v.part("5", "a new machine takes its place", len(theirs) == 1 and scale.workers == scale.max == 2,
               f"a new {new.instance_type} active {took(began)} after the end; {scale.workers} workers, max {scale.max}")
        running = wait("its pod runs elsewhere",
                       lambda: (r := [p for p in pods(cluster, "vaws-spread") if p.ready]) and len(r) == 2
                       and all(p.machine_id != w2.id for p in r) and r, 420)
        v.part("5", "its pods run elsewhere", new.id in {p.machine_id for p in running},
               f"both replicas ready {took(began)} after the end, one on the new machine")

    with v.step("7"):
        said = wait("the log of the watching job", lambda: lines_of(cluster, "vaws-watch", "vaws5 env:"), 300)[0]
        v.part("7", "an infrastructure job without aws_role finds none", "[]" in said, said)

    with v.step("control"):
        two = need("two workers are active", lambda: workers(cluster) if len(workers(cluster)) == 2 else None, 600)
        spec = helper.to_dict()
        spec["on"] = [e for e in spec["on"] if e != "machine.lost"]
        raw_deploy(cluster, "job", spec)
        if "machine.lost" in cluster.jobs.get("aws-machines").on:
            raise RuntimeError("the control still listens to machine.lost")
        time.sleep(30)
        gone = two[0]
        terminate(gone.instance_id)
        began = time.monotonic()
        removed = 0.0
        while time.monotonic() - began < 360 and not removed:
            try:
                if all(m.id != gone.id for m in cluster.machines.list()):
                    removed = time.monotonic() - began
            except errors.ContainerAppsError as error:
                log(f"  {error}")
            time.sleep(10)
        lost = any(e["data"].get("machine_id") == gone.id for e in events(cluster, "machine.lost"))
        v.part("control", "without machine.lost, (5) fails: the ended worker stays", not removed and lost,
               f"still listed {took(began)} after its instance was ended, machine.lost emitted: {lost}"
               if not removed else f"removed after {removed:.0f} s without the helper")


def hooked(check: "fixture.Check", secret: str) -> list[tuple[int | None, str | None, bool]]:
    """(event ID, type, signed) of every delivery to the check's webhook."""
    with fixture._lock:
        got = [h for h in check.server.hooks if h["path"] == "/hook/vaws5"]
    found = []
    for h in got:
        try:
            event = webhook.verify(h["body"], h["headers"], secret=secret, max_skew="3h")
            found.append((event.id, event.type, True))
        except errors.ContainerAppsError:
            log("  a delivery did not verify")
            found.append((None, None, False))
    return found


def body(check: "fixture.Check") -> None:
    global IMAGE
    check.controller(config={"idle_after": {"secs": 60, "nanos": 0}})
    cluster = use(check)
    threading.Thread(target=ThreadingHTTPServer(("0.0.0.0", CUT_PORT), Cut).serve_forever, daemon=True).start()
    secret = secrets.token_hex(32)
    cluster.secrets.set("vaws-hook", secret)
    start = last_event(cluster)  # the webhook is owed what comes after this
    cluster.deploy(Webhook("vaws-hook", url=f"https://{check.ip}:{fixture.HOOK_PORT}/hook/vaws5", events=list(HOOKED),
                           secret=Secret("vaws-hook")))
    IMAGE = check.helper_image()
    try:
        with v.step():
            custom_part(cluster, handler_image(check), check.start_script(before=INSTALL_DOCKER))
        with v.step():
            helper_part(cluster, check.start_script(extra=cut_agent(check.ip)))
        with v.step("1"):
            upto = last_event(cluster)
            owed = {kind: sorted(e["id"] for e in events(cluster, kind) if start < e["id"] <= upto) for kind in HOOKED}
            time.sleep(60)  # a delivery that failed is tried again within this
            got_all = [d for d in hooked(check, secret) if d[0] is None or d[0] <= upto]
            for part, kind in (("machine.joined exactly once for each machine that came", "machine.joined"),
                               ("machine.left exactly once for each that went", "machine.left"),
                               ("capacity.failed exactly once for the refusal", "capacity.failed")):
                want, got = owed[kind], sorted(d[0] for d in got_all if d[1] == kind)
                v.part("1", part, bool(want) and got == want,
                       f"{len(want)} event(s), {len(got)} deliveries of {len(set(got))} different event ID(s)")
            v.part("1", "every delivery is signed", bool(got_all) and all(d[2] for d in got_all),
                   f"{sum(d[2] for d in got_all)} of {len(got_all)} verify with the secret")
    finally:
        v.report(check)


def disk_body(check: "fixture.Check") -> None:
    global IMAGE
    try:
        check.controller(config={"idle_after": {"secs": 60, "nanos": 0}})
        cluster = use(check)
        IMAGE = check.helper_image()
        with v.step("2"):
            custom_part(cluster, handler_image(check), check.start_script(before=INSTALL_DOCKER), only_disk=True)
    finally:
        v.report(check)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=["2"], help="run only the custom worker and persistent disk criterion")
    args = parser.parse_args()
    if args.only:
        for number in v.parts:
            if number != args.only:
                log(f"NOT SELECTED VAWS-005 ({number})")
        v = Verdicts({args.only: list(v.parts[args.only])})
        fixture.run("VAWS-005", list(v.parts), disk_body, minutes=90)
    else:
        fixture.run("VAWS-005", list(v.parts), body, minutes=90)
