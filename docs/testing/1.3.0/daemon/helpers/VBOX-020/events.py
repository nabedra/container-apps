"""Compare the public sandbox events with the transitions the check caused.

check.py imports this. The comparison needs no cluster, so a saved run can be judged again:

    python3 events.py RUN_OUTPUT

A cause is one request of the check: the sandbox, the wall clock before the request and after its
answer, and the steps the request must have produced. The steps come from the plan of the check
and from the answers of the sandbox routes, never from the event log.
"""
import json
import sys

HOST = "0000000000000001"
# What the API reference promises for each payload. Anything else is a leak.
SANDBOX = {"id", "name", "labels", "machine", "state", "incarnation", "cpu", "memory", "disk"}
SAVED = {"id", "name", "labels", "snapshot", "snapshot_id", "size"}
DISK = {"id", "name", "labels"}
KEYS = {"sandbox.saved": SAVED, "sandbox.snapshot_removed": DISK, "sandbox.snapshot_lost": DISK}
CLOCK = 100  # ms. Both clocks are the host's. A request lasts from 10 ms to several seconds.


def problems(public, causes):
    """Every difference between the public sandbox events and the caused transitions."""
    found = []
    ids = [e["id"] for e in public]
    if ids != sorted(set(ids)):
        found.append("event IDs do not increase")
    expected, seen = {}, {}
    for cause in causes:
        for step in cause["steps"]:
            expected.setdefault(step["data"]["id"], []).append((step, cause))
    for event in public:
        seen.setdefault(event["data"].get("id"), []).append(event)
    for who in sorted(set(expected) | set(seen), key=str):
        want, got = expected.get(who, []), seen.get(who, [])
        kinds = [s["type"] for s, _ in want], [e["type"] for e in got]
        if kinds[0] != kinds[1]:
            found.append(f"{who} caused {kinds[0]} but shows {kinds[1]}")
            continue
        last = 0
        for (step, cause), event in zip(want, got):
            data = event["data"]
            label = f"{who} {event['type']}"
            if set(data) != KEYS.get(event["type"], SANDBOX):
                found.append(f"{label} has the fields {sorted(data)}")
            wrong = [k for k, v in step["data"].items() if data.get(k, "missing") != v]
            if wrong:
                found.append(f"{label} differs in {wrong}")
            if not cause["begin"] - CLOCK <= event["timestamp"] <= cause["end"] + CLOCK:
                found.append(f"{label} is outside its request")
            if data.get("incarnation", last) < last:
                found.append(f"{label} goes back to an earlier incarnation")
            last = data.get("incarnation", last)
    return found


def controls(public, causes):
    """Spoil the transcript in one place at a time. Return {spoiling: (tried, noticed)}."""
    def edit(i, **fields):
        return public[:i] + [dict(public[i], **fields)] + public[i + 1:]

    def data(i, **fields):
        return edit(i, data=dict(public[i]["data"], **fields))

    every = range(len(public))
    states = [i for i in every if "state" in public[i]["data"]]
    # Swap neighbours of one sandbox and keep the IDs in order, so only the order of the types is wrong.
    pairs = [(i, j) for i in every for j in every if i < j
             and public[i]["data"]["id"] == public[j]["data"]["id"] and public[i]["type"] != public[j]["type"]
             and not any(public[k]["data"]["id"] == public[i]["data"]["id"] for k in range(i + 1, j))]

    def swap(i, j):
        rows = list(public)
        rows[i], rows[j] = dict(public[j], id=public[i]["id"]), dict(public[i], id=public[j]["id"])
        return rows

    spoiled = {
        "one event removed": [public[:i] + public[i + 1:] for i in every],
        "one event twice": [public[:i + 1] + [dict(public[i], id=public[i]["id"])] + public[i + 1:] for i in every],
        "two events swapped": [swap(i, j) for i, j in pairs],
        "another type": [edit(i, type="sandbox.waking") for i in every],
        "another state": [data(i, state="asleep" if public[i]["data"]["state"] != "asleep" else "running")
                          for i in states],
        "another machine": [data(i, machine="0000000000000003") for i in states],
        "another labels value": [data(i, labels={"suite": "other"}) for i in every],
        "one hour late": [edit(i, timestamp=public[i]["timestamp"] + 3_600_000) for i in every],
        "one private field": [data(i, ip="100.64.0.9") for i in every],
    }
    return {name: (len(rows), sum(bool(problems(r, causes)) for r in rows)) for name, rows in spoiled.items()}


def judge(public, causes):
    """Print the comparison and its controls. Return the labels that failed."""
    faults = []
    found = problems(public, causes)
    steps = sum(len(c["steps"]) for c in causes)
    print("caused transitions", steps, "public sandbox events", len(public), "differences", len(found))
    for line in found:
        print("difference", line)
    if found or not steps:
        # Every spoiled copy would differ too, so the controls say nothing here.
        return ["events against transitions"]
    for name, (tried, noticed) in controls(public, causes).items():
        print("control", name, "noticed", noticed, "of", tried)
        if not tried or tried != noticed:
            faults.append("control " + name)
    return faults


if __name__ == "__main__":
    rows = {"public": [], "cause": []}
    for text in open(sys.argv[1], encoding="utf-8"):
        kind, _, rest = text.partition(" ")
        if kind in rows and rest.startswith("{"):
            rows[kind].append(json.loads(rest))
    failed = judge(rows["public"], rows["cause"])
    print("failed", failed)
    sys.exit(bool(failed))
