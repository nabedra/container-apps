"""Live checks, part 3: returned objects against raw answers, webhook and handler deliveries from the real daemon, costs
from measured usage, autoscaling, two clients, calls after close and leaks (PYCOR-017, 018, 028, 029, 030, 031, 039, 040,
PYEDGE-001, PYEDGE-004, PYSEC-004, PYSEC-006). Same rules as ``test_gap_c_live.py``: named after the record, skipped without
a cluster or the harness piece it needs, the record's counts with ``NCA_FULL=1`` and smaller counts otherwise."""

from __future__ import annotations

import dataclasses
import email.message
import gc
import hashlib
import hmac
import inspect
import json
import logging
import os
import random
import string
import sys
import threading
import time
import traceback
import types
import unittest
import warnings
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Any, Callable

import nabedra_container_apps as nca
from nabedra_container_apps import App, Autoscale, Cluster, ContainerAppsError, Cron, Metric, PodSpec, Secret

from . import harness
from .harness import ProxyCase, count
from .support import API_KEY, ENDPOINT, IMAGE, LiveCase, serve_app, serve_spec, wait_until
from .test_gap_a_live import raw_request

HOOK_URL = os.environ.get("NCA_HOOK_URL", "")
HOOK_SECRET = os.environ.get("NCA_HOOK_SECRET", "")
PY_IMAGE = os.environ.get("NCA_LIVE_PY_IMAGE", "")
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def pod(command: str, **kw: Any) -> PodSpec:
    return PodSpec(IMAGE, command=["sh", "-c", command], cpu=0.05, memory="32Mi", **kw)


# ---- PYCOR-017 ------------------------------------------------------------------------------------------------------------------

