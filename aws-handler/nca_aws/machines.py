"""``nca-aws machines``: EC2 instances as workers of the cluster.

- ``capacity.needed``: starts machines, or says why it can't.
- ``machine.idle``: drains a machine it started, ends its instance and removes it.
- ``machine.lost``: removes a machine whose instance AWS has ended.

A run doesn't wait for its machines to join. The next request looks at how the earlier ones ended and
says why, with the words of the machine itself.
"""

from __future__ import annotations

import re
import secrets
import time
from datetime import timedelta
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

from nabedra_container_apps import Cluster, Event
from nabedra_container_apps import errors as nca
from nabedra_container_apps.status import Machine

from . import userdata
from .aws import Aws, log, tag_list
from .capacity import Disk, MachineType, Need, choose, describe_types, machines_for
from .fleet import COMING, Fleet, Instance, is_ours
from .launch import POLICY, Launcher
from .refusals import Later, Refused, code_of, explain
from .settings import MachineSettings, SettingError

EVENTS = ("capacity.needed", "machine.idle", "machine.lost")
LABELS = {"nca-launched-by": "aws-handler"}
# The cluster asks again every 10 minutes. The invite of a machine that died has to be over by then,
# or it would still count as one that is joining.
INVITE = "570s"
# How long the same settings aren't tried again after a machine didn't join. Changed settings are
# tried at once.
PAUSE = timedelta(minutes=30)

# Even an owner's script can write to the console. Only relay known markers, never command output.
_STEPS = (r"running start_script|installing Docker(?: and network tools)?|installing the NFS client|installing sandbox tools|"
          r"starting Docker|joining the cluster|starting the system")
_FAILED = re.compile(rf"nca-aws: failed: (start_script ended with exit code [0-9]{{1,3}}|"
                     r"no apt-get or dnf; include Docker, nft, ip, curl, bridge filtering and WireGuard in the image|"
                     r"the kernel needs bridge filtering and WireGuard support|"
                     rf"(?:{_STEPS}) took longer than 8 minutes)\b")
_STEP = re.compile(rf"nca-aws: ({_STEPS})\b")
_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def run(event: Event, cluster: Cluster, environment: dict[str, str]) -> None:
    private = environment.get("NCA_AWS_PRIVATE", "").strip().lower() == "true"
    if event.type == "capacity.needed":
        shortage = str(event.data["shortage_id"])
        try:
            settings = MachineSettings.read(environment)
            _Capacity(event, cluster, Aws(), settings).run()
        except (Refused, SettingError) as refusal:
            _tell(event, cluster, shortage, str(refusal))
    elif event.type == "machine.idle":
        if private and not LABELS.items() <= (event.data.get("labels") or {}).items():
            log(f"event {event.id}: keeping a worker outside the private autoscaling pool")
            return
        _idle(event, cluster, private)
    elif event.type == "machine.lost":
        _lost(event, cluster, private)


def _tell(event: Event, cluster: Cluster, shortage: str, message: str) -> None:
    log(f"event {event.id}: {message}")
    try:
        cluster.machines.failed(shortage, message[:1000])
    except nca.NotFoundError:
        log(f"event {event.id}: the shortage {shortage} is over")


