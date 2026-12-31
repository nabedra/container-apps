"""Holds the usage records that the receiver got against the event log. usage(...) returns {sentence: (held, detail)}."""
import json

TOLERANCE = 25  # ms for each pod interval or slot, as in VUSE-001
KEYS = ("pod_ms", "cpu_reserved_core_ms", "memory_reserved_mib_ms")


def read(path):
    """Every request of the receiver, and the records of each batch once, in order of the batches."""
    rows = [json.loads(line) for line in open(path) if line.strip()]
    batches = {}
    for row in rows:
        body = json.loads(row["body"])
        if ".test." not in body["id"]:
            batches.setdefault(body["id"], body)
    return rows, dict(sorted(batches.items(), key=lambda b: int(b[0].rsplit(".", 1)[1])))


def lives(events):
    """{app: [(pod, slot, machine, placed, stopped or None)]} from the event log."""
    pods = {}
    for e in events:
        data = e.get("data") or {}
        if e["type"] == "pod.scheduled":
            pods[data["pod_id"]] = [data.get("app_id"), data["pod_id"], data.get("machine_id"), e["timestamp"], None]
        elif e["type"] == "pod.stopped" and data.get("pod_id") in pods and pods[data["pod_id"]][4] is None:
            pods[data["pod_id"]][4] = e["timestamp"]
    found = {}
    for app, *rest in pods.values():
        found.setdefault(app, []).append(rest)
    return found


def usage(path, events, reserved, labels, slots, counters, read_at):
    """reserved: {app: (cores, MiB)}. labels: {machine: its labels}. slots: {volume: (MiB, [(machine, placed)])}.
    counters: {app: [CPU ms of each container]}, read at `read_at`."""
    rows, batches = read(path)
    records = [r for b in batches.values() for r in b["records"]]
    out = {}
    bad = [r["sdk_error"] for r in rows if not (r["signature_ok"] and r["sdk_verify"])]
    out["every batch has a good signature"] = not bad and bool(rows), f"{len(rows)} requests, {len(bad)} bad {bad[:2]}"
    numbers = [int(b.rsplit(".", 1)[1]) for b in batches]
    gaps = sorted(set(range(numbers[0], numbers[-1] + 1)) - set(numbers)) if numbers else ["no batch"]
    out["no batch is missing"] = not gaps, f"{len(batches)} batches, {numbers[:1]} to {numbers[-1:]}, missing {gaps[:5]}"
    contents = {}
    for r in rows:
        contents.setdefault(json.loads(r["body"])["id"], set()).add(r["sha256"])
    twice = [b for b, c in contents.items() if len(c) > 1]
    out["no batch has two contents"] = not twice, f"{len(rows) - len(contents)} sent again, with other bytes {twice[:3]}"

    series, breaks = {}, []
    for r in records:
        series.setdefault((r["kind"], r["resource_id"], json.dumps(r["labels"], sort_keys=True),
                           json.dumps(r["machine_labels"], sort_keys=True)), []).append(r)
    for key, rs in series.items():
        breaks += [(key[0], key[1], a["end"], b["start"]) for a, b in zip(rs, rs[1:]) if a["end"] != b["start"]]
    out["each record starts where the one before ended"] = not breaks, \
        f"{len(records)} records of {len(series)} series, breaks {breaks[:4]}"

    pods, wrong, most, intervals, table = lives(events), [], {k: (0, "") for k in KEYS}, 0, []
    running = [p[0] for app in pods.values() for p in app if p[3] is None]
    out["every pod has stopped"] = not running, f"still there: {running[:4]}"
    for app in sorted(set(pods) | {r["resource_id"] for r in records if r["kind"] == "app"}):
        mine = [p for p in pods.get(app, []) if p[3] is not None]
        intervals += len(mine)
        placed = sum(p[3] - p[2] for p in mine)
        cores, mib = reserved.get(app, (0, 0))
        got = {k: sum(r["usage"].get(k, 0) for r in records if r["kind"] == "app" and r["resource_id"] == app) for k in KEYS}
        for key, factor in zip(KEYS, (1, cores, mib)):
            diff, allowed = got[key] - placed * factor, max(len(mine) * TOLERANCE * factor, 1)
            if abs(diff) > allowed:
                wrong.append((app, key, round(diff), round(allowed)))
            if factor and abs(diff / factor) > abs(most[key][0]):
                most[key] = round(diff / factor, 1), app
        table.append((app, len(mine), placed, got["pod_ms"], got["pod_ms"] - placed))
    out["the time and the reserved CPU and memory of each app are those of the event log"] = not wrong and intervals > 0, \
        f"{len(table)} apps, {intervals} pod intervals; largest difference in ms of pod time {most}; outside {wrong[:6]}"

    wrong, table2 = [], []
    for volume, (mib, homes) in sorted(slots.items()):
        mine = [r for r in records if r["kind"] == "volume" and r["resource_id"] == volume]
        want = 0
        for at, placed in homes:
            ends = [r["end"] for r in mine if r["machine_labels"] == labels.get(at, {})] or [r["end"] for r in mine] or [placed]
            want += (max(ends) - placed) * mib
        got = sum(r["usage"].get("disk_mib_ms", 0) for r in mine)
        table2.append((volume, len(homes), mib, round((got - want) / mib)))
        if abs(got - want) > TOLERANCE * mib * len(homes) or not mine:
            wrong.append((volume, got, want))
    out["the disk time of each volume is its size from its placement on"] = not wrong and bool(slots), \
        f"(volume, slots, MiB, difference in ms) {table2}; outside {wrong}"

    for app, ms in counters.items():
        used = sum(r["usage"].get("cpu_used_core_ms", 0) for r in records
                   if r["kind"] == "app" and r["resource_id"] == app and r["end"] <= read_at)
        out[f"the CPU used by {app} is at most what its containers counted"] = 0 < used <= sum(ms) + TOLERANCE * len(ms), \
            f"{used} of {round(sum(ms))} ms in {len(ms)} containers, {round(100 * used / sum(ms), 1)}% of it"
    return out, table
