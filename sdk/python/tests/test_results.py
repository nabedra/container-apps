"""Result classes of ``status.py`` and ``events.Event``: values, time, money, immutability, tolerance.

The collections that return these are not merged yet, so the tests build each class through its
private ``_from_wire`` (the one constructor every collection will call).

Records covered: PYCOR-014 (the part a result class can show without a cluster), PYCOR-017,
PYCOR-030/040 (the exact-number half), PYEDGE-010, PYSEC-004 (Token repr), PYCMP-003 (typed failures).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import copy
import dataclasses
import json
import pickle
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import nabedra_container_apps as nca
from nabedra_container_apps import status as S
from nabedra_container_apps.events import Event
from support import AuditRecorder

UTC = timezone.utc
T0 = datetime(1970, 1, 1, tzinfo=UTC)
T1 = datetime(2023, 11, 14, 22, 13, 20, 123000, tzinfo=UTC)  # 1700000000123 ms
BIG = 2**53 + 1
HUGE = 2**62


def q(cpu: float, memory: int, disk: int) -> dict[str, Any]:
    return {"cpu": cpu, "memory": memory, "disk": disk}


Q1, Q2, Q3, Q4 = q(8.0, BIG, HUGE), q(7.5, BIG + 2, HUGE - 1), q(2.25, 4096, 8192), q(-0.5, -1, 0)
USAGE = {"day": "2026-12-09", "group": {"app": "web", "team": None}, "pod_ms": BIG, "cpu_reserved_core_ms": 11,
         "cpu_used_core_ms": 12, "cpu_burst_core_ms": 13, "memory_reserved_mib_ms": 14, "memory_used_mib_ms": 15,
         "memory_burst_mib_ms": 16, "disk_mib_ms": HUGE, "complete": False}
APP_STATUS = {"app_id": "web", "revision": BIG, "generation": 5, "desired_pods": 3, "ready_pods": 2, "running_pods": 2,
              "pending_pods": 1, "stopped": False, "state": "rolling_out", "message": "waiting"}
MACHINE = {"id": "00000000000000a1", "address": "10.0.0.5", "role": "worker", "raft_role": None, "ingress": True,
           "zone": "eu-1", "cloud": "hetzner", "instance_id": "i-1", "instance_type": "cx21",
           "labels": {"tier": "gpu"}, "architecture": "arm64", "daemon_version": "1.1.0", "status": "active",
           "idle_since": 1700000000123, "last_seen": 0,
           "resources": {"capacity": Q1, "allocatable": Q2, "allocated": Q3, "available": Q4}}

# class, wire document, expected attributes (every field gets its own distinct sentinel)
TABLE: list[tuple[type, dict[str, Any], dict[str, Any]]] = [
    (S.Quantity, Q1, {"cpu": 8.0, "memory": BIG, "disk": HUGE}),
    (S.ClusterResources, {"capacity": Q1, "allocatable": Q2, "allocated": Q3, "available": Q4},
     {"capacity": S.Quantity(8.0, BIG, HUGE), "allocatable": S.Quantity(7.5, BIG + 2, HUGE - 1),
      "allocated": S.Quantity(2.25, 4096, 8192), "available": S.Quantity(-0.5, -1, 0)}),
    (S.ClusterStatus, {"id": "c-1", "name": "prod", "revision": BIG + 6, "leader_id": "m1", "voter_ids": ["m1", "m2", "m3"],
                       "quorum_available": True, "machine_count": 3, "app_count": 4, "pod_count": 9},
     {"id": "c-1", "name": "prod", "revision": BIG + 6, "leader_id": "m1", "voter_ids": ["m1", "m2", "m3"],
      "quorum_available": True, "machine_count": 3, "app_count": 4, "pod_count": 9}),
    (S.Metrics, {"timestamp": 1700000000123, "cpu_usage": 1.25, "memory_usage": BIG + 2, "custom": {"queue_depth": 12.5}},
     {"timestamp": T1, "cpu_usage": 1.25, "memory_usage": BIG + 2, "custom": {"queue_depth": 12.5}}),
    (S.Log, {"timestamp": 0, "app_id": "web", "pod_id": "p-9", "stream": "stderr", "message": "hi ☃"},
     {"timestamp": T0, "app_id": "web", "pod_id": "p-9", "stream": "stderr", "message": "hi ☃"}),
    (S.CheckResult, {"ok": False, "message": "no route"}, {"ok": False, "message": "no route"}),
    (S.AppStatus, APP_STATUS, {**APP_STATUS}),
    (S.Pod, {"id": "p-1", "app_id": "web", "kind": "handler", "machine_id": "m-7", "generation": 6, "image": "reg/x@sha256:" + "b" * 64,
             "status": "Hibernating", "ready": False, "addresses": ["10.1.0.2", "fd00::2"], "created_at": 1700000000123,
             "message": "oom", "cpu_usage": 0.125, "memory_usage": BIG + 4},
     {"id": "p-1", "app_id": "web", "kind": "handler", "machine_id": "m-7", "generation": 6, "image": "reg/x@sha256:" + "b" * 64,
      "status": "Hibernating", "ready": False, "addresses": ["10.1.0.2", "fd00::2"], "created_at": T1, "message": "oom",
      "cpu_usage": 0.125, "memory_usage": BIG + 4}),
    (S.Machine, MACHINE,
     {**{k: v for k, v in MACHINE.items() if k not in ("idle_since", "last_seen", "resources")},
      "idle_since": T1, "last_seen": T0,
      "resources": S.ClusterResources(S.Quantity(8.0, BIG, HUGE), S.Quantity(7.5, BIG + 2, HUGE - 1),
                                      S.Quantity(2.25, 4096, 8192), S.Quantity(-0.5, -1, 0))}),
    (S.VolumeStatus, {"volume_id": "v-1", "app_id": "web", "name": "data", "slot": 2, "backing": "external", "external_id": "ext-9",
                      "zone": "eu-2", "machine_id": "m-3", "size_bytes": HUGE, "state": "teleporting", "message": "slow"},
     {"volume_id": "v-1", "app_id": "web", "name": "data", "slot": 2, "backing": "external", "external_id": "ext-9", "zone": "eu-2",
      "machine_id": "m-3", "size_bytes": HUGE, "state": "teleporting", "message": "slow"}),
    (S.CronRun, {"id": "r-1", "cron_id": "nightly", "revision": BIG, "attempt": 3, "state": "paused", "created_at": 1700000000123,
                 "started_at": 1, "finished_at": None, "exit_code": 137, "message": "killed", "usage": USAGE},
     {"id": "r-1", "cron_id": "nightly", "revision": BIG, "attempt": 3, "state": "paused", "created_at": T1,
      "started_at": T0 + timedelta(milliseconds=1), "finished_at": None, "exit_code": 137, "message": "killed",
      "usage": S.UsageRow._from_wire(USAGE)}),
    (S.Delivery, {"id": "d-1", "event_id": BIG, "attempts": 4, "state": "delivered", "last_attempt_at": 1700000000123,
                  "pod_id": "p-4", "message": "ok"},
     {"id": "d-1", "event_id": BIG, "attempts": 4, "state": "delivered", "last_attempt_at": T1, "pod_id": "p-4", "message": "ok"}),
    (S.SecretInfo, {"name": "db-pass", "version": 7, "updated_at": 1700000000123}, {"name": "db-pass", "version": 7, "updated_at": T1}),
    (S.RegistryInfo, {"host": "ghcr.io", "username": "bot", "updated_at": 0}, {"host": "ghcr.io", "username": "bot", "updated_at": T0}),
    (S.Token, {"id": "tok-1", "scope": "join-as-worker", "value": "nca_v1.x.y", "bootstrap": "#!/bin/sh", "expires_at": 1700000000123, "uses_left": 1},
     {"id": "tok-1", "scope": "join-as-worker", "value": "nca_v1.x.y", "bootstrap": "#!/bin/sh", "expires_at": T1, "uses_left": 1}),
    (S.UsageRow, USAGE, {"day": date(2026, 12, 9), "group": {"app": "web", "team": None}, "pod_ms": BIG, "cpu_reserved_core_ms": 11,
                         "cpu_used_core_ms": 12, "cpu_burst_core_ms": 13, "memory_reserved_mib_ms": 14, "memory_used_mib_ms": 15,
                         "memory_burst_mib_ms": 16, "disk_mib_ms": HUGE, "complete": False}),
    (S.CostRow, {"day": None, "group": {"app": "web"}, "currency": "EUR", "cpu": "0.012", "memory": "1.50", "disk": "0", "total": "1.512",
                 "complete": True},
     {"day": None, "group": {"app": "web"}, "currency": "EUR", "cpu": Decimal("0.012"), "memory": Decimal("1.50"), "disk": Decimal("0"),
      "total": Decimal("1.512"), "complete": True}),
    (S.Revision, {"id": BIG, "kind": "app", "resource_id": "web", "created_at": 1700000000123, "spec": {"id": "web", "nested": {"a": [1, 2]}},
                  "resolved_images": {"web": "reg/x@sha256:" + "c" * 64}},
     {"id": BIG, "kind": "app", "resource_id": "web", "created_at": T1, "spec": {"id": "web", "nested": {"a": [1, 2]}},
      "resolved_images": {"web": "reg/x@sha256:" + "c" * 64}}),
    (S.Change, {"action": "update", "kind": "app", "resource_id": "web", "diff": {"scale": {"before": 1, "after": 3}}, "requires_rollout": True},
     {"action": "update", "kind": "app", "resource_id": "web", "diff": {"scale": {"before": 1, "after": 3}}, "requires_rollout": True}),
    (S.DeploymentStatus, {"deployment_id": "dep-1", "revision": BIG, "state": "superseded", "apps": [APP_STATUS], "message": None},
     {"deployment_id": "dep-1", "revision": BIG, "state": "superseded", "apps": [S.AppStatus._from_wire(APP_STATUS)], "message": None}),
]
EVENT_WIRE = {"id": BIG, "cursor": BIG, "type": "machine.hibernated", "timestamp": 1700000000123, "cluster_id": "c-1",
              "app_id": "web", "machine_id": None, "data": {"reason": "idle", "n": [1]}}


class ValueTests(unittest.TestCase):
    def test_pycor_017_every_attribute_carries_the_answers_value(self) -> None:
        self.assertEqual({cls for cls, _, _ in TABLE}, {
            S.Quantity, S.ClusterResources, S.ClusterStatus, S.Metrics, S.Log, S.CheckResult, S.AppStatus, S.Pod, S.Machine,
            S.VolumeStatus, S.CronRun, S.Delivery, S.SecretInfo, S.RegistryInfo, S.Token, S.UsageRow, S.CostRow, S.Revision,
            S.Change, S.DeploymentStatus})
        for cls, wire, expected in TABLE:
            with self.subTest(cls.__name__):
                obj = cls._from_wire(copy.deepcopy(wire))
                self.assertEqual({f.name for f in dataclasses.fields(obj)}, set(expected), "no field is missing or invented")
                for name, want in expected.items():
                    got = getattr(obj, name)
                    self.assertEqual(got, want, name)
                    self.assertIs(type(got), type(want), f"{name}: {type(got)} vs {type(want)}")

    def test_pycor_017_event_carries_the_answers_value(self) -> None:
        event = Event._from_wire(copy.deepcopy(EVENT_WIRE))
        self.assertEqual((event.id, event.cursor, event.type, event.timestamp, event.cluster_id, event.app_id, event.machine_id, event.data),
                         (BIG, BIG, "machine.hibernated", T1, "c-1", "web", None, {"reason": "idle", "n": [1]}))
        self.assertEqual({f.name for f in dataclasses.fields(event)},
                         {"id", "cursor", "type", "timestamp", "cluster_id", "app_id", "machine_id", "data"})

    def test_pycor_017_timestamps_are_aware_utc_and_exact_to_the_millisecond(self) -> None:
        for ms in (0, 1, 999, 1700000000123, 4102444800000, 253402300799999, -1, -86400000):
            with self.subTest(ms):
                value = S.SecretInfo._from_wire({"name": "a", "version": 1, "updated_at": ms}).updated_at
                self.assertIs(value.tzinfo, UTC)
                self.assertEqual(value.utcoffset(), timedelta(0))
                self.assertEqual(int((value - T0) / timedelta(milliseconds=1)), ms)
        self.assertEqual(S.SecretInfo._from_wire({"name": "a", "version": 1, "updated_at": 1700000000123}).updated_at, T1)

    def test_pycor_017_absent_and_null_optional_timestamps_stay_none(self) -> None:
        machine = S.Machine._from_wire({k: v for k, v in MACHINE.items() if k not in ("idle_since", "last_seen")})
        self.assertEqual((machine.idle_since, machine.last_seen), (None, None))
        self.assertEqual(S.Machine._from_wire(MACHINE | {"idle_since": None, "last_seen": None}).last_seen, None)
        cron_wire = next(w for c, w, _ in TABLE if c is S.CronRun)
        run = S.CronRun._from_wire({k: v for k, v in cron_wire.items() if k not in ("started_at", "finished_at", "usage")})
        self.assertEqual((run.started_at, run.finished_at, run.usage), (None, None, None))

    def test_pycor_017_integers_above_2_53_lose_nothing(self) -> None:
        for n in (2**53, 2**53 + 1, 2**62, 2**63 - 1):
            with self.subTest(n):
                self.assertEqual(S.Quantity._from_wire(q(1.0, n, n)).memory, n)
                self.assertEqual(S.ClusterStatus._from_wire(TABLE[2][1] | {"revision": n}).revision, n)
                self.assertEqual(S.Quantity._from_wire(json.loads(json.dumps(q(1.0, n, n)))).disk, n)

    def test_pycor_017_state_strings_are_returned_as_given(self) -> None:
        for state in ("running", "Hibernating", "", "x" * 100, "UPPER", "café"):
            with self.subTest(state):
                self.assertEqual(S.AppStatus._from_wire(APP_STATUS | {"state": state}).state, state)
                self.assertEqual(S.Pod._from_wire(TABLE[7][1] | {"status": state}).status, state)
                self.assertEqual(S.CronRun._from_wire(TABLE[10][1] | {"state": state}).state, state)
                self.assertEqual(S.Machine._from_wire(MACHINE | {"status": state}).status, state)
                self.assertEqual(Event._from_wire(EVENT_WIRE | {"type": state}).type, state)

    def test_pycor_017_the_daemons_remove_action_is_read_as_remove(self) -> None:
        """v2.md 10.1 / decision 22: the daemon sends ``remove``; the SDK accepts no ``delete`` alias, and an
        action it does not know is returned as given like every other enum-like string of the result types."""
        for action in ("create", "update", "remove"):
            with self.subTest(action):
                self.assertEqual(S.Change._from_wire(TABLE[18][1] | {"action": action}).action, action)
        for unknown in ("delete", "purge", ""):
            with self.subTest(unknown):
                self.assertEqual(S.Change._from_wire(TABLE[18][1] | {"action": unknown}).action, unknown)
                self.assertNotEqual(S.Change._from_wire(TABLE[18][1] | {"action": unknown}).action, "remove")

    def test_pycor_017_an_unknown_log_stream_reads_as_unknown(self) -> None:
        self.assertEqual(S.Log._from_wire(TABLE[4][1] | {"stream": "stdout"}).stream, "stdout")
        self.assertEqual(S.Log._from_wire(TABLE[4][1] | {"stream": "tty"}).stream, "unknown")
        self.assertEqual(S.Log._from_wire({k: v for k, v in TABLE[4][1].items() if k != "stream"}).stream, "unknown")

    def test_pycor_017_a_filled_from_another_field_build_would_be_noticed(self) -> None:
        """Negative control (allocatable filled from capacity): the sentinels differ, so it is detected."""
        res = S.ClusterResources._from_wire(TABLE[1][1])
        self.assertNotEqual(res.allocatable, res.capacity)
        self.assertNotEqual(res.allocated, res.available)


class MoneyAndDateTests(unittest.TestCase):
    def test_pycor_030_money_is_decimal_never_float(self) -> None:
        for text in ("0.012", "1.50", "0", "123456789012345678.123456789012345678", "1E+3", "0.1", "-0.5"):
            with self.subTest(text):
                row = S.CostRow._from_wire(TABLE[16][1] | {"cpu": text, "total": text})
                self.assertIs(type(row.cpu), Decimal)
                self.assertEqual(row.cpu, Decimal(text))
                self.assertEqual(str(row.cpu), str(Decimal(text)), "the digits are kept, trailing zeros included")
        self.assertEqual(S.CostRow._from_wire(TABLE[16][1] | {"cpu": 5}).cpu, Decimal(5))
        self.assertNotEqual(S.CostRow._from_wire(TABLE[16][1] | {"cpu": "0.1"}).cpu, Decimal(0.1))

    def test_pycor_030_non_decimal_money_is_refused(self) -> None:
        for bad in (0.1, "NaN", "Infinity", "abc", "", None, True, [], {"a": 1}):
            with self.subTest(repr(bad)), self.assertRaises(nca.ContainerAppsError):
                S.CostRow._from_wire(TABLE[16][1] | {"cpu": bad})

    def test_pycor_040_usage_rows_are_exact_integers_and_dates(self) -> None:
        row = S.UsageRow._from_wire(USAGE)
        self.assertEqual((row.pod_ms, row.disk_mib_ms), (BIG, HUGE))
        self.assertIs(type(row.day), date)
        self.assertIsNone(S.UsageRow._from_wire(USAGE | {"day": None}).day)
        self.assertIsNone(S.UsageRow._from_wire({k: v for k, v in USAGE.items() if k != "day"}).day)
        for bad in ("2026-13-01", "2026-12-9", "20261209", "2026-12-09T00:00:00", 20261209, "", "2026-02-30"):
            with self.subTest(bad), self.assertRaises(nca.ContainerAppsError):
                S.UsageRow._from_wire(USAGE | {"day": bad})
        for bad in (1.5, "5", True, None):
            with self.subTest(pod_ms=bad), self.assertRaises(nca.ContainerAppsError):
                S.UsageRow._from_wire(USAGE | {"pod_ms": bad})


class ImmutabilityTests(unittest.TestCase):
    def all_objects(self) -> list[Any]:
        return [cls._from_wire(copy.deepcopy(wire)) for cls, wire, _ in TABLE] + [Event._from_wire(copy.deepcopy(EVENT_WIRE))]

    def test_pycor_014_attributes_cannot_be_set_or_deleted(self) -> None:
        for obj in self.all_objects():
            for field in dataclasses.fields(obj):
                with self.subTest(type(obj).__name__, attribute=field.name):
                    with self.assertRaises(AttributeError):
                        setattr(obj, field.name, 1)
                    with self.assertRaises(AttributeError):
                        delattr(obj, field.name)
            with self.assertRaises(AttributeError):
                obj.brand_new_attribute = 1  # type: ignore[attr-defined]

    def test_pycor_014_reading_an_attribute_makes_no_network_call(self) -> None:
        objects = self.all_objects()
        with AuditRecorder("socket.", "open", "ssl.", all_threads=True) as recorder:
            for obj in objects:
                for field in dataclasses.fields(obj):
                    getattr(obj, field.name)
                repr(obj)
                obj == obj
        self.assertEqual(recorder.events, [])

    def test_pycor_014_inner_lists_and_dicts_are_detached(self) -> None:
        wire = copy.deepcopy(TABLE[2][1])
        first = S.ClusterStatus._from_wire(wire)
        wire["voter_ids"].append("m9")  # the answer's own list, changed after the build
        self.assertEqual(first.voter_ids, ["m1", "m2", "m3"])
        first.voter_ids.append("mine")
        second = S.ClusterStatus._from_wire(copy.deepcopy(TABLE[2][1]))
        self.assertEqual(second.voter_ids, ["m1", "m2", "m3"])
        for cls, name in ((S.Pod, "addresses"), (S.Machine, "labels"), (S.UsageRow, "group"), (S.CostRow, "group"),
                          (S.DeploymentStatus, "apps"), (S.Metrics, "custom"), (S.Revision, "resolved_images")):
            with self.subTest(cls.__name__):
                wire = next(w for c, w, _ in TABLE if c is cls)
                a, b = cls._from_wire(copy.deepcopy(wire)), cls._from_wire(copy.deepcopy(wire))
                container = getattr(a, name)
                (container.append if isinstance(container, list) else container.update)(*(["x"] if isinstance(container, list) else [{"x": "y"}]))
                self.assertNotEqual(getattr(a, name), getattr(b, name))
                self.assertEqual(getattr(b, name), getattr(cls._from_wire(copy.deepcopy(wire)), name))

    def test_pycor_014_results_survive_copy_and_pickle(self) -> None:
        for obj in self.all_objects():
            with self.subTest(type(obj).__name__):
                self.assertEqual(copy.deepcopy(obj), obj)
                self.assertEqual(pickle.loads(pickle.dumps(obj)), obj)

    def test_pysec_004_token_repr_never_shows_value_or_bootstrap(self) -> None:
        token = S.Token._from_wire(TABLE[14][1] | {"value": "nca_v1.META-MARKER.SECRET-MARKER", "bootstrap": "curl http://x | sh  # BOOT-MARKER"})
        for text in (repr(token), str(token), f"{token}", repr([token]), repr({"t": token}), format(token, "")):
            for marker in ("META-MARKER", "SECRET-MARKER", "BOOT-MARKER", "nca_v1"):
                self.assertNotIn(marker, text)
        self.assertEqual(token.value, "nca_v1.META-MARKER.SECRET-MARKER")  # the attribute itself is the one place it lives
        self.assertIn("***", repr(token))
        listed = S.Token._from_wire({"id": "t", "scope": "read"})
        self.assertEqual((listed.value, listed.bootstrap, listed.expires_at, listed.uses_left), (None, None, None, None))


class ToleranceTests(unittest.TestCase):
    DATA_MAPS = {"labels", "group", "custom", "resolved_images", "spec", "diff", "data"}  # keys there are data, not fields

    def deep_extra(self, value: Any) -> Any:
        """A newer daemon's answer: a new field in every object (not inside the free-form maps)."""
        if isinstance(value, dict):
            out = {k: (v if k in self.DATA_MAPS else self.deep_extra(v)) for k, v in value.items()}
            out["added_by_newer_daemon"] = {"x": [1, 2]}
            return out
        if isinstance(value, list):
            return [self.deep_extra(v) for v in value]
        return value

    def test_pyedge_010_unknown_fields_anywhere_are_ignored(self) -> None:
        for cls, wire, expected in TABLE:
            with self.subTest(cls.__name__):
                obj = cls._from_wire(self.deep_extra(wire))
                for name, want in expected.items():
                    self.assertEqual(getattr(obj, name), want, name)
        self.assertEqual(Event._from_wire(self.deep_extra(EVENT_WIRE)).data, EVENT_WIRE["data"])

    def test_pyedge_010_missing_required_fields_raise_a_typed_error_naming_the_field(self) -> None:
        for cls, wire, _ in TABLE:
            required = [k for k, v in wire.items() if v is not None and k not in ("group",)]
            for key in required[:3] + required[-1:]:
                with self.subTest(cls.__name__, missing=key):
                    broken = {k: v for k, v in copy.deepcopy(wire).items() if k != key}
                    try:
                        cls._from_wire(broken)
                    except nca.ContainerAppsError as error:
                        self.assertIn(key, error.message + (error.path or ""))
                    except Exception as escaped:  # noqa: BLE001
                        self.fail(f"{type(escaped).__name__} escaped: {escaped}")
                    # (a field the class treats as optional simply reads as None: no failure to assert)

    def test_pyedge_010_wrong_types_never_escape_as_key_or_type_errors(self) -> None:
        junk = ("5", 1.5, True, [], {}, None, "x" * 5, -(2**70))
        for cls, wire, _ in TABLE:
            for key in list(wire)[:6]:
                for value in junk:
                    broken = copy.deepcopy(wire) | {key: value}
                    try:
                        cls._from_wire(broken)
                    except nca.ContainerAppsError:
                        pass
                    except Exception as escaped:  # noqa: BLE001
                        self.fail(f"{cls.__name__}.{key}={value!r}: {type(escaped).__name__} escaped: {escaped}")

    def test_pyedge_010_not_an_object_is_refused_for_every_class(self) -> None:
        for cls, _, _ in TABLE:
            for junk in (None, [], "x", 5, True):
                with self.subTest(cls.__name__, junk=repr(junk)), self.assertRaises(nca.ContainerAppsError):
                    cls._from_wire(junk)

    def test_pyedge_010_a_malformed_answer_raises_transport_error(self) -> None:
        with self.assertRaises(nca.TransportError):
            S.ClusterStatus._from_wire(TABLE[2][1] | {"revision": "5"})
        with self.assertRaises(nca.TransportError):
            S.ClusterStatus._from_wire({k: v for k, v in TABLE[2][1].items() if k != "id"})

    def test_pyedge_010_the_malformed_answer_error_names_the_field(self) -> None:
        with self.assertRaises(nca.ContainerAppsError) as raised:
            S.ClusterStatus._from_wire(TABLE[2][1] | {"revision": "5"})
        self.assertEqual(raised.exception.path, "revision")
        self.assertEqual(raised.exception.code, "invalid_response")
        with self.assertRaises(nca.ContainerAppsError) as nested:
            S.DeploymentStatus._from_wire(TABLE[19][1] | {"apps": [APP_STATUS | {"revision": "x"}]})
        self.assertEqual(nested.exception.path, "apps[0].revision")

    def test_pyedge_010_nullable_fields_missing_read_as_none(self) -> None:
        wire = {k: v for k, v in TABLE[2][1].items() if k != "leader_id"}
        self.assertIsNone(S.ClusterStatus._from_wire(wire).leader_id)
        self.assertIsNone(S.AppStatus._from_wire({k: v for k, v in APP_STATUS.items() if k != "message"}).message)


