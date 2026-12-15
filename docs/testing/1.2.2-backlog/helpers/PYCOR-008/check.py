#!/usr/bin/env python3
"""PYCOR-008: to_dict writes the canonical wire form (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record, not from the SDK source: the table below holds, for each of 70
values, the spelling the caller gives and the wire value the record demands (integer milliseconds,
integer bytes, cores, and the exact text of image references, schedules and price decimals).
Reading table: Handler.timeout and Cron.timeout are Job.timeout, PodSpec.cpu/memory are the flat
reserved_cpu/reserved_memory of App and Job, a Duration/Timeout also takes numeric seconds.

  Phase A (in process): each of the 70 values is found in the resource's ``to_dict()`` with the
     exact type and value of the table; every resource round-trips (``from_dict(x.to_dict()) == x``,
     also through a JSON text); "300s" reads back as "5m" and "0.5Gi" as "512Mi".
  Phase B (scripted HTTPS endpoint, shared/endpoint.py): one ``cluster.deploy`` of resources holding
     all 70 values; the body the endpoint logged is parsed from its bytes, each of the 70 values is
     found in it with the table's type and value, and every spec of the body equals the ``to_dict()``
     of the resource it came from.
Exit 0 when all hold.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()

DIGEST = "sha256:" + "0123456789abcdef" * 4
IMAGES = [
    "nginx", "nginx:1.27", "library/nginx", "acme/api", "acme/api:v2", "docker.io/library/nginx:latest",
    "docker.io/acme/api:1.0.0", "ghcr.io/acme/web:3", "ghcr.io/acme/web", "registry.example.com/acme/web:3",
    "registry.example.com:5000/acme/web", f"reg:5000/a/b:v1@{DIGEST}", "localhost/app", "localhost:5000/app:dev",
    "10.0.0.5:5000/team/app:v2", "registry.example.com/a/b/c/d/e:1.2.3", f"nginx@{DIGEST}", f"acme/api@{DIGEST}",
    f"ghcr.io/acme/web:3@{DIGEST}", "Registry.Example.COM/acme/web:3", "index.docker.io/library/nginx",
    "123456789012.dkr.ecr.eu-west-1.amazonaws.com/web:3", "quay.io/org/sub-name/app_name:v1.0-rc.1",
    "my-registry.internal:443/x", "nginx:latest", "busybox:1.36.1-musl", "registry-1.docker.io/library/nginx:1.27",
    "gcr.io/project-id/image.name:tag_1", "a/b", f"localhost:5000/a/b/c@{DIGEST}",
]
assert len(IMAGES) == 30 and len(set(IMAGES)) == 30

# -- the table: id -> (kind, field, given, wire value the record demands) -----------------------------
ROWS = {}   # id -> dict
ORDER = []  # ids in order


def row(rid, kind, field, given, expected, resource, path, readback=None):
    assert rid not in ROWS
    ROWS[rid] = dict(id=rid, kind=kind, field=field, given=given, expected=expected, resource=resource, path=path,
                     readback=readback)
    ORDER.append(rid)


for n, ref in enumerate(IMAGES, 1):
    job = n > 24
    row(f"I{n:02d}", "image", "Job.image" if job else "App.image", ref, ref, f"{'imgj' if job else 'img'}-{n:02d}",
        ("image",))
# durations (integer milliseconds): given, ms, the spelling it reads back as (only the two of the record are asserted)
for rid, field, given, ms, res, path, back in [
    ("D01", "Job.timeout", "250ms", 250, "jt-1", ("timeout",), "250ms"),
    ("D02", "Job.timeout", "30s", 30_000, "jt-2", ("timeout",), "30s"),
    ("D03", "Job.timeout", "300s", 300_000, "jt-3", ("timeout",), "5m"),
    ("D04", "Job.timeout", "2d", 172_800_000, "jt-4", ("timeout",), "2d"),
    ("D13", "Job.timeout", 45, 45_000, "jt-5", ("timeout",), "45s"),
    ("D14", "Job.timeout", 1.5, 1_500, "jt-6", ("timeout",), "1500ms"),
    ("D05", "Autoscale.scale_up_cooldown", "250ms", 250, "as-1", ("scale", "scale_up_cooldown"), "250ms"),
    ("D06", "Autoscale.scale_up_cooldown", "45s", 45_000, "as-2", ("scale", "scale_up_cooldown"), "45s"),
    ("D07", "Autoscale.scale_down_cooldown", "5m", 300_000, "as-3", ("scale", "scale_down_cooldown"), "5m"),
    ("D08", "Autoscale.scale_down_cooldown", "36h", 129_600_000, "as-4", ("scale", "scale_down_cooldown"), "36h"),
    ("D09", "Metric.custom max_age", "1500ms", 1_500, "mx", ("scale", "rules", 0, "max_age"), "1500ms"),
    ("D10", "Metric.custom max_age", "90s", 90_000, "mx", ("scale", "rules", 1, "max_age"), "90s"),
    ("D11", "Metric.custom max_age", "2h", 7_200_000, "mx", ("scale", "rules", 2, "max_age"), "2h"),
    ("D12", "Metric.custom max_age", "1d", 86_400_000, "mx", ("scale", "rules", 3, "max_age"), "1d"),
]:
    row(rid, "duration", field, given, ms, res, path, back)
# sizes (integer bytes)
for rid, field, given, size, res, path, back in [
    ("S01", "reserved_memory", "512Mi", 536_870_912, "rm-1", ("reserved_memory",), "512Mi"),
    ("S02", "reserved_memory", "0.5Gi", 536_870_912, "rm-2", ("reserved_memory",), "512Mi"),
    ("S03", "reserved_memory", "1G", 1_000_000_000, "rm-3", ("reserved_memory",), "1000000000"),
    ("S04", "reserved_memory", "8Gi", 8_589_934_592, "rm-4", ("reserved_memory",), "8Gi"),
    ("S05", "max_memory", "1.5Gi", 1_610_612_736, "rm-1", ("max_memory",), "1536Mi"),
    ("S06", "max_memory", "16Gi", 17_179_869_184, "rm-2", ("max_memory",), "16Gi"),
    ("S07", "max_memory", 3_221_225_472, 3_221_225_472, "rm-3", ("max_memory",), "3Gi"),
    ("S08", "Volume.size", "50Gi", 53_687_091_200, "vols", ("volumes", "/data1", "size"), "50Gi"),
    ("S09", "Volume.size", "100G", 100_000_000_000, "vols", ("volumes", "/data2", "size"), "100000000000"),
    ("S10", "Volume.size", "2Ti", 2_199_023_255_552, "vols", ("volumes", "/data3", "size"), "2Ti"),
]:
    row(rid, "size", field, given, size, res, path, back)
# CPU (cores)
for rid, field, given, cores, res, path in [
    ("C01", "reserved_cpu", 0.25, 0.25, "cpu-1", ("reserved_cpu",)),
    ("C02", "reserved_cpu", 2, 2, "cpu-2", ("reserved_cpu",)),
    ("C03", "reserved_cpu", 0.001, 0.001, "cpu-3", ("reserved_cpu",)),
    ("C04", "max_cpu", 0.5, 0.5, "cpu-1", ("max_cpu",)),
    ("C05", "max_cpu", 4, 4, "cpu-2", ("max_cpu",)),
    ("C06", "max_cpu", 1.5, 1.5, "cpu-3", ("max_cpu",)),
]:
    row(rid, "cpu", field, given, cores, res, path)
# schedules (text as given)
for rid, given, res in [("H01", "0 3 * * *", "sc-1"), ("H02", "5m", "sc-2"), ("H03", "0   3 * * *", "sc-3"),
                        ("H04", "300s", "sc-4")]:
    row(rid, "schedule", "Job.schedule", given, given, res, ("schedule",))
# price decimals (text as given)
for rid, field, given, rule, key in [
    ("P01", "Price.cpu_core_hour", "0.012", 0, "cpu_core_hour"), ("P02", "Price.memory_gib_hour", "0.0016", 0, "memory_gib_hour"),
    ("P03", "Price.disk_gib_month", "0", 0, "disk_gib_month"), ("P04", "Price.cpu_core_hour", "0.040", 1, "cpu_core_hour"),
    ("P05", "Price.memory_gib_hour", "0.0050", 1, "memory_gib_hour"), ("P06", "Price.disk_gib_month", "0.10", 1, "disk_gib_month"),
]:
    row(rid, "decimal", field, given, given, "prices", ("rules", rule, key))
assert len(ORDER) == 70, len(ORDER)
G = {rid: r["given"] for rid, r in ROWS.items()}

# -- the resources ---------------------------------------------------------------------------------
KIND_OF = {"App": "app", "Job": "job", "PriceSheet": "prices"}


def build():
    """Fresh resources: {resource id: object}, in deploy order."""
    out = {}
    for n in range(1, 25):
        out[f"img-{n:02d}"] = nca.App(f"img-{n:02d}", image=G[f"I{n:02d}"])
    for n in range(25, 31):
        out[f"imgj-{n:02d}"] = nca.Job(f"imgj-{n:02d}", image=G[f"I{n:02d}"])
    for i, rid in enumerate(("D01", "D02", "D03", "D04", "D13", "D14"), 1):
        out[f"jt-{i}"] = nca.Job(f"jt-{i}", image="busybox", timeout=G[rid])
    for i, (rid, key) in enumerate((("D05", "scale_up_cooldown"), ("D06", "scale_up_cooldown"),
                                    ("D07", "scale_down_cooldown"), ("D08", "scale_down_cooldown")), 1):
        out[f"as-{i}"] = nca.App(f"as-{i}", image="nginx", scale=nca.Autoscale(min=1, max=3, **{key: G[rid]}))
    out["mx"] = nca.App("mx", image="nginx", scale=nca.Autoscale(min=1, max=5, rules=[
        nca.Metric.custom(f"queue{i}", target=10, aggregation="total", source="external", max_age=G[rid])
        for i, rid in enumerate(("D09", "D10", "D11", "D12"))]))
    out["rm-1"] = nca.App("rm-1", image="nginx", reserved_memory=G["S01"], max_memory=G["S05"])
    out["rm-2"] = nca.App("rm-2", image="nginx", reserved_memory=G["S02"], max_memory=G["S06"])
    out["rm-3"] = nca.App("rm-3", image="nginx", reserved_memory=G["S03"], max_memory=G["S07"])
    out["rm-4"] = nca.App("rm-4", image="nginx", reserved_memory=G["S04"])
    out["vols"] = nca.App("vols", image="nginx", volumes={
        f"/data{i}": nca.Volume(f"v{i}", type="persistent", size=G[rid]) for i, rid in enumerate(("S08", "S09", "S10"), 1)})
    out["cpu-1"] = nca.App("cpu-1", image="nginx", reserved_cpu=G["C01"], max_cpu=G["C04"])
    out["cpu-2"] = nca.App("cpu-2", image="nginx", reserved_cpu=G["C02"], max_cpu=G["C05"])
    out["cpu-3"] = nca.App("cpu-3", image="nginx", reserved_cpu=G["C03"], max_cpu=G["C06"])
    for i, rid in enumerate(("H01", "H02", "H03", "H04"), 1):
        out[f"sc-{i}"] = nca.Job(f"sc-{i}", image="busybox", schedule=G[rid])
    out["prices"] = nca.PriceSheet(currency="USD", basis="used", rules=[
        nca.Price(match={"tier": "gpu"}, cpu_core_hour=G["P01"], memory_gib_hour=G["P02"], disk_gib_month=G["P03"]),
        nca.Price(cpu_core_hour=G["P04"], memory_gib_hour=G["P05"], disk_gib_month=G["P06"])])
    return out


def attr(resource, rid):
    """The spelling a value reads back as on the object (durations and sizes only)."""
    path = ROWS[rid]["path"]
    if path[0] == "scale" and path[1] == "rules":
        return resource.scale.rules[path[2]].max_age
    if path[0] == "scale":
        return getattr(resource.scale, path[1])
    if path[0] == "volumes":
        return resource.volumes[path[1]].size
    return getattr(resource, path[0])


def dig(data, path):
    for step in path:
        data = data[step]
    return data


def exact(kind, got, want):
    """The record's demand for one wire value, with its type."""
    if kind in ("duration", "size"):
        return type(got) is int and got == want
    if kind == "cpu":
        return type(got) in (int, float) and got == want and got != want * 1000
    return type(got) is str and got == want