class _Capacity:
    def __init__(self, event: Event, cluster: Cluster, aws: Aws, settings: MachineSettings) -> None:
        self.event = event
        self.data = event.data
        self.cluster = cluster
        self.aws = aws
        self.settings = settings
        self.shortage = str(event.data["shortage_id"])
        self.floor = event.data.get("reason") == "min"
        self.sandbox = event.data.get("sandbox", False)
        if not isinstance(self.sandbox, bool):
            raise Refused("capacity.needed: invalid sandbox flag")
        self.pod = Need.of(event.data.get("largest_pod"))
        self.requested = Need.of(event.data.get("requested"))
        self.types: list[MachineType] = []
        self.eligible: set[str] | None = None
        if "eligible_zones" in self.data:
            zones = self.data["eligible_zones"]
            if not isinstance(zones, list) or not all(isinstance(z, str) and z for z in zones):
                raise Refused("capacity.needed: invalid eligible_zones")
            self.eligible = set(zones)

    def run(self) -> None:
        try:
            fleet = Fleet(self.aws, self.event.cluster_id, self.cluster.machines.list())
        except (ClientError, BotoCoreError) as error:
            raise explain(error, POLICY) from None
        if any(i.tags.get("nca-event") == str(self.event.id) for i in fleet.instances):
            log(f"event {self.event.id}: an earlier run of it already started machines")
            return
        self._end_strays(fleet)
        problem = self._died(fleet)
        if problem is not None:
            raise Refused(problem)

        missing = {k: v for k, v in (self.data.get("requires") or {}).items() if LABELS.get(k) != v}
        if missing:
            labels = ", ".join(f"{k}={v}" for k, v in sorted(missing.items()))
            raise Refused(f"the app asks for machines with the label {labels}, and aws.Machines gives its machines none; "
                          f"add such a machine yourself, or take the label out of requires")

        launcher = Launcher(self.aws, self.settings, self.event.cluster_id)
        self.types = describe_types(self.aws, self.settings.types, fleet, POLICY, sandbox=self.sandbox)
        runnable = launcher.runnable(self.types)
        image = launcher.image_for(runnable[0])
        disk = Disk(launcher.fixed_disk(image), image.root_gib, fleet.disk_share)
        # Machines that are in the cluster now and weren't when it asked.
        late = max(0, len(fleet.workers) - int(self.data.get("machines", len(fleet.workers))))
        if self.floor:
            candidates = runnable
        else:
            unfit = self._unfit(fleet, late)
            candidates = choose(runnable, self.pod, list(self.data.get("architectures") or []), disk, unfit)
        count = self._count(fleet, candidates[0], disk, late)
        if count <= 0:
            return
        places = launcher.places(self.data.get("required_zone"), self.data.get("preferred_zone"), self.eligible)
        single_use = self.settings.private or self.eligible is not None

        def user_data() -> bytes:
            # Composed once without a token, so that a script that is too long costs no invite.
            template = launcher.template_user_data()
            userdata.compose(secrets.token_urlsafe(2400), self.settings.start_script, template)
            try:
                invite = self.cluster.machines.invite(max_uses=1 if single_use else count, labels=LABELS, expires_in=INVITE)
            except nca.ConflictError as error:
                if single_use:
                    raise Refused(f"worker invitation refused: {error.message}") from None
                raise
            if single_use and not invite.bootstrap:
                raise Refused("the cluster did not return a worker bootstrap for this invitation")
            return userdata.compose(invite.bootstrap or "", self.settings.start_script, template)

        tags = {"nca-cluster": self.event.cluster_id, "nca-event": str(self.event.id), "nca-shortage": self.shortage,
                "nca-reason": "min" if self.floor else "pending", "nca-settings": self.settings.fingerprint}
        if single_use:
            # Each worker gets its own bootstrap. A retry in another subnet reuses the
            # same invitation until EC2 has accepted the request for this worker.
            size = disk.size(self.pod, self.requested, count)
            for worker in range(count):
                launcher.start(candidates, places, 1, lambda _: size, str(self.event.id), tags, user_data, slot=worker)
            return
        launcher.start(candidates, places, count, lambda each: disk.size(self.pod, self.requested, each),
                       str(self.event.id), tags, user_data)

    # ── how many ───────────────────────────────────────────────────────────────────────────

    def _count(self, fleet: Fleet, itype: MachineType, disk: Disk, late: int) -> int:
        """How many machines to start.

        The numbers of the event are of the moment when the cluster wrote it. Since then machines
        may have joined (``late``) and earlier runs may have started some (``coming``). ``joining``
        of the event counts uses of invites, so it has some of them already, and machines that
        somebody else is adding.
        """
        joining = int(self.data.get("joining") or 0)
        coming = fleet.coming
        # On their way or arrived, and not in the numbers of the event.
        unseen = max(0, len(coming) + late - joining)
        if self.floor:
            count = int(self.data.get("needed") or 0) - unseen
        else:
            required = self.data.get("required_zone") if self.eligible is not None or self.settings.private else None
            helps = [i for i in coming if (i.shortage == self.shortage or i.for_floor)
                     and (not required or i.zone == required) and self._fits(i, itype, disk)]
            # The invite of a machine that died still counts as joining until it ends.
            dead = sum(1 for i in fleet.instances if i.died and fleet.age(i) < timedelta(seconds=570))
            others = max(0, joining - len(coming) - late - dead)
            # A worker joining in another zone consumes room but cannot fill this shortage.
            arrived = late + others
            if self.sandbox:
                # All invites consume room, but an untyped invite or a late app worker cannot
                # cover sandbox demand. A worker may join before its signed runtime is ready.
                arrived = min(late, sum(i.machine is not None and i.machine.sandboxes == "ready"
                                        and (not required or i.zone == required) and i.launched >= self.event.timestamp
                                        for i in fleet.instances))
                helps.extend(i for i in fleet.instances if self._preparing(fleet, i)
                             and (not required or i.zone == required) and self._fits(i, itype, disk))
            elif required:
                arrived = min(late, sum(i.machine is not None and i.zone == required and i.launched >= self.event.timestamp
                                        for i in fleet.instances))
            count = machines_for(self.requested, itype, disk) - len(helps) - arrived
        room = [int(self.data["room"]) - unseen] if self.data.get("room") is not None else []
        try:
            scale = self.cluster.machine_scale.get()
            if scale.zones:
                # Health can change between the event and this run. Both snapshots
                # must permit the launch, including a retry after a leader change.
                healthy = set(scale.zones).difference(scale.impaired_zones)
                self.eligible = healthy if self.eligible is None else self.eligible.intersection(healthy)
            elif self.eligible is not None:
                raise Refused("capacity.needed: the requested zone policy is no longer active")
            if self.settings.private or self.eligible is not None:
                room.append(scale.max - max(scale.workers, len(fleet.workers)) - max(scale.joining, len(coming)))
            else:
                room.append(scale.max - len(fleet.workers) - len(coming))
            if self.floor:
                # A worker can become ready without changing the event's machine count.
                # Unregistered launches and unspent invites can describe the same workers.
                count = min(count, scale.min - fleet.floor_workers - max(len(coming), scale.joining))
        except nca.NotFoundError:
            if self.settings.private or self.eligible is not None:
                raise Refused("no current MachineScale to verify the worker limit")
        allowed = min([count, *room])
        if allowed <= 0:
            log(f"event {self.event.id}: nothing to start: {count} machines wanted, {len(coming)} on their way, "
                f"room for {min(room) if room else 'any number'}")
        return allowed

    def _fits(self, instance: Instance, itype: MachineType, disk: Disk) -> bool:
        """Whether a machine on its way can hold the largest waiting pod."""
        if self.sandbox and not instance.nested_virtualization:
            return False
        size = instance.tags.get("nca-disk", "")
        if size.isdecimal() and disk.offers(int(size)) < self.pod.disk:
            return False
        if instance.type == itype.name:
            return True
        listed = [t for t in self.types if t.name == instance.type]
        return not listed or listed[0].holds(self.pod)

    def _preparing(self, fleet: Fleet, instance: Instance) -> bool:
        machine = instance.machine
        return (self.sandbox and machine is not None and machine.state in ("joining", "active")
                and instance.nested_virtualization and fleet.age(instance) < COMING
                and (machine.sandboxes is None or machine.sandboxes.startswith("preparing ")))

    def _unfit(self, fleet: Fleet, late: int) -> set[str]:
        """Types of which a machine joined for this need, is empty, and should hold the pod by its own
        numbers, while the pod still waits. Another one would be as useless. What the machines
        measured is kept in their tags, because they will be gone when it is needed."""
        need = f"{self.shortage}:{self.pod.key()}"
        useless = []
        # A machine that joined after the cluster asked may get the pod in this moment.
        if late == 0:
            for instance in fleet.instances:
                if self._preparing(fleet, instance):
                    continue
                seen = instance.measured
                if instance.shortage == self.shortage and instance.empty and seen is not None and \
                        seen.cpu >= self.pod.cpu and seen.memory >= self.pod.memory and seen.disk >= self.pod.disk:
                    useless.append(instance)
        try:
            fleet.remember(useless, need)
        except (ClientError, BotoCoreError) as error:
            raise explain(error, POLICY) from None
        return {i.type for i in fleet.instances if i.measured is not None and i.measured.unfit_for == need}

    # ── machines that never joined ─────────────────────────────────────────────────────────

    def _died(self, fleet: Fleet) -> str | None:
        """Why the last machine for this need never joined, while trying again would be useless."""
        same = [i for i in fleet.instances if i.tags.get("nca-settings") == self.settings.fingerprint]
        joined = max((i.launched for i in same if i.machine is not None or "nca-measured" in i.tags), default=None)
        dead = sorted((i for i in same if i.died and fleet.age(i) < PAUSE
                       and (i.shortage == self.shortage or self.floor and i.for_floor)
                       and (joined is None or i.launched > joined)), key=lambda i: (i.launched, i.id), reverse=True)
        for instance in dead:
            zone = f"in {instance.zone} " if self.settings.private and instance.zone else ""
            prefix = (f"a machine of type {instance.type} {zone}({instance.id}, {self.shortage}) "
                      "was started and didn't join: ")
            reason = self._reason(instance)
            if reason is not None:
                # A later console snapshot may contain more (or fewer) lines. Keep this instance's
                # first report while it is still the problem. Never copy text from another shortage.
                try:
                    current = self.cluster.machine_scale.get().problem
                except nca.NotFoundError:
                    current = None
                if current and current.startswith(prefix):
                    return current
                return (f"{prefix}{reason}. aws.Machines tries again every 30 minutes, "
                        "and at once after a change of its settings")
        return None

    def _reason(self, instance: Instance) -> str | None:
        """The words of the machine; ``None`` when it did join and ended later."""
        text = self._ended_console(instance)
        if "nca-aws: joined" in text:
            return None
        if "nca-failed" in instance.tags:
            return instance.tags["nca-failed"]
        if instance.end_code and instance.end_code != "Client.InstanceInitiatedShutdown":
            return _ended_by_aws(instance)
        failed = _FAILED.findall(text)
        if failed:
            return _with_hint(failed[-1])
        steps = _STEP.findall(text)
        if steps and steps[-1] == "joining the cluster":
            return _with_hint("joining the cluster did not finish")
        # No final line. Even the last step can be stale by several minutes.
        return ("it shut down without a final report; check start_script, the image and whether the security "
                "groups let it reach the controllers")

    def _ended_console(self, instance: Instance) -> str:
        # Latest is available on Nitro. A terminated worker may have only the buffered
        # snapshot, or neither. Bound both calls and finish in this capacity run.
        text = ""
        for options in ({"Latest": True}, {}):
            try:
                reply = self.aws.console.get_console_output(InstanceId=instance.id, **options)
            except (ClientError, BotoCoreError):
                continue
            text += "\n" + _ESCAPES.sub("", reply.get("Output") or "")
            if "nca-aws: joined" in text:
                break
        return text

    def _console(self, instance: Instance) -> str:
        try:
            output = self.aws.ec2.get_console_output(InstanceId=instance.id).get("Output") or ""
        except (ClientError, BotoCoreError) as error:
            if isinstance(error, ClientError) and code_of(error).startswith(("InvalidInstanceID", "IncorrectInstanceState")):
                return ""
            raise explain(error, POLICY) from None
        return _ESCAPES.sub("", output)

    def _end_strays(self, fleet: Fleet) -> None:
        """Ends machines that run without having joined and can't end themselves, because their system
        never ran our script."""
        for instance in fleet.strays:
            text = self._console(instance)
            if "nca-aws: joined" in text:
                continue  # was a worker, and the owner took it out of the cluster
            failed = _FAILED.findall(text)
            reason = failed[-1].strip() if failed else (
                "its system didn't finish the start script; cloud-init has to be in the image" if "nca-aws:" in text else
                "its system never ran the start script; the image needs cloud-init, and the subnet a way to the metadata "
                "service")
            try:
                # The first inventory preceded the console lookup. A late
                # registration (of any role) must cancel cleanup.
                raw = _instance(self.aws, instance.id)
                if raw is None or not is_ours(raw, self.event.cluster_id):
                    continue
                if any(not m.instance_id or m.instance_id == instance.id
                       or m.address.rsplit(":", 1)[0] == raw.get("PrivateIpAddress")
                       for m in self.cluster.machines.list()):
                    continue
                # The reason first: a run that is killed between the two still finds it.
                self.aws.ec2.create_tags(Resources=[instance.id], Tags=tag_list({"nca-failed": reason[:256]}))
                self.aws.ec2.terminate_instances(InstanceIds=[instance.id])
            except (ClientError, BotoCoreError) as error:
                raise explain(error, POLICY) from None
            instance.tags["nca-failed"] = reason[:256]
            instance.state = "shutting-down"
            log(f"event {self.event.id}: ended {instance.id}, which never joined: {reason}")