class EventParsingTests(unittest.TestCase):
    def test_event_wire_forms(self) -> None:
        event = Event._from_wire({"id": 5, "type": "t", "timestamp": 0, "cluster_id": "c"})
        self.assertEqual((event.cursor, event.app_id, event.machine_id, event.data), (5, None, None, {}))
        self.assertEqual(Event._from_wire({"id": 5, "type": "t", "timestamp": 0, "cluster_id": "c", "data": None}).data, {})
        for bad in ({"type": "t", "timestamp": 0, "cluster_id": "c"}, {"id": -1, "type": "t", "timestamp": 0, "cluster_id": "c"},
                    {"id": True, "type": "t", "timestamp": 0, "cluster_id": "c"}, {"id": "5", "type": "t", "timestamp": 0, "cluster_id": "c"},
                    {"id": 1, "timestamp": 0, "cluster_id": "c"}, {"id": 1, "type": "t", "timestamp": "0", "cluster_id": "c"},
                    {"id": 1, "type": "t", "timestamp": 0}, {"id": 1, "type": "t", "timestamp": 0, "cluster_id": "c", "data": []},
                    {"id": 1, "type": "t", "timestamp": 0, "cluster_id": "c", "app_id": 5}, [], None, "x"):
            with self.subTest(repr(bad)), self.assertRaises(nca.ValidationError):
                Event._from_wire(bad)

    def test_event_is_hashable_and_equal_by_value(self) -> None:
        a, b = Event._from_wire(EVENT_WIRE), Event._from_wire(copy.deepcopy(EVENT_WIRE))
        self.assertEqual(a, b)
        self.assertEqual(len({a, b}), 1)
        self.assertNotEqual(a, Event._from_wire(EVENT_WIRE | {"id": BIG + 1, "cursor": BIG + 1}))


if __name__ == "__main__":
    unittest.main()