def tree_hash(src: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-008"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    print(f"sdk {nca.__version__} from {src} tree sha256 {tree_hash(src)}")
    counts = {"A": 0, "B": 0}

    def fail(phase, row, why):
        counts[phase] += 1
        print(f"FAIL {phase} {row}: {why}")

    kinds = {k: sum(1 for r in ROWS.values() if r["kind"] == k) for k in ("image", "duration", "size", "cpu", "schedule", "decimal")}
    print(f"table: {len(ROWS)} values {kinds}")

    # -- phase A ------------------------------------------------------------------------------------
    try:
        resources = build()
    except Exception as exc:  # noqa: BLE001
        print(f"FAIL A construction: {type(exc).__name__}: {exc}")
        print("phase A: construction failed; phase B not run")
        print("FAIL: 1 failures")
        return 1
    dicts, sent_tsv = {}, []
    for key, res in resources.items():
        try:
            dicts[key] = res.to_dict()
        except Exception as exc:  # noqa: BLE001
            fail("A", key, f"to_dict raised {type(exc).__name__}: {exc}")
    a_ok = 0
    readbacks = {}
    for rid in ORDER:
        r = ROWS[rid]
        if r["resource"] not in dicts:
            continue
        try:
            got = dig(dicts[r["resource"]], r["path"])
        except (KeyError, IndexError, TypeError) as exc:
            fail("A", rid, f"{r['field']} not found at {r['path']}: {exc!r}")
            continue
        if exact(r["kind"], got, r["expected"]):
            a_ok += 1
        else:
            fail("A", rid, f"{r['field']} given {r['given']!r}: to_dict has {got!r} ({type(got).__name__}), "
                           f"the record demands {r['expected']!r}")
        if r["kind"] in ("duration", "size"):
            try:
                readbacks[rid] = attr(resources[r["resource"]], rid)
            except Exception as exc:  # noqa: BLE001
                readbacks[rid] = f"{type(exc).__name__}"
    for rid in ("D03", "S02"):  # the two spellings the record names
        want = ROWS[rid]["readback"]
        if readbacks.get(rid) != want:
            fail("A", rid, f"{ROWS[rid]['given']!r} reads back as {readbacks.get(rid)!r}, the record demands {want!r}")
    trips = 0
    for key, res in resources.items():
        if key not in dicts:
            continue
        try:
            back = type(res).from_dict(dicts[key])
            again = type(res).from_dict(json.loads(json.dumps(dicts[key])))
            if back != res or again != res or back.to_dict() != dicts[key]:
                fail("A", key, f"from_dict(to_dict()) is not equal to the original (object {back == res}, "
                               f"through JSON text {again == res}, to_dict again {back.to_dict() == dicts[key]})")
            else:
                trips += 1
            for rid in readbacks:
                if ROWS[rid]["resource"] == key and attr(back, rid) != attr(res, rid):
                    fail("A", rid, f"reads back as {attr(back, rid)!r} after the round trip, {attr(res, rid)!r} before")
        except Exception as exc:  # noqa: BLE001
            fail("A", key, f"round trip raised {type(exc).__name__}: {exc}")
    print(f"phase A: {a_ok} of {len(ROWS)} values exact in to_dict(), {trips} of {len(resources)} resources round-trip, "
          f"failures {counts['A']}")

    # -- phase B ------------------------------------------------------------------------------------
    deployment = {"id": "dep-1", "kind": "batch", "resource_id": "web", "app_id": "web", "revision": 3,
                  "action": "created", "changes": []}
    body = None
    b_ok = 0
    with Endpoint() as ep:
        ep.on("POST", "/v3/deploy", ok(deployment))
        try:
            with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
                cluster.deploy(*resources.values())
        except Exception as exc:  # noqa: BLE001
            fail("B", "deploy", f"raised {type(exc).__name__}: {exc}")
        posts = [r for r in ep.log if r.method == "POST" and r.path == "/v3/deploy"]
        if len(posts) != 1:
            fail("B", "deploy", f"the endpoint logged {len(posts)} POST /v3/deploy requests, expected 1")
        else:
            raw = posts[0].body
            body = json.loads(raw)
            print(f"phase B: POST /v3/deploy body of {len(raw)} bytes, {len(body.get('resources', []))} resources")
            (out / "body.json").write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")
            if set(body) != {"resources", "refresh_images", "dry_run", "adopt"}:
                fail("B", "envelope", f"body keys {sorted(body)}")
            specs = {}
            for entry, (key, res) in zip(body["resources"], resources.items()):
                if entry.get("kind") != KIND_OF[type(res).__name__]:
                    fail("B", key, f"kind {entry.get('kind')!r}, expected {KIND_OF[type(res).__name__]!r}")
                specs[key] = entry["spec"]
                if key in dicts and entry["spec"] != json.loads(json.dumps(dicts[key])):
                    fail("B", key, "the spec in the body differs from to_dict()")
            if len(body["resources"]) != len(resources):
                fail("B", "resources", f"{len(body['resources'])} sent, {len(resources)} given")
            for rid in ORDER:
                r = ROWS[rid]
                try:
                    got = dig(specs[r["resource"]], r["path"])
                except (KeyError, IndexError, TypeError) as exc:
                    fail("B", rid, f"{r['field']} not found in the body at {r['resource']} {r['path']}: {exc!r}")
                    continue
                if exact(r["kind"], got, r["expected"]):
                    b_ok += 1
                else:
                    fail("B", rid, f"{r['field']} given {r['given']!r}: the body has {got!r} ({type(got).__name__}), "
                                   f"the record demands {r['expected']!r}")
                sent_tsv.append((rid, r["field"], repr(r["given"]), repr(r["expected"]), repr(dig(dicts[r["resource"]], r["path"]))
                                 if r["resource"] in dicts else "", repr(got), repr(readbacks.get(rid, ""))))
        if ep.failed_connections:
            fail("B", "connections", f"{ep.failed_connections} failed: {ep.failed}")
    print(f"phase B: {b_ok} of {len(ROWS)} values exact in the body sent, failures {counts['B']}")

    with open(out / "table.tsv", "w", encoding="utf-8") as handle:
        handle.write("id\tfield\tgiven\twire value the record demands\tto_dict value\tvalue in the body sent\tread back as\n")
        for line in sent_tsv:
            handle.write("\t".join(line) + "\n")
    failures = counts["A"] + counts["B"]
    print(f"{'PASS' if not failures else 'FAIL'}: {failures} failures (A {counts['A']}, B {counts['B']})")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