def _with_hint(reason: str) -> str:
    if reason.startswith("joining the cluster"):
        return f"{reason.rstrip('.')}; check that the security groups and the subnet let it reach the controllers"
    if reason.startswith("installing"):
        return f"{reason.rstrip('.')}; check that its subnet has a way to the internet, or use an image with Docker in it"
    if reason.startswith(("start_script", "running start_script")):
        return f"{reason.rstrip('.')}; correct start_script of aws.Machines"
    return reason.rstrip(".")


def _ended_by_aws(instance: Instance) -> str:
    if instance.end_code == "Client.VolumeLimitExceeded":
        return "the account's limit for disks is reached; ask AWS for more under Service Quotas, EBS"
    if instance.end_code == "Client.InternalError":
        # AWS's documentation of this code: most often a key the account may not use.
        return "AWS couldn't start it, most often because its disk is encrypted with a KMS key that EC2 may not use; " \
               "check the key of the image and the account's default key for EBS"
    return f"AWS ended it: {instance.end_code}: {instance.end_text}"


# ── machine.idle and machine.lost ──────────────────────────────────────────────────────────────


def _instance(aws: Aws, instance_id: str) -> dict[str, Any] | None:
    """What AWS shows of the instance; ``None`` when it doesn't know it (any more)."""
    try:
        found = aws.ec2.describe_instances(InstanceIds=[instance_id])["Reservations"]
    except ClientError as error:
        if code_of(error).startswith("InvalidInstanceID"):
            return None
        raise
    instances = [raw for group in found for raw in group["Instances"]]
    if instances and (len(instances) != 1 or instances[0]["InstanceId"] != instance_id):
        raise Refused("ambiguous EC2 instance identity")
    return instances[0] if instances else None