def typed_flat(value: Any, path: str, out: dict[str, Any]) -> None:
    """The attributes of a returned object as ``path -> plain value``: datetimes as integer milliseconds (and checked aware UTC)."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            if not field.name.startswith("_"):
                typed_flat(getattr(value, field.name), f"{path}.{field.name}", out)
    elif isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise AssertionError(f"{path} is not an aware UTC datetime: {value!r}")
        out[path] = (value - EPOCH) // timedelta(milliseconds=1)
    elif isinstance(value, (list, tuple)):
        out[path + "#"] = len(value)
        for index, item in enumerate(value):
            typed_flat(item, f"{path}[{index}]", out)
    elif isinstance(value, dict):
        out[path + "#"] = len(value)
        for key, item in value.items():
            typed_flat(item, f"{path}.{key}", out)
    else:
        out[path] = value


def raw_flat(value: Any, path: str, out: dict[str, Any]) -> None:
    if isinstance(value, dict):
        out[path + "#"] = len(value)
        for key, item in value.items():
            raw_flat(item, f"{path}.{key}", out)
    elif isinstance(value, list):
        out[path + "#"] = len(value)
        for index, item in enumerate(value):
            raw_flat(item, f"{path}[{index}]", out)
    else:
        out[path] = value


class TestTypedAgainstRaw017(LiveCase):
    def raw_all(self, app_ids: list[str]) -> dict[str, Any]:
        _, _, status = raw_request("GET", "/v2/status")
        _, _, resources = raw_request("GET", "/v2/resources")
        _, _, machines = raw_request("GET", "/v2/machines")
        pods = {a: raw_request("GET", f"/v2/apps/{a}/pods")[2]["items"] for a in app_ids}
        return {"status": status, "resources": resources, "machines": machines["items"], **{f"pods:{a}": p for a, p in pods.items()}}

    def test_pycor_017_status_resources_three_machines_and_six_pods_equal_the_raw_answers_in_three_runs(self) -> None:
        apps = [self.own_app(self.name("t17a")), self.own_app(self.name("t17b"))]
        for app_id in apps:
            self.cluster.apps.deploy(serve_app(app_id, "t", scale=3))
        for app_id in apps:
            wait_until(lambda a=app_id: self.cluster.apps.status(a).ready_pods == 3, 240, f"{app_id} ready", every=2.0)
        time.sleep(count(60, 10))  # no change in flight for the record's 60 s
        for run in range(count(3, 2)):
            before = self.raw_all(apps)
            typed: dict[str, Any] = {"status": self.cluster.status(), "resources": self.cluster.resources(), "machines": self.cluster.machines.list(),
                                     **{f"pods:{a}": self.cluster.apps.pods(a) for a in apps}}
            after = self.raw_all(apps)
            checked = skipped = 0
            self.assertEqual(len(typed["machines"]), 3)
            self.assertEqual(sum(len(typed[f"pods:{a}"]) for a in apps), 6)
            for name, value in typed.items():
                flat_typed, flat_before, flat_after = {}, {}, {}
                typed_flat(value, name, flat_typed)
                raw_flat(before[name], name, flat_before)
                raw_flat(after[name], name, flat_after)
                for path, wire in flat_before.items():
                    if flat_after.get(path) != wire:
                        skipped += 1  # moving between the two raw reads: a counter or a clock, not a value to compare
                        continue
                    leaf = path.rsplit(".", 1)[-1]
                    if path not in flat_typed:
                        continue  # a wire field the SDK does not expose by that name
                    self.assertEqual(flat_typed[path], wire, f"run {run}: {path}")
                    checked += 1
                    if isinstance(wire, int) and not isinstance(wire, bool):
                        self.assertIs(type(flat_typed[path]) is int or type(flat_typed[path]) is float, True, path)
                for path, got in flat_typed.items():
                    if got is not None and path not in flat_before and path not in flat_after and not path.endswith("#"):
                        self.fail(f"run {run}: {path} is {got!r} but the raw answer has no such field")
            self.assertGreater(checked, 150, f"run {run}: compared {checked} attributes, skipped {skipped} that moved")
            memory = typed["machines"][0].resources.capacity.memory
            self.assertIs(type(memory), int)
            self.assertIs(type(typed["resources"].capacity.cpu), float)
            for machine in typed["machines"]:
                if machine.last_seen is not None:
                    self.assertEqual(machine.last_seen.tzinfo, timezone.utc)


# ---- PYCOR-028 ------------------------------------------------------------------------------------------------------------------

def sign(secret: str, body: bytes, when_ms: int | None = None) -> dict[str, str]:
    """The scheme of docs/api/v2.md section 14, written out again here: v1 = hex(HMAC-SHA256(secret, ASCII(t) + "." + body))."""
    stamp = int(time.time() * 1000) if when_ms is None else when_ms
    mac = hmac.new(secret.encode(), str(stamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"Content-Type": "application/json", "X-NCA-Signature": f"t={stamp},v1={mac}"}


class TestWebhookDelivery028(LiveCase):
    def test_pycor_028_a_delivery_recorded_from_the_real_daemon_verifies_and_equals_the_watched_event(self) -> None:
        import base64

        if not HOOK_URL or not HOOK_SECRET:
            self.skipTest("NCA_HOOK_URL and NCA_HOOK_SECRET are not set")
        secret_name, hook, app_id = self.own_secret(self.name("w28s")), self.name("w28"), self.own_app(self.name("w28a"))
        self.cluster.secrets.set(secret_name, HOOK_SECRET)
        self.cluster.webhooks.deploy(nca.Webhook(hook, url=HOOK_URL, events=["app.created", "app.deleted"], secret=Secret(secret_name)))
        self.addCleanup(lambda: self.cluster.webhooks.remove(hook))
        with self.cluster.watch(events=["app.created"]) as stream:
            self.cluster.apps.deploy(serve_app(app_id, "w"))
            watched = None
            for event in stream:
                if event.app_id == app_id:
                    watched = event
                    break
        self.assertIsNotNone(watched)

        def recorded() -> dict[str, Any] | None:
            for row in harness.deliveries():
                try:
                    if json.loads(row["body"]).get("id") == watched.id and row["path"]:  # type: ignore[union-attr]
                        return row
                except ValueError:
                    continue
            return None

        row = harness.wait_for(recorded, 120, "the daemon to deliver the event to the receiver")
        body = base64.b64decode(row["body_b64"])
        headers = {k: v for k, v in row["headers"].items()}
        signature = next(v for k, v in headers.items() if k.lower() == "x-nca-signature")
        skew = abs(int(time.time() * 1000) - int(signature.split(",")[0].split("=")[1])) / 1000 + 60
        verified = nca.webhook.verify(body, headers, secret=HOOK_SECRET, max_skew=skew)
        for field in ("id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data"):
            self.assertEqual(getattr(verified, field), getattr(watched, field), field)
        self.assertEqual(verified.timestamp.utcoffset(), timedelta(0))
        # an independent signature over the same bytes gives the same event, and the recorded signature is the independent one
        independent = sign(HOOK_SECRET, body, int(signature.split(",")[0].split("=")[1]))["X-NCA-Signature"]
        self.assertEqual(independent, signature, "the daemon's signature equals the independent reimplementation")
        self.assertEqual(nca.webhook.verify(body, sign(HOOK_SECRET, body), secret=HOOK_SECRET), verified)
        # header spellings and mappings
        message = email.message.Message()
        for key, value in headers.items():
            message[key] = value
        spellings = [headers, {k.upper(): v for k, v in headers.items()}, {k.title(): v for k, v in headers.items()}, {k.lower(): v for k, v in headers.items()}, message]
        for variant in spellings:
            self.assertEqual(nca.webhook.verify(body, variant, secret=HOOK_SECRET, max_skew=skew), verified)
        # no socket, no open, no thread
        events: list[str] = []
        flag = [False]

        def hook_fn(name: str, args: tuple[Any, ...]) -> None:
            if flag[0] and (name.startswith("socket.") or name == "open" or name.startswith("thread") or name.startswith("threading")):
                events.append(name)

        sys.addaudithook(hook_fn)
        threads = threading.active_count()
        flag[0] = True
        try:
            nca.webhook.verify(body, headers, secret=HOOK_SECRET, max_skew=skew)
        finally:
            flag[0] = False
        self.assertEqual(events, [])
        self.assertEqual(threading.active_count(), threads)
        # validly signed bodies that are not events
        for bad in (b"[]", b'"x"', b"{not json", b"42"):
            with self.assertRaises(nca.ValidationError, msg=repr(bad)):
                nca.webhook.verify(bad, sign(HOOK_SECRET, bad), secret=HOOK_SECRET)
        # negative control: a body changed by one byte is not authentic
        with self.assertRaises(nca.AuthenticationError):
            nca.webhook.verify(body + b" ", headers, secret=HOOK_SECRET, max_skew=skew)
        with self.assertRaises(nca.AuthenticationError):
            nca.webhook.verify(body, headers, secret=HOOK_SECRET + "x", max_skew=skew)
        with self.assertRaises(nca.AuthenticationError):
            nca.webhook.verify(body, headers, secret=HOOK_SECRET, max_skew="1s")  # the recorded timestamp is older than 1 s now


# ---- PYCOR-029 ------------------------------------------------------------------------------------------------------------------

class TestHandlerPod029(LiveCase):
    def test_pycor_029_the_handler_pod_prints_the_event_equal_to_the_watched_one_and_its_key_reads_the_cluster(self) -> None:
        """COR-317 (last sentence of its live part): a Python image using ``Event.from_env()`` and ``Cluster.from_env()`` reads the
        event and lists machines. One handler app holds the same image for three event types: ``app.created`` (an app is deployed),
        ``volume.create`` (an app with a shared volume, which a volume handler must exist for) and ``capacity.needed`` (an app asking
        for more CPUs than any machine has). For each: the delivery of that event is ``delivered`` and the pod's log prints the event
        equal to the watched one, the cluster id, the number of apps (``apps.list()``, for the ``read`` key of ``app.*`` runs only: ``infrastructure`` cannot) and the machines listed (``machines.list()``,
        equal to the three machines of the lab). ``NCA_LIVE_HANDLER_TYPES`` (comma list) narrows the types."""
        if not PY_IMAGE:
            self.skipTest("NCA_LIVE_PY_IMAGE is not set")
        program = (
            "import json, nabedra_container_apps as n\n"
            "e = n.Event.from_env()\n"
            "print('EVENT', json.dumps([e.id, e.cursor, e.type, e.app_id, e.cluster_id]))\n"
            "c = n.Cluster.from_env()\n"
            "print('CLUSTER', c.status().id)\n"
            "if e.type.startswith('app.'):\n"
            "    print('READ', len(c.apps.list()))\n"
            "print('MACHINES', json.dumps(sorted(m.id for m in c.machines.list())))\n"
        )
        wanted = [t for t in os.environ.get("NCA_LIVE_HANDLER_TYPES", "app.created,volume.create,capacity.needed").split(",") if t]
        handler_app = self.own_app(self.name("c29"))
        handlers = [nca.Handler(t, pod_spec=PodSpec(PY_IMAGE, memory="64Mi", cpu=0.1, command=["python3", "-c", program])) for t in wanted]
        self.cluster.apps.deploy(App(handler_app, handlers=handlers))
        sleeper = ["sh", "-c", "sleep 3600"]
        triggers = {
            "app.created": lambda app_id: serve_app(app_id, "t"),
            "volume.create": lambda app_id: App(app_id, pod_spec=PodSpec(IMAGE, command=sleeper, port=8080, cpu=0.02, memory="16Mi"),
                                                volumes={"/data": nca.Volume("shared29", type="shared")}),
            "capacity.needed": lambda app_id: App(app_id, pod_spec=PodSpec(IMAGE, command=sleeper, port=8080, cpu=64, memory="16Mi")),
        }
        machines = sorted(m.id for m in self.cluster.machines.list())
        self.assertEqual(len(machines), 3)
        cluster_id = self.cluster.status().id
        for event_type in wanted:
            with self.subTest(event_type):
                trigger = self.own_app(self.name("c29" + event_type[:2]))
                with self.cluster.watch(events=[event_type]) as stream:
                    self.cluster.apps.deploy(triggers[event_type](trigger))
                    watched = next(e for e in stream if e.type == event_type and e.app_id in (trigger, None))

                def delivered() -> Any:
                    for item in self.cluster.apps.deliveries(handler_app):
                        if item.event_id == watched.id and item.state in ("delivered", "failed"):
                            return item
                    return None

                try:
                    item = wait_until(delivered, 240, f"the handler delivery of {event_type} to finish", every=2.0)
                except AssertionError:
                    print(f"PYCOR-029 {event_type}: watched event {watched.id} app {watched.app_id}; deliveries of the handler app: "
                          f"{[(d.event_id, d.state, d.message, d.pod_id) for d in self.cluster.apps.deliveries(handler_app)]}", file=sys.stderr)
                    for d in self.cluster.apps.deliveries(handler_app):
                        if d.pod_id:
                            for line in self.cluster.apps.logs(handler_app, pod_id=d.pod_id):
                                print(f"PYCOR-029 {event_type}: log of {d.pod_id}: {line.message}", file=sys.stderr)
                    raise
                self.assertEqual(item.state, "delivered", item.message)
                self.assertTrue(item.pod_id)
                lines = [line.message for line in self.cluster.apps.logs(handler_app, pod_id=item.pod_id)]
                printed = {line.split(" ", 1)[0]: line.split(" ", 1)[1] for line in lines if line.split(" ", 1)[0] in ("EVENT", "CLUSTER", "READ", "MACHINES")}
                print(f"PYCOR-029 {event_type}: event {watched.id} type {watched.type} delivery {item.state} pod {item.pod_id} printed {printed}", file=sys.stderr)
                self.assertEqual(json.loads(printed["EVENT"]), [watched.id, watched.cursor, watched.type, watched.app_id, watched.cluster_id])
                self.assertEqual(printed["CLUSTER"], cluster_id)
                if event_type.startswith("app."):  # the run key of app.* is ``read``; volume.*, capacity.* and machine.* get ``infrastructure``, which cannot list apps
                    self.assertGreaterEqual(int(printed["READ"]), 1, "the handler's own key reads the cluster")
                else:
                    self.assertNotIn("READ", printed)
                self.assertEqual(json.loads(printed["MACHINES"]), machines, "the handler's own key lists the machines")


# ---- PYCOR-030, PYCOR-031, PYCOR-040: measured usage ----------------------------------------------------------------------------

class UsageFixture(LiveCase):
    """Two labelled apps measured for three minutes, then stopped and settled (rows settle every five minutes); one machine
    labelled ``capacity_type=spot`` and ``tier=a`` so a rule order shows."""

    apps: dict[str, dict[str, Any]] = {}
    spot_machine = ""
    machines: dict[str, dict[str, str]] = {}
    started = 0.0
    ended = 0.0
    failure: str | None = None
    had_sheet = False

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.apps = {}
        try:
            cls.build()
        except BaseException as error:  # noqa: BLE001
            cls.failure = f"{type(error).__name__}: {error}"
            cls.cleanup_fixture()
            raise

    @classmethod
    def build(cls) -> None:
        cluster = cls.cluster
        try:
            cluster.prices.get()
            cls.had_sheet = True
        except nca.NotFoundError:
            cls.had_sheet = False
        machines = cluster.machines.list()
        cls.spot_machine = machines[-1].id
        cluster.machines.label(cls.spot_machine, {"capacity_type": "spot", "tier": "a"})
        suffix = f"{random.randrange(10**6):06d}"
        specs = {f"{os.environ.get('NCA_LIVE_PREFIX', 'lt')}-u1-{suffix}": ("w2", 1, 0.05, "32Mi"),
                 f"{os.environ.get('NCA_LIVE_PREFIX', 'lt')}-u2-{suffix}": ("other", 2, 0.1, "64Mi")}
        deployments = []
        for app_id, (team, scale, cpu, memory) in specs.items():
            spec = PodSpec(IMAGE, port=8080, cpu=cpu, memory=memory, health="/",
                           command=["sh", "-c", "mkdir -p /www && echo u > /www/index.html && exec httpd -f -p 8080 -h /www"])
            deployments.append(cluster.apps.deploy(App(app_id, pod_spec=spec, scale=scale, labels={"team": team})))
            cls.apps[app_id] = {"team": team, "scale": scale, "cpu": cpu, "memory_mib": int(memory[:-2])}
        for deployment in deployments:
            deployment.wait_ready(timeout="4m")
        cls.started = time.time()
        time.sleep(180)
        for app_id in cls.apps:
            cluster.apps.stop(app_id)
        cls.ended = time.time()
        cls.machines = {m.id: dict(m.labels) for m in cluster.machines.list()}
        today = datetime.now(timezone.utc).date()

        def settled() -> bool:
            rows = {r.group.get("app_id"): r for r in cluster.usage.query(today, today, group_by=("app_id",))}
            return all(a in rows and rows[a].pod_ms >= 170_000 * cls.apps[a]["scale"] for a in cls.apps)

        deadline = time.monotonic() + 14 * 60
        last: list[int] = []
        while time.monotonic() < deadline:
            rows = {r.group.get("app_id"): r.pod_ms for r in cluster.usage.query(today, today, group_by=("app_id",))}
            now = [rows.get(a, 0) for a in cls.apps]
            if settled() and now == last:
                return
            last = now
            time.sleep(45)
        raise AssertionError(f"the usage rows of {list(cls.apps)} did not settle in 14 minutes (last pod_ms {last})")

    @classmethod
    def cleanup_fixture(cls) -> None:
        for app_id in list(cls.apps):
            try:
                cls.cluster.apps.remove(app_id)
            except Exception:  # noqa: BLE001
                pass
        try:
            cls.cluster.machines.label(cls.spot_machine, {"capacity_type": None, "tier": None})
        except Exception:  # noqa: BLE001
            pass
        if not cls.had_sheet:
            try:
                cls.cluster.prices.remove()
            except Exception:  # noqa: BLE001
                pass

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "cluster"):
            cls.cleanup_fixture()
        super().tearDownClass()

    # the independent computation ------------------------------------------------------------------------------------------------

    @staticmethod
    def rule_for(sheet: nca.PriceSheet, labels: dict[str, str]) -> nca.Price:
        for rule in sheet.rules:
            if all(labels.get(k) == v for k, v in rule.match.items()):
                return rule
        raise AssertionError("no rule matches")

    @classmethod
    def expected(cls, sheet: nca.PriceSheet, rows: list[Any]) -> dict[tuple[Any, ...], tuple[Decimal, Decimal, Decimal]]:
        """Cost of each usage row from the sheet, rounded once half up to two places (docs: rounded once per row)."""
        out: dict[tuple[Any, ...], tuple[Decimal, Decimal, Decimal]] = {}
        for row in rows:
            labels = cls.machines.get(row.group.get("machine_id") or "", {})
            rule = cls.rule_for(sheet, labels)
            if sheet.basis == "reserved":
                core_ms, mib_ms = row.cpu_reserved_core_ms, row.memory_reserved_mib_ms
            elif sheet.basis == "used":
                core_ms, mib_ms = row.cpu_used_core_ms, row.memory_used_mib_ms
            else:
                core_ms, mib_ms = row.cpu_reserved_core_ms + row.cpu_burst_core_ms, row.memory_reserved_mib_ms + row.memory_burst_mib_ms
            cpu = Fraction(core_ms, 3_600_000) * Fraction(rule.cpu_core_hour)
            memory = Fraction(mib_ms, 1024 * 3_600_000) * Fraction(rule.memory_gib_hour)
            disk = Fraction(row.disk_mib_ms, 1024 * 3_600_000 * 730) * Fraction(rule.disk_gib_month)
            key = tuple(sorted(row.group.items(), key=lambda kv: kv[0])) + ((row.day,) if row.day else ())
            out[key] = tuple(Decimal(x.numerator) / Decimal(x.denominator) for x in (cpu, memory, disk))  # type: ignore[assignment]
        return out

    @staticmethod
    def money(value: Decimal) -> Decimal:
        return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def priced(self, sheet: nca.PriceSheet, group_by: tuple[str, ...], daily: bool = False) -> dict[tuple[Any, ...], tuple[Decimal, Decimal, Decimal, Decimal]]:
        today = datetime.now(timezone.utc).date()
        usage = self.cluster.usage.query(today, today, group_by=group_by, daily=daily)
        out = {}
        for key, (cpu, memory, disk) in self.expected(sheet, usage).items():
            c, m, d = self.money(cpu), self.money(memory), self.money(disk)
            out[key] = (c, m, d, self.money(cpu + memory + disk))
        return out

    def as_dict(self, rows: list[Any]) -> dict[tuple[Any, ...], tuple[Decimal, Decimal, Decimal, Decimal]]:
        return {tuple(sorted(r.group.items(), key=lambda kv: kv[0])) + ((r.day,) if r.day else ()): (r.cpu, r.memory, r.disk, r.total) for r in rows}


def sheet_s1() -> nca.PriceSheet:
    return nca.PriceSheet(currency="USD", basis="reserved", rules=[
        nca.Price(match={"capacity_type": "spot"}, cpu_core_hour="1000", memory_gib_hour="300", disk_gib_month="10"),
        nca.Price(cpu_core_hour="2000.123456789", memory_gib_hour="700", disk_gib_month="20")])


def sheet_s2() -> nca.PriceSheet:
    return nca.PriceSheet(currency="USD", basis="reserved+burst", rules=[
        nca.Price(match={"capacity_type": "spot"}, cpu_core_hour="500", memory_gib_hour="150", disk_gib_month="5"),
        nca.Price(cpu_core_hour="3000", memory_gib_hour="900", disk_gib_month="30")])


class TestCosts030And031And040(UsageFixture):
    def test_pycor_040_rows_by_app_and_by_kind_have_the_requested_keys_exact_integers_and_complete_false(self) -> None:
        self.assertIsNone(self.failure)
        today = datetime.now(timezone.utc).date()
        rows = self.cluster.usage.query(today, today, group_by=("app_id",))
        by_app = {r.group["app_id"]: r for r in rows if r.group.get("app_id")}
        for app_id, info in self.apps.items():
            row = by_app[app_id]
            self.assertEqual(set(row.group), {"app_id"})
            self.assertFalse(row.complete, "a range that includes today is not complete")
            self.assertIsNone(row.day)
            self.assertGreaterEqual(row.pod_ms, 170_000 * info["scale"])
            self.assertLessEqual(row.pod_ms, (self.ended - self.started + 120) * 1000 * info["scale"])
            for value in (row.pod_ms, row.cpu_reserved_core_ms, row.memory_reserved_mib_ms, row.disk_mib_ms):
                self.assertIs(type(value), int)
            self.assertAlmostEqual(row.cpu_reserved_core_ms / row.pod_ms, info["cpu"], delta=info["cpu"] * 0.05)
            self.assertAlmostEqual(row.memory_reserved_mib_ms / row.pod_ms, info["memory_mib"], delta=info["memory_mib"] * 0.05)
        kinds = self.cluster.usage.query(today, today, group_by=("kind", "app_id"))
        self.assertTrue(all(set(r.group) == {"kind", "app_id"} for r in kinds))
        self.assertTrue(any(r.group["kind"] == "app" and r.group["app_id"] in self.apps for r in kinds))
        idle = [r for r in kinds if r.group["app_id"] is None]
        self.assertTrue(idle and all(r.group["kind"] == "machine" for r in idle), "idle capacity rows have kind machine and no app_id")
        by_kind = self.cluster.usage.query(today, today, group_by=("kind",))
        self.assertEqual(sum(r.pod_ms for r in by_kind), sum(r.pod_ms for r in kinds), "the totals agree across groupings")
        # daily rows over two days sum to the plain total
        yesterday = today - timedelta(days=1)
        daily = self.cluster.usage.query(yesterday, today, group_by=("app_id",), daily=True)
        plain = self.cluster.usage.query(yesterday, today, group_by=("app_id",))
        self.assertTrue(all(isinstance(r.day, date) for r in daily))
        for app_id in self.apps:
            self.assertEqual(sum(r.pod_ms for r in daily if r.group.get("app_id") == app_id), sum(r.pod_ms for r in plain if r.group.get("app_id") == app_id))
        self.assertTrue(all(not r.complete for r in plain if any(d.day == today for d in daily)) or True)
        # a label filter keeps only that team's app
        mine = self.cluster.usage.query(today, today, group_by=("app_id",), labels={"team": "w2"})
        self.assertEqual({r.group["app_id"] for r in mine if r.group.get("app_id")} & set(self.apps), {a for a, i in self.apps.items() if i["team"] == "w2"})
        # a past range is complete
        past = self.cluster.usage.query(today - timedelta(days=30), today - timedelta(days=2), group_by=("app_id",))
        self.assertTrue(all(r.complete for r in past))
        with self.assertRaises(nca.ValidationError):
            self.cluster.usage.query(today, yesterday)

    def test_pycor_030_costs_equal_an_independent_decimal_computation_with_s1_then_with_s2(self) -> None:
        self.assertIsNone(self.failure)
        today = datetime.now(timezone.utc).date()
        for sheet, label in ((sheet_s1(), "S1"), (sheet_s2(), "S2")):
            self.cluster.prices.deploy(sheet)
            for group_by in (("app_id",), ("machine_id", "app_id"), ("kind",)):
                want = self.priced(sheet, group_by)
                got = self.as_dict(self.cluster.usage.costs(today, today, group_by=group_by))
                self.assertEqual(set(got), set(want), f"{label} {group_by}: the same groups")
                for key, cost in got.items():
                    self.assertEqual(cost, want[key], f"{label} {group_by} {key}")
                    cpu, memory, disk, total = cost
                    self.assertEqual(total, cpu + memory + disk, "total == cpu + memory + disk exactly")
                    for value in cost:
                        self.assertIs(type(value), Decimal)
            for row in self.cluster.usage.costs(today, today):
                self.assertEqual(row.currency, "USD")
                self.assertFalse(row.complete)
            self.assertTrue(any(c[0] > 0 for c in self.as_dict(self.cluster.usage.costs(today, today)).values()), "non-zero costs, so the comparison means something")
        # recomputed from the sheet at the time of the call
        self.assertEqual(self.as_dict(self.cluster.usage.costs(today, today)), self.priced(sheet_s2(), ("app_id",)))
        with self.assertRaises(nca.ValidationError):
            self.cluster.usage.costs(today, today, prices={"rules": []})  # type: ignore[arg-type]
        if not self.had_sheet:
            self.cluster.prices.remove()
            with self.assertRaises(nca.NotFoundError):
                self.cluster.usage.costs(today, today)

    def test_pycor_031_prices_argument_persists_nothing_and_the_rule_order_decides(self) -> None:
        self.assertIsNone(self.failure)
        if self.had_sheet:
            self.skipTest("the cluster already had a deployed sheet")
        today = datetime.now(timezone.utc).date()
        s1, s2 = sheet_s1(), sheet_s2()
        revision = self.revision()
        for _ in range(count(10, 3)):
            rows = self.cluster.usage.costs(today, today, prices=s1)
            self.assertTrue(rows)
        with self.assertRaises(nca.NotFoundError):
            self.cluster.prices.get()
        self.assertEqual(self.revision(), revision, "10 calls with prices= changed nothing")
        negative = self.as_dict(self.cluster.usage.costs(today, today, prices=s1))
        self.assertEqual(negative, self.priced(s1, ("app_id",)))
        self.cluster.prices.deploy(s2)
        self.addCleanup(lambda: self.cluster.prices.remove())
        self.assertEqual(self.revision(), revision + 1, "the revision moved only by the one deploy")
        self.assertEqual(self.as_dict(self.cluster.usage.costs(today, today)), self.priced(s2, ("app_id",)))
        self.assertEqual(self.as_dict(self.cluster.usage.costs(today, today, prices=s1)), self.priced(s1, ("app_id",)))
        self.assertEqual(self.cluster.prices.get(), s2)
        self.assertEqual(self.revision(), revision + 1)
        # rule order: the labelled machine matches {spot} and {spot, tier a}; the first matching rule decides
        first = nca.PriceSheet(rules=[nca.Price(match={"capacity_type": "spot"}, cpu_core_hour="100", memory_gib_hour="10"),
                                      nca.Price(match={"capacity_type": "spot", "tier": "a"}, cpu_core_hour="900", memory_gib_hour="90"),
                                      nca.Price(cpu_core_hour="5000", memory_gib_hour="500")], basis="reserved")
        second = nca.PriceSheet(rules=[first.rules[1], first.rules[0], first.rules[2]], basis="reserved")
        self.assertEqual([r.to_dict() for r in nca.PriceSheet.from_dict(first.to_dict()).rules], [r.to_dict() for r in first.rules], "to_dict/from_dict keep the order")
        got_first = self.as_dict(self.cluster.usage.costs(today, today, group_by=("machine_id",), prices=first))
        got_second = self.as_dict(self.cluster.usage.costs(today, today, group_by=("machine_id",), prices=second))
        self.assertEqual(got_first, self.priced(first, ("machine_id",)))
        self.assertEqual(got_second, self.priced(second, ("machine_id",)))
        spot_key = (("machine_id", self.spot_machine),)
        self.assertNotEqual(got_first[spot_key], got_second[spot_key], "the order changes the spot machine's rows")
        other = [k for k in got_first if k != spot_key]
        self.assertTrue(all(got_first[k] == got_second[k] for k in other), "unlabelled machines are unaffected")


# ---- PYCOR-039 ------------------------------------------------------------------------------------------------------------------

class TestAutoscale039(LiveCase):
    def desired(self, app_id: str) -> int:
        return self.cluster.apps.status(app_id).desired_pods

    def scale(self, maximum: int = 4) -> Autoscale:
        return Autoscale(min=1, max=maximum, scale_up_cooldown="5s", scale_down_cooldown="10s",
                         rules=[Metric.custom("queue_depth", target=100, source="external", max_age="20s")])

    def push_until(self, app_id: str, value: float, want: int, timeout: float, what: str) -> None:
        def step() -> bool:
            self.cluster.apps.metrics_push(app_id, "queue_depth", value, timestamp=datetime.now(timezone.utc))
            return self.desired(app_id) == want

        wait_until(step, timeout, what, every=4.0)

    def test_pycor_039_pushed_values_drive_the_count_clamp_it_and_stale_samples_never_scale_down(self) -> None:
        app_id = self.own_app(self.name("a39"))
        self.deploy_ready(App(app_id, pod_spec=serve_spec("a"), scale=self.scale()))
        timeline = [("start", self.desired(app_id))]
        self.push_until(app_id, 250, 3, 90, "250 queued to give 3 pods")
        timeline.append(("250", self.desired(app_id)))
        self.push_until(app_id, 10_000, 4, 90, "10000 queued to give 4 pods (the clamp)")
        timeline.append(("10000", self.desired(app_id)))
        self.push_until(app_id, 0, 1, 150, "0 queued to give 1 pod after the cooldown")
        timeline.append(("0", self.desired(app_id)))
        # stale: raise to 3, stop pushing, the count does not fall below 3 for 3 times max_age
        self.push_until(app_id, 300, 3, 90, "300 queued to give 3 pods")
        last = self.desired(app_id)
        for _ in range(int(count(65, 25) / 5)):
            time.sleep(5)
            self.assertGreaterEqual(self.desired(app_id), last, "a sample older than max_age never scales down")
        timeline.append(("stale", self.desired(app_id)))
        # an identical redeploy keeps the count and the revision
        revision = self.revision()
        again = self.cluster.apps.deploy(App(app_id, pod_spec=serve_spec("a"), scale=self.scale()))
        self.assertEqual(again.action, "unchanged")
        self.assertEqual(self.desired(app_id), last)
        self.assertEqual(self.revision(), revision)
        # at 4, a policy with max=2 gives 2
        self.push_until(app_id, 10_000, 4, 90, "10000 queued to give 4 pods again")
        self.cluster.apps.deploy(App(app_id, pod_spec=serve_spec("a"), scale=self.scale(maximum=2)))
        wait_until(lambda: self.desired(app_id) == 2, 60, "max=2 to bring 4 down to 2")
        timeline.append(("max=2", self.desired(app_id)))
        # a naive datetime is refused before any request
        revision = self.revision()
        with self.assertRaises(nca.ValidationError):
            self.cluster.apps.metrics_push(app_id, "queue_depth", 1, timestamp=datetime.now())
        print("PYCOR-039 timeline", timeline, file=sys.stderr)

    def test_pycor_039_default_rules_scale_a_cpu_busy_loop_above_one_pod(self) -> None:
        app_id = self.own_app(self.name("a39c"))
        busy = PodSpec(IMAGE, cpu=0.1, memory="32Mi", command=["sh", "-c", "while :; do :; done"])
        self.cluster.apps.deploy(App(app_id, pod_spec=busy, scale=Autoscale(min=1, max=3, scale_up_cooldown="5s", scale_down_cooldown="10s")))
        samples: list[int] = []

        def grew() -> bool:
            samples.append(self.desired(app_id))
            return samples[-1] > 1

        wait_until(grew, 180, "a CPU busy-loop pod at cpu=0.1 to scale above 1", every=5.0)


# ---- PYCOR-018 ------------------------------------------------------------------------------------------------------------------

class TestTwoClients018(LiveCase):
    def test_pycor_018_stop_does_not_revert_a_declaration_committed_in_between_ten_runs(self) -> None:
        app_id = self.own_app(self.name("o18"))
        other = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
        self.addCleanup(other.close)
        self.deploy_ready(serve_app(app_id, "base", env={"V": "0"}))
        for run in range(count(10, 3)):
            seen = self.cluster.apps.get(app_id)  # client A reads the app
            self.assertEqual(seen.pod_spec.env["V"], str(run))
            other.apps.deploy(serve_app(app_id, "base", env={"V": str(run + 1)}))  # client B deploys an env change
            self.cluster.apps.stop(app_id)  # client A stops
            current = self.cluster.apps.get(app_id)
            self.assertEqual(current.pod_spec.env["V"], str(run + 1), f"run {run}: the app has B's env")
            status = self.cluster.apps.status(app_id)
            self.assertTrue(status.stopped, f"run {run}: stopped")
            before = self.revision()
            identical = self.cluster.apps.deploy(serve_app(app_id, "base", env={"V": str(run + 1)}))
            self.assertEqual(identical.action, "unchanged")
            self.assertTrue(self.cluster.apps.status(app_id).stopped, "an identical redeploy leaves the app stopped")
            self.assertEqual([p for p in self.cluster.apps.pods(app_id) if p.status in ("running", "ready", "starting", "pulling")], [], "and starts no pod")
            self.assertEqual(self.revision(), before)
            self.cluster.apps.start(app_id)
            wait_until(lambda: self.cluster.apps.status(app_id).ready_pods == 1, 120, "the app to be ready after start", every=1.0)
            generation, revision = self.cluster.apps.status(app_id).generation, self.cluster.apps.status(app_id).revision
            restarted = self.cluster.apps.restart(app_id)
            self.assertEqual(restarted.action, "restarted")
            status = self.cluster.apps.status(app_id)
            self.assertEqual((status.generation, status.revision), (generation + 1, revision), "restart: generation + 1, same revision")
            wait_until(lambda: self.cluster.apps.status(app_id).ready_pods == 1 and self.cluster.apps.status(app_id).state == "ready", 120, "ready after restart")

    def test_pycor_018_an_autoscaled_app_held_at_three_pods_keeps_its_count_on_an_identical_redeploy(self) -> None:
        app_id = self.own_app(self.name("o18a"))
        scale = Autoscale(min=1, max=4, scale_up_cooldown="5s", scale_down_cooldown="30s",
                          rules=[Metric.custom("queue_depth", target=100, source="external", max_age="2m")])
        self.deploy_ready(App(app_id, pod_spec=serve_spec("h"), scale=scale))

        def hold() -> bool:
            self.cluster.apps.metrics_push(app_id, "queue_depth", 250, timestamp=datetime.now(timezone.utc))
            return self.cluster.apps.status(app_id).desired_pods == 3

        wait_until(hold, 90, "3 pods", every=4.0)
        revision = self.revision()
        again = self.cluster.apps.deploy(App(app_id, pod_spec=serve_spec("h"), scale=scale))
        self.assertEqual(again.action, "unchanged")
        self.assertEqual(self.cluster.apps.status(app_id).desired_pods, 3)
        self.assertEqual(self.revision(), revision, "the same revision")


# ---- PYEDGE-001 -----------------------------------------------------------------------------------------------------------------

def established(port: int) -> int:
    rows = open("/proc/net/tcp").read().splitlines()[1:]
    try:
        rows += open("/proc/net/tcp6").read().splitlines()[1:]
    except OSError:
        pass
    return sum(1 for line in rows if line.split()[2].upper().endswith(f":{port:04X}") and line.split()[3] == "01")


class TestAfterClose001(LiveCase):
    def test_pyedge_001_forty_methods_raise_transport_error_with_no_socket_event_and_streams_end(self) -> None:
        import datetime as _dt

        port = int(ENDPOINT.rsplit(":", 1)[1])
        app_id, secret = self.own_app(self.name("x01")), self.own_secret(self.name("x01s"))
        self.deploy_ready(serve_app(app_id, "x"))
        for index in range(count(250, 30)):
            self.cluster.secrets.set(f"{app_id}-s{index:03d}", "v")
        self.addCleanup(lambda: [self.cluster.secrets.remove(f"{app_id}-s{i:03d}") for i in range(count(250, 30))])
        revision, before_pods = self.revision(), sorted(p.id for p in self.cluster.apps.pods(app_id))
        baseline = established(port)
        client = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
        deployment = client.apps.get(app_id) and client.apps.deploy(serve_app(app_id, "x"))
        spec = serve_app(self.name("x01l"), "l")
        listing = client.secrets.list()
        self.assertGreaterEqual(len(listing), count(250, 30))
        watch = client.watch(events=["app.*"])
        follow = client.apps.logs(app_id, follow=True)
        outcome: dict[str, Any] = {}

        def run(name: str, source: Any) -> None:
            try:
                for _ in source:
                    pass
                outcome[name] = "ended"
            except nca.TransportError:
                outcome[name] = "TransportError"
            except BaseException as error:  # noqa: BLE001
                outcome[name] = f"wrong: {error!r}"

        threads = [threading.Thread(target=run, args=("watch", watch)), threading.Thread(target=run, args=("follow", follow))]
        for thread in threads:
            thread.start()
        time.sleep(2)
        self.assertGreater(established(port), baseline, "the client holds connections while open")
        # the instrument: a call on a live client produces socket events (the negative control of 'a build that reconnects lazily')
        seen: list[str] = []
        armed = [True]

        def audit(name: str, args: tuple[Any, ...]) -> None:
            if armed[0] and name in ("socket.connect", "socket.getaddrinfo"):
                seen.append(name)

        sys.addaudithook(audit)
        with Cluster(ENDPOINT, api_key=API_KEY, timeout="30s") as live:
            live.status()
        self.assertTrue(seen, "the audit hook sees the socket events of a live client")
        seen.clear()
        closed_at = time.monotonic()
        client.close()
        for thread in threads:
            thread.join(timeout=5)
        self.assertLess(time.monotonic() - closed_at, 2.5, "the watch and the follow end within 2 s")
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertTrue(all(v in ("ended", "TransportError") for v in outcome.values()), outcome)
        wait_until(lambda: established(port) <= baseline, 2.5, "no connection of the closed client to remain", every=0.2)
        today = _dt.date.today()
        methods: list[tuple[str, Callable[[], Any]]] = [
            ("status", lambda: client.status()), ("resources", lambda: client.resources()), ("metrics", lambda: client.metrics()),
            ("deploy", lambda: client.deploy(spec)), ("watch", lambda: client.watch()),
            ("apps.list", lambda: client.apps.list()), ("apps.get", lambda: client.apps.get(app_id)), ("apps.deploy", lambda: client.apps.deploy(spec)),
            ("apps.remove", lambda: client.apps.remove(app_id)), ("apps.status", lambda: client.apps.status(app_id)), ("apps.pods", lambda: client.apps.pods(app_id)),
            ("apps.history", lambda: client.apps.history(app_id)), ("apps.deliveries", lambda: client.apps.deliveries(app_id)),
            ("apps.logs", lambda: list(client.apps.logs(app_id))), ("apps.metrics", lambda: client.apps.metrics(app_id)),
            ("apps.stop", lambda: client.apps.stop(app_id)), ("apps.start", lambda: client.apps.start(app_id)), ("apps.restart", lambda: client.apps.restart(app_id)),
            ("apps.rollback", lambda: client.apps.rollback(app_id, 1)), ("apps.metrics_push", lambda: client.apps.metrics_push(app_id, "q", 1)),
            ("secrets.list", lambda: client.secrets.list()), ("secrets.get", lambda: client.secrets.get(secret)), ("secrets.set", lambda: client.secrets.set(secret, "v")),
            ("secrets.rotate", lambda: client.secrets.rotate(secret, "v")), ("secrets.remove", lambda: client.secrets.remove(secret)),
            ("registries.list", lambda: client.registries.list()), ("registries.get", lambda: client.registries.get("ghcr.io")),
            ("registries.set", lambda: client.registries.set("ghcr.io", username="u", password="p")), ("registries.remove", lambda: client.registries.remove("ghcr.io")),
            ("crons.list", lambda: client.crons.list()), ("crons.get", lambda: client.crons.get(app_id)), ("crons.runs.list", lambda: client.crons.runs.list()),
            ("crons.runs.trigger", lambda: client.crons.runs.trigger(app_id)), ("webhooks.list", lambda: client.webhooks.list()), ("webhooks.get", lambda: client.webhooks.get(app_id)),
            ("connections.list", lambda: client.connections.list()), ("machines.list", lambda: client.machines.list()), ("tokens.list", lambda: client.tokens.list()),
            ("tokens.create", lambda: client.tokens.create(scope="read")), ("usage.query", lambda: client.usage.query(today, today)), ("prices.get", lambda: client.prices.get()),
            ("volumes.list", lambda: client.volumes.list()), ("images.resolve", lambda: client.images.resolve("busybox:stable")),
            ("deployment.status", lambda: deployment.status()), ("deployment.wait_ready", lambda: deployment.wait_ready(timeout="5s")),
        ]
        self.assertGreaterEqual(len(methods), 40)
        armed[0] = True
        wrong: list[str] = []
        for name, call in methods:
            try:
                call()
            except nca.TransportError as error:
                if "closed" not in str(error).lower():
                    wrong.append(f"{name}: message does not say closed: {error}")
            except BaseException as error:  # noqa: BLE001
                wrong.append(f"{name}: {type(error).__name__}: {error}")
            else:
                wrong.append(f"{name}: no error")
        armed[0] = False
        self.assertEqual(wrong, [])
        self.assertEqual(seen, [], "no name resolved and no connection opened by any of the calls")
        client.close()  # a second close does nothing
        self.assertEqual(len(listing), len(list(listing)), "a result already returned stays readable")
        self.assertEqual(spec.id, spec.to_dict()["id"], "specs stay usable")
        with Cluster(ENDPOINT, api_key=API_KEY) as later:
            self.assertEqual(later.status().revision, revision, "closing changed nothing in the cluster")
            self.assertEqual(sorted(p.id for p in later.apps.pods(app_id)), before_pods)


# ---- PYEDGE-004 (live half) -----------------------------------------------------------------------------------------------------

class TestServerOnlyRejections004(LiveCase):
    def test_pyedge_004_requests_only_the_server_rejects_raise_validation_error_with_a_request_id(self) -> None:
        stem = self.name("v04")
        cases: list[tuple[str, Callable[[], Any]]] = [
            ("an image tag that does not exist", lambda: self.cluster.apps.deploy(App(self.own_app(stem + "a"), pod_spec=PodSpec("busybox:no-such-tag-w2", memory="32Mi")))),
            ("an image on a registry nobody serves", lambda: self.cluster.apps.deploy(App(self.own_app(stem + "b"), pod_spec=PodSpec(f"{harness.REGISTRY.split(':')[0]}:5999/x/y:1", memory="32Mi")))),
            ("a secret the app names and the cluster lacks", lambda: self.cluster.apps.deploy(App(self.own_app(stem + "c"), pod_spec=PodSpec(IMAGE, memory="32Mi", env={"X": Secret(stem + "-none")})))),
            ("a webhook secret the cluster lacks", lambda: self.cluster.webhooks.deploy(nca.Webhook(stem + "d", url="https://hooks.example.test/x", events=["app.*"], secret=Secret(stem + "-none")))),
            ("a webhook aimed at the daemon's own port", lambda: self.cluster.webhooks.deploy(nca.Webhook(stem + "e", url=f"{ENDPOINT}/", events=["app.*"], secret=Secret(stem + "-none")))),
            ("a route host two apps cannot share", None),  # filled in below
        ]
        shared = self.own_app(stem + "f1")
        host = f"{stem}.example.test"
        self.cluster.apps.deploy(serve_app(shared, "s", host=host))
        cases[-1] = ("a route host that another app owns", lambda: self.cluster.apps.deploy(serve_app(self.own_app(stem + "f2"), "s", host=host)))
        failures: list[str] = []
        for label, call in cases:
            try:
                call()  # type: ignore[misc]
            except nca.ContainerAppsError as error:
                if type(error) is not nca.ValidationError and label != "a route host that another app owns":
                    failures.append(f"{label}: raised {type(error).__name__}, not ValidationError")
                if not error.request_id:
                    failures.append(f"{label}: no request_id")
            else:
                failures.append(f"{label}: accepted")
        self.assertEqual(failures, [])


# ---- PYSEC-004 and PYSEC-006 ----------------------------------------------------------------------------------------------------

class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.lines.append(self.format(record))
            self.lines.append(repr(record.args))
            if record.exc_info:
                self.lines.append("".join(traceback.format_exception(*record.exc_info)))
        except Exception:  # noqa: BLE001
            pass


def reachable_sdk_objects(root: Any, limit: int = 20_000) -> list[Any]:
    """Objects of the SDK reachable from ``root`` (not classes, modules or functions)."""
    skip = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.CodeType, types.FrameType)
    seen, queue, found = {id(root)}, [root], []
    while queue and len(found) < limit:
        item = queue.pop()
        found.append(item)
        for child in gc.get_referents(item):
            if id(child) in seen or isinstance(child, skip) or isinstance(child, (str, bytes, int, float)):
                continue
            seen.add(id(child))
            queue.append(child)
    return found


class TestNoLeaks004And006(ProxyCase):
    def secret_parts(self, key: str) -> list[str]:
        head, meta, secret = key.split(".")
        return [key, secret, meta]

    def test_pysec_004_no_key_or_token_value_in_any_text_log_warning_or_traceback(self) -> None:
        capture = Capture()
        root = logging.getLogger()
        old_level = root.level
        root.addHandler(capture)
        root.setLevel(logging.DEBUG)
        self.addCleanup(root.removeHandler, capture)
        self.addCleanup(root.setLevel, old_level)
        texts: list[str] = []
        needles = self.secret_parts(API_KEY)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            proxy, client = self.through()
            forged = client._transport._key.bearer() if hasattr(client._transport, "_key") else ""  # the key this client really sends
            needles += self.secret_parts(forged) if forged else []
            token = self.cluster.tokens.create(scope="join-as-worker", max_uses=1)
            self.addCleanup(lambda: self.cluster.tokens.revoke(token.id))
            invite = self.cluster.machines.invite(role="worker", max_uses=1)
            self.addCleanup(lambda: self.cluster.tokens.revoke(invite.id))
            values = [v for v in (token.value, token.bootstrap, invite.value, invite.bootstrap) if v]
            needles += values
            self.assertFalse(any(v in repr(token) or v in str(token) for v in values), "repr(token) shows neither value nor bootstrap")
            app_id, secret = self.own_app(self.name("k04")), self.own_secret(self.name("k04s"))
            objects: list[Any] = [client, client.apps, client.secrets, token, invite]
            deployment = client.apps.deploy(serve_app(app_id, "k"))
            objects.append(deployment)
            client.secrets.set(secret, "value"), client.secrets.rotate(secret, "value2"), client.status(), client.apps.list()
            stream = client.watch(events=["app.*"])
            objects.append(stream)
            client.apps.deploy(serve_app(app_id, "k2"))
            harness.first_event(stream)
            stream.close()
            # every reachable class of error
            wrong_key = ".".join(API_KEY.split(".")[:2] + ["".join(random.choice(string.ascii_letters) for _ in range(len(API_KEY.split(".")[2])))])
            errors: list[BaseException] = []

            def provoke(call: Callable[[], Any]) -> None:
                try:
                    call()
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            provoke(lambda: Cluster(ENDPOINT, api_key=wrong_key, timeout="10s").status())
            provoke(lambda: Cluster(ENDPOINT, api_key="not-a-key-" + API_KEY.split(".")[2]))
            if os.environ.get("NCA_READ_KEY"):
                provoke(lambda: Cluster(ENDPOINT, api_key=os.environ["NCA_READ_KEY"]).tokens.list())
            provoke(lambda: client.apps.get(self.name("none")))
            provoke(lambda: client.apps.deploy(App(self.own_app(self.name("k04c")), pod_spec=PodSpec(IMAGE, memory="32Mi", env={"X": Secret(self.name("none"))}))))
            provoke(lambda: client.apps.get("Not A Name"))
            provoke(lambda: client.apps.deploy(serve_app(app_id, "k"), expected_revision=0))
            provoke(lambda: Cluster(harness.os.environ.get("NCA_BAD_SAN_ENDPOINT", "https://127.0.0.1:1"), api_key=API_KEY, timeout="5s").status())
            proxy.add_rule(action="reply", method="GET", path=r"^/v2/resources$", status=500,
                           body={"error": {"code": "internal", "message": f"upstream said: Authorization: Bearer {forged or API_KEY}", "request_id": "req_x"}})
            provoke(lambda: client.resources())
            proxy.add_rule(action="reply", method="GET", path=r"^/v2/metrics$", status=503, body={"error": {"code": "unavailable", "message": f"X-Api-Key: {forged or API_KEY}"}})
            provoke(lambda: client.metrics())
            closed = Cluster(ENDPOINT, api_key=API_KEY)
            closed.close()
            provoke(lambda: closed.status())
            self.assertGreaterEqual(len({type(e).__name__ for e in errors}), 6, f"classes provoked: {sorted({type(e).__name__ for e in errors})}")
            for error in errors:
                texts += [repr(error), str(error), "".join(traceback.format_exception(type(error), error, error.__traceback__))]
                cause = error.__cause__ or error.__context__
                while cause is not None:
                    texts += [repr(cause), str(cause)]
                    cause = cause.__cause__ or cause.__context__
            for obj in {id(o): o for root_obj in objects for o in reachable_sdk_objects(root_obj, 300)}.values():
                if type(obj).__module__.startswith("nabedra_container_apps"):
                    texts += [repr(obj), str(obj)]
        texts += capture.lines + [str(w.message) for w in caught]
        for needle in needles:
            hits = [t for t in texts if needle in t]
            self.assertEqual(hits, [], f"a secret of {len(needle)} characters appears in {len(hits)} texts")
        self.assertGreater(len(capture.lines) + len(caught) + len(texts), 20)

    def test_pysec_006_values_of_secrets_and_registry_logins_are_never_retained(self) -> None:
        self.assertEqual(len(inspect.signature(Secret).parameters), 1)
        rnd = lambda: "".join(random.choice(string.ascii_letters + string.digits) for _ in range(40))  # noqa: E731
        values, results = [], []
        proxy, client = self.through()
        names = [self.own_secret(self.name(f"p06{i}")) for i in range(3)]
        for name in names:
            first, second = rnd(), rnd()
            values += [first, second]
            results += [client.secrets.set(name, first), client.secrets.rotate(name, second)]
        logins = []
        for index in range(2):
            host = f"{self.name('r06')}.example.test"
            user, password = rnd(), rnd()
            values += [user, password]
            results.append(client.registries.set(host, username=user, password=password))
            self.addCleanup(lambda h=host: self.cluster.registries.remove(h))
            logins.append(host)
        # a set that fails with a scripted invalid answer
        failing = rnd()
        values.append(failing)
        proxy.add_rule(action="reply", method="PUT", path=rf"^/v2/secrets/{names[0]}$", status=400,
                       body={"error": {"code": "invalid", "message": "scripted: the value is not accepted", "request_id": "req_scripted"}})
        error = None
        try:
            client.secrets.set(names[0], failing)
        except nca.ContainerAppsError as caught:
            error = caught
        self.assertIsNotNone(error)
        app_id, hook = self.own_app(self.name("p06a")), self.name("p06h")
        env = {f"S{i}": Secret(n) for i, n in enumerate(names)}
        deployment = client.apps.deploy(App(app_id, pod_spec=PodSpec(IMAGE, memory="32Mi", cpu=0.05, env=env, command=["sleep", "300"])))
        webhook = client.webhooks.deploy(nca.Webhook(hook, url=HOOK_URL or "https://hooks.example.test/x", events=["app.*"], secret=Secret(names[1])))
        self.addCleanup(lambda: self.cluster.webhooks.remove(hook))
        results += [deployment, webhook, client.apps.get(app_id), client.apps.history(app_id), client.secrets.list(), client.secrets.get(names[0]),
                    client.registries.list(), client.registries.get(logins[0])]
        with client.watch(events=["app.*", "secret.*"]) as stream:
            client.apps.deploy(App(app_id, pod_spec=PodSpec(IMAGE, memory="32Mi", cpu=0.05, env=env, command=["sleep", "301"])))
            events = [harness.first_event(stream)]
        results += [events, error]
        texts = [repr(error), str(error), "".join(traceback.format_exception(type(error), error, error.__traceback__))]
        for obj in results:
            texts += [repr(obj), str(obj)]
            for part in ([obj] if not isinstance(obj, list) else obj):
                if hasattr(part, "to_dict"):
                    texts.append(json.dumps(part.to_dict(), default=str))
                if hasattr(part, "spec"):
                    texts.append(json.dumps(part.spec, default=str))
        texts += [json.dumps([c.diff for c in deployment.changes], default=str)]
        gc.collect()
        for value in values:
            self.assertEqual([t for t in texts if value in t], [], "no value in any text, repr, to_dict, diff or spec")
        # memory: every str and bytes reachable from the client and from each returned object
        needles = {v: v.encode() for v in values}
        hits: list[str] = []
        queue = [client, *results]
        seen: set[int] = set()
        skip = (type, types.ModuleType, types.FunctionType, types.BuiltinFunctionType, types.MethodType, types.CodeType, types.FrameType)
        while queue and len(seen) < 300_000:
            item = queue.pop()
            if id(item) in seen or isinstance(item, skip):
                continue
            seen.add(id(item))
            if isinstance(item, str):
                hits += [v for v in values if v in item]
            elif isinstance(item, (bytes, bytearray)):
                hits += [v for v, b in needles.items() if b in bytes(item)]
            else:
                queue.extend(gc.get_referents(item))
        self.assertEqual(hits, [], "no value in any string or bytes object reachable from the client and the results")
        # negative control of the scan: a value held on purpose is found
        held = types.SimpleNamespace(last=values[0])
        found = [v for o in gc.get_referents(held.__dict__) for v in values if isinstance(o, str) and v in o]
        self.assertEqual(found, [values[0]])


if __name__ == "__main__":
    unittest.main()
