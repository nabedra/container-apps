"""Frozen inputs and expected declaration paths for PYV-004."""

import copy
import json
import random

SEED = 120004
MIB = 2**20
IMAGE = "<FIXTURE_IMAGE>"
PREFIX = "pyv004"
SECRET = PREFIX + "-secret"


def spec(kind, name, **fields):
    if kind == "prices":
        return {"kind": kind, "spec": fields}
    fields = {"id": f"{PREFIX}-{name}", **fields}
    if kind in {"app", "job"}:
        fields = {"image": IMAGE, **fields}
    return {"kind": kind, "spec": fields}


def one(resource):
    return {"resources": [resource]}


def cases():
    secret = {"secret": SECRET}
    valid = {
        "app-defaults": spec("app", "defaults"),
        "app-portless": spec("app", "portless", port=None, scale=0),
        "app-reservation-boundary": spec(
            "app", "min", reserved_cpu=0.001, max_cpu=None,
            reserved_memory="6Mi", max_memory=None, scale=0,
        ),
        "app-independent-cpu-cap": spec(
            "app", "capcpu", reserved_cpu=0.125, max_cpu=0.333,
            reserved_memory=6 * MIB, max_memory=None, scale=0,
        ),
        "app-independent-memory-cap": spec(
            "app", "capmemory", reserved_cpu=0.002, max_cpu=None,
            reserved_memory=6 * MIB, max_memory="7Mi", scale=0,
        ),
        "app-all-limits": spec(
            "app", "caps", reserved_cpu=0.001, max_cpu=0.002,
            reserved_memory=6 * MIB, max_memory=6 * MIB + 1, scale=0,
        ),
        "app-exact-durations": spec(
            "app", "times", stop_timeout="1251ms", max_runtime=1251, scale=0,
        ),
        "app-shorthand": spec("app", "route-short", routes=["short.pyv004.test"], scale=0),
        "app-route-health": spec(
            "app", "route-long", port=8081, health="/healthy", metrics_port=9100,
            routes=[{"domain": "long.pyv004.test", "path": "/api", "https": "internal"}],
            scale=0,
        ),
        "app-collections": spec(
            "app", "collections", port=None, scale=0,
            command=["sh", "-c", "sleep 300"], env={"VALUE": "ordinary", "REF": secret},
            files={"/fixture/plain": "one\n\u03c0", "/fixture/reference": secret},
            requires={"fixture.zone": "isolated"}, labels={"suite": PREFIX},
            volumes={"/fixture/scratch": {"name": "scratch"}},
        ),
        "app-grants": spec(
            "app", "grants", port=None, scale=0,
            connects_to=[f"{PREFIX}-defaults/udp", f"{PREFIX}-defaults"],
        ),
        "app-retained-volume": spec(
            "app", "disk", scale=0,
            volumes={"/data": {"name": "disk", "type": "local", "size": "8Mi", "retain": False}},
        ),
        "job-manual-defaults": spec("job", "manual"),
        "job-all-limits": spec(
            "job", "job-caps", reserved_cpu=0.001, max_cpu=0.003,
            reserved_memory="6Mi", max_memory=6 * MIB + 3, timeout=1251,
        ),
        "job-interval": spec("job", "interval", schedule="2h", retries=3, overlap="allow"),
        "job-calendar": spec("job", "calendar", schedule="15 2 3 * *"),
        "job-event": spec(
            "job", "event", on=["run.failed", "machine.joined"],
            env={"REF": secret}, requires={"fixture.zone": "isolated"},
            connects_to=[f"{PREFIX}-defaults"],
        ),
        "webhook": spec(
            "webhook", "hook", url="https://webhook.pyv004.test/events",
            events=["run.failed", "machine.joined"], secret=secret,
        ),
        "prices-defaults": spec("prices", "", rules=[{}]),
        "prices-labels": spec(
            "prices", "", currency="EUR", basis="reserved",
            rules=[{"match": {"fixture.zone": "isolated"}, "cpu_core_hour": "0.040"},
                   {"memory_gib_hour": "0.010", "disk_gib_month": "5.00"}],
        ),
    }

    defects = (
        ("legacy-cpu", "app", "cpu", {"cpu": 0.25}),
        ("legacy-memory", "job", "memory", {"memory": "256Mi"}),
        ("legacy-pod", "app", "pod_spec", {"pod_spec": {}}),
        ("unknown", "job", "z_unknown", {"z_unknown": True}),
        ("cpu-bool", "app", "reserved_cpu", {"reserved_cpu": True}),
        ("cpu-nan", "job", "reserved_cpu", {"reserved_cpu": float("nan")}),
        ("cpu-overflow", "app", "reserved_cpu", {"reserved_cpu": 1e15}),
        ("cpu-sub-millicore", "job", "reserved_cpu", {"reserved_cpu": 0.0009}),
        ("memory-min", "app", "reserved_memory", {"reserved_memory": 6 * MIB - 1}),
        ("memory-fraction", "job", "reserved_memory", {"reserved_memory": 6 * MIB + 0.5}),
        ("cpu-cap", "app", "max_cpu", {"max_cpu": 0.249}),
        ("memory-cap", "job", "max_memory", {"max_memory": "255Mi"}),
        ("duration-sub-millisecond", "app", "stop_timeout", {"stop_timeout": "0.0001s"}),
        ("duration-infinite", "job", "timeout", {"timeout": float("inf")}),
        ("duration-bool", "app", "max_runtime", {"max_runtime": True}),
        ("job-schedule-and-events", "job", "schedule", {"schedule": "2h", "on": ["run.failed"]}),
        ("job-timezone-manual", "job", "timezone", {"timezone": "UTC"}),
        ("job-event-retries", "job", "retries", {"on": ["run.failed"], "retries": 1}),
        ("job-manual-overlap", "job", "overlap", {"overlap": "skip"}),
        ("job-infrastructure-manual", "job", "infrastructure", {"infrastructure": True}),
        ("app-schedule", "app", "schedule", {"schedule": "2h"}),
        ("job-port", "job", "port", {"port": 8080}),
        ("portless-route", "app", "routes", {"port": None, "routes": ["short.pyv004.test"]}),
        ("portless-health", "app", "health", {"port": None, "health": "/health"}),
        ("overlapping-files", "app", 'files["/fixture/a/b"]', {"files": {"/fixture/a/b": "b", "/fixture/a": "a"}}),
        ("file-relative", "job", 'files["fixture/a"]', {"files": {"fixture/a": "a"}}),
        ("file-mount-overlap", "app", 'files["/data/file"]',
         {"files": {"/data/file": "a"}, "volumes": {"/data": {"name": "disk"}}}),
        ("file-too-large", "job", 'files["/fixture/large"]', {"files": {"/fixture/large": "a" * (MIB + 1)}}),
        ("grant-bad-target", "job", "connects_to[0]", {"connects_to": ["x/sctp"]}),
        ("grant-duplicate", "app", "connects_to[1]", {"connects_to": ["destination", "destination"]}),
        ("retain-ephemeral", "app", 'volumes["/data"].retain', {"volumes": {"/data": {"name": "data", "retain": False}}}),
        ("image-ref", "job", "image", {"image": "invalid image"}),
        ("empty-command", "app", "command", {"command": []}),
        ("reserved-env", "job", 'env["NCA_ENDPOINT"]', {"env": {"NCA_ENDPOINT": "fixture"}}),
        ("bad-label", "app", 'labels["A"]', {"labels": {"A": "fixture"}}),
        ("bad-requires", "job", 'requires["a"]', {"requires": {"a": chr(0)}}),
        ("duplicate-events", "job", "on[1]", {"on": ["app.*", "app.created"]}),
        ("route-bad-path", "app", "routes[0].path", {"routes": [{"domain": "route.pyv004.test", "path": "bad"}]}),
        ("webhook-bad-event", "webhook", "events[0]",
         {"url": "https://webhook.pyv004.test/events", "events": ["fixture.unknown"], "secret": secret}),
        ("prices-no-default", "prices", "rules[0].match", {"rules": [{"match": {"suite": PREFIX}}]}),
    )
    invalid = {
        name: {"path": "resources[0]." + path, "document": one(spec(kind, "bad-" + name, **fields))}
        for name, kind, path, fields in defects
    }

    batch = {"resources": [
        spec("app", "bad-many", scale=-1, reserved_cpu=0.0009, memory="6Mi", z_unknown=True),
        spec("job", "bad-many-job", image="invalid image"),
    ]}
    return {
        "valid": {name: one(resource) for name, resource in valid.items()},
        "invalid": invalid,
        "batch": {
            "document": batch, "first": "resources[0].reserved_cpu", "next": "resources[0].scale",
        },
        "permutation_seed": SEED,
    }


def materialize(data, image):
    return json.loads(json.dumps(data).replace(IMAGE, image))


def shuffled_batch(batch, seed):
    rng = random.Random(seed)
    document = copy.deepcopy(batch)
    keys, orders = list(document["resources"][0]["spec"]), set()
    while len(orders) < 20:
        rng.shuffle(keys)
        order = tuple(keys)
        if order not in orders:
            orders.add(order)
            original = document["resources"][0]["spec"]
            yield {"resources": [
                {"spec": {key: original[key] for key in order}, "kind": "app"},
                document["resources"][1],
            ]}