def _worker(event: Event, cluster: Cluster, private: bool) -> Machine | None:
    """The event permits reading just its machine. Only worker-only hosts can leave this pool."""
    machine_id = event.data["machine_id"]
    try:
        machine = cluster.machines.get(machine_id)
    except nca.NotFoundError:
        return None
    if (machine.id != machine_id or not machine.instance_id or machine.role != "worker"
            or machine.cloud not in ("aws", None)
            or machine.constraint != "worker" or machine.voter or machine.raft_role is not None
            or machine.ingress or machine.labels.get("ingress") == "true"
            or (private and not LABELS.items() <= machine.labels.items())):
        log(f"event {event.id}: leaving {machine_id}: outside the worker pool")
        return None
    return machine


def _idle(event: Event, cluster: Cluster, private: bool = False) -> None:
    machine, instance = event.data["machine_id"], event.data.get("instance_id")
    if not instance:
        log(f"event {event.id}: keeping {machine}: it isn't an EC2 instance")
        return
    aws = Aws()
    raw = _instance(aws, instance)
    if raw is None or not is_ours(raw, event.cluster_id):
        log(f"event {event.id}: keeping {machine}: aws.Machines didn't start its instance")
        return
    current = _worker(event, cluster, private)
    if current is None or current.instance_id != instance:
        return
    try:
        # The cluster refuses a drain that would leave fewer workers than its minimum.
        cluster.machines.drain(machine, timeout="10m")
    except nca.NotFoundError:
        log(f"event {event.id}: {machine} is no longer in the cluster")
        return
    except (nca.ConflictError, nca.WaitTimeoutError) as error:
        log(f"event {event.id}: keeping {machine}: {error}")
        return
    # A drain can wait ten minutes. Neither its receipt nor tags alone
    # authorize termination of a host whose enrollment has changed.
    raw = _instance(aws, instance)
    current = _worker(event, cluster, private)
    if (raw is None or not is_ours(raw, event.cluster_id) or current is None
            or current.instance_id != instance or current.state != "draining"):
        log(f"event {event.id}: keeping {machine}: cannot verify the drained worker")
        return
    aws.ec2.terminate_instances(InstanceIds=[instance])
    cluster.machines.remove(machine)
    log(f"event {event.id}: drained {machine}, ended {instance} and removed the machine")


