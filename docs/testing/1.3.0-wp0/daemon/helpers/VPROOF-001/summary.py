"""Print the 19th of 20 observations and reject incomplete or failed runs."""
import json
import sys

with open(sys.argv[1]) as f:
    rows = [json.loads(line) for line in f]


def group(event, gib=None, count=1):
    values = [r for r in rows if r["event"] == event and r.get("gib") == gib]
    if len(values) != count or (count > 1 and
            [r["i"] for r in values] != list(range(1, count + 1))):
        raise ValueError(f"{event} {gib} GiB: expected {count}, got {len(values)}")
    return values


def require(condition):
    if not condition:
        raise ValueError("unexpected control result or guest reply")


miss = []


def report(series, key, gib=None, gated=False):
    numbers = [r[key] for r in series]
    ordered = sorted(numbers)
    print(gib or "-", key, "first", numbers[0], "p95", ordered[18], "max", ordered[19])
    if gated and ordered[18] > 1000:
        miss.append([key, gib])


require(group("complete")[0]["failures"] == [])
require(group("host")[0]["engine"] == "cloud-hypervisor v55.0")
require(group("disk")[0]["cmp"])
control = group("missing")[0]
require(control["status"] and control["result"] == "ENOENT" and not control["disk_created"])
docker = group("docker")[0]
require([docker[key] for key in ("pid1", "service", "result", "status")] ==
        ["systemd", "active", "WP0_DOCKER_OK", "STATUS=0"])
starts = group("start", count=20)
require(all(r["reply"].startswith("Linux ") for r in starts))
report(starts, "start_ms", gated=True)

for gib in (1, 4):
    _, pid, seed, pages = group("touched", gib)[0]["reply"].split()
    require(int(pages) == 262144 * gib)
    pauses = group("pause", gib, 20)
    wakes = group("wake", gib, 20)
    children = group("child", gib, 20)
    state, seq = int(seed, 16), 0

    def step(op):
        global state, seq
        seq += 1
        state = (state * 33 + ord(op)) % (1 << 64)
        return f"OK {pid} {seq} {state:x}"

    for pause, wake, child in zip(pauses, wakes, children):
        step("f")
        old = state, seq
        require(child["reply"] == step("c") and child["verified"] == step("v"))
        state, seq = old
        require(pause["parent"] == step("p") and pause["parent_verified"] == step("v"))
        step("s")
        require(wake["reply"] == step("w") and wake["verified"] == step("v"))
    report(pauses, "pause_ms", gib, gated=gib == 1)
    report(pauses, "sleep_ms", gib)
    report(wakes, "wake_ms", gib, gated=True)

if miss:
    sys.exit(f"over 1000 ms: {miss}")