def _lost(event: Event, cluster: Cluster, private: bool) -> None:
    machine_id = event.data["machine_id"]
    machine = _worker(event, cluster, private)
    if machine is None or not machine.instance_id or machine.state != "unreachable":
        return
    aws = Aws()
    # A machine goes quiet seconds before AWS says that it is ending, so one look is not enough.
    for pause in (0, 5, 10, 15, 30, 30, 30):
        time.sleep(pause)
        raw = _instance(aws, machine.instance_id)
        # A tag on a lost worker is no proof that a writer has stopped.
        if raw is None or (private and not is_ours(raw, event.cluster_id)):
            log(f"event {event.id}: leaving {machine_id}: cannot verify its instance and ownership")
            return
        state = raw["State"]["Name"]
        if state == "terminated":
            current = _worker(event, cluster, private)
            if current is None or current.instance_id != machine.instance_id or current.state != "unreachable":
                return
            try:
                # force frees its pods and disks at once. That is safe only now: while the instance is
                # shutting down, a pod on it can still write.
                cluster.machines.remove(machine_id, force=True)
            except nca.ConflictError as error:
                log(f"event {event.id}: leaving {machine_id}: {error}")  # it is back
                return
            log(f"event {event.id}: removed {machine_id}: AWS ended its instance {machine.instance_id}")
            return
    if state == "shutting-down":
        raise Later(f"the instance {machine.instance_id} of {machine_id} is still shutting down")
    log(f"event {event.id}: leaving {machine_id}: its instance {machine.instance_id} is {state}")
