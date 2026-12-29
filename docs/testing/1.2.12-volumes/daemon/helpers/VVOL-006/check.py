"""VVOL-006: each version runs with its own volumes. python3 check.py BINARY OUT [--control]"""
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from kit import disk, folder, main, say, until  # noqa: E402

SENTENCES = {
    "1": "After each event every pod starts with the volume of its own version and every earlier line",
    "2": "At most 90 s after each event as many pods of each version are ready as before",
    "3": "No line of one version in the folder of the other",
    "4": "After going on to everybody the new version still has its folder with every line",
}
ROUTE = {"routes": [{"domain": "steps.test", "https": False}], "rollout": {"steps": [50], "wait": None, "keep": 15000}}


def ready(kit, apps):
    """How many pods of each version are ready. The new version of `slot` and `slotdisk` exits after 1 s and is started again and
    again, and its pod is ready for that second, so it is not counted: which moment is looked at would decide."""
    return Counter((a, p["generation"]) for a in apps for p in kit.pods(a) if p["ready"] and (a == "steps" or p["generation"] == 1))


def event(kit, apps, before, what, doing, slots=None):
    """`doing` brings the containers down and returns (mark, the moment to count from)."""
    mark, since = doing()
    new = 1 if slots is not None else before.total()  # containers that must have started since: the API may show `ready` from before
    again = lambda: sum(t > mark[2] for ts in kit.started().values() for t in ts) >= new and ready(kit, apps) >= before  # noqa: E731
    _, at = until("as many pods as before", again, 120)
    kit.check("2", f"{what}: ready again", at and at - since <= 90,
              f"{at and round(at - since, 1)} s, {dict(ready(kit, apps))} of {dict(before)}")
    expected = {(a, v) for a in apps for v in (("v1", "v2") if a == "steps" else ("v1",))} if slots is None else slots
    until("their start lines", lambda: expected <= {(s.app, s.version) for s in kit.starts[mark[0]:]}, 20)
    time.sleep(2)
    # a failed version 2 of `slot` and `slotdisk` has no volume: PATHS is empty, so it writes no START line
    starts = [s for s in kit.starts[mark[0]:] if s.app in apps]
    bad = [b for b in (kit.good(s, mark) for s in starts) if b]
    count = Counter((s.app, s.version) for s in starts)
    enough = all(count[k] >= n for k, n in expected_counts(expected, slots).items())
    kit.check("1", f"{what}: each start on its own volume with everything", not bad and enough, "; ".join(bad[:4]) or dict(count))
    source(kit, starts, what)


def expected_counts(expected, slots):
    return {k: 1 if slots is not None or k[0] == "slotdisk" else 2 for k in expected}


def source(kit, starts, what):
    """The folder is that of the version, by its ID in the source of the mount."""
    ids = {v["name"]: v["volume_id"] for v in kit.volumes("steps")}
    wrong = [f"{s.name} has {s.source}" for s in starts if s.app == "steps"
             and ids.get({"v1": "old", "v2": "new"}[s.version], "?") not in s.source]
    if any(s.app == "steps" for s in starts):
        kit.check("1", f"{what}: `old` for version 1 and `new` for version 2", not wrong, "; ".join(wrong) or "right")


def run(kit, control):
    apps = ["slot", "slotdisk"] if control else ["steps", "slot", "slotdisk"]
    steps = lambda v, name: kit.writer("steps", {"/files": folder(name)}, v, size=1, scale=2, web=True, **ROUTE)  # noqa: E731
    slot = lambda v, vol, bad: kit.writer("slot", vol, v, size=1, scale=2, bad=bad)  # noqa: E731
    slotdisk = lambda v, vol, bad: kit.writer("slotdisk", vol, v, size=1, bad=bad)  # noqa: E731
    kit.deploy(*([] if control else [steps("v1", "old")]), slot("v1", {"/files": folder("oldslot")}, False),
               slotdisk("v1", {"/files": disk("olddisk")}, False))
    say("version 1:", until("version 1 is ready", lambda: sum(ready(kit, apps).values()) == (3 if control else 5), 120)[0])
    time.sleep(6)
    kit.deploy(*([] if control else [steps("v2", "new")]), slot("v2", {}, True), slotdisk("v2", {}, True))
    failed = lambda a: kit.call("GET", f"/v3/apps/{a}/status", ok=False)  # noqa: E731
    until("both new versions failed", lambda: all("failed" in str(failed(a)) for a in ("slot", "slotdisk")), 240, 1)
    if not control:
        until("version 2 of steps", lambda: ready(kit, ["steps"]).total() == 4, 90)
    time.sleep(8)
    before = ready(kit, apps)
    kit.check("2", "the state to keep: 2 pods of each version of `steps`, 2 of `slot`, 1 of `slotdisk`",
              sorted(before.values()) == ([1, 2] if control else [1, 2, 2, 2]), dict(before))

    def machine():
        kit.power("stop")
        mark = kit.mark()
        return mark, kit.boot()[1]

    event(kit, apps, before, "the machine is stopped and started", machine)
    if control:
        return
    time.sleep(6)

    def containers():
        kit.m("systemctl", "stop", "nca")
        kit.m("sh", "-c", "docker kill $(docker ps -q --filter name=^nca-)")
        time.sleep(1.5)
        mark = kit.mark()
        kit.m("sh", "-c", "umount /var/lib/nca/volumes/_mounts/*/")
        kit.m("systemctl", "start", "nca")
        return mark, kit.answering()

    event(kit, apps, before, "daemon off, containers killed, volumes unmounted", containers)
    time.sleep(6)

    def health():
        cid = next(c[0] for c in kit.of("steps") if c[2] == "v1")
        old = next(v for v in kit.volumes("steps") if v["name"] == "old")
        kit.m("umount", "-l", kit.folder_of(old))
        mark = kit.mark()
        kit.m("docker", "exec", cid, "pkill", "httpd")
        since = time.time()
        until("the restart of that pod", lambda: kit.after(mark, "steps", "v1"), 120)
        return mark, since

    event(kit, apps, before, "a failed health check of version 1", health, {("steps", "v1")})
    time.sleep(6)
    mixed = [(s.name, s.by) for s in kit.starts if s.app == "steps" and s.by not in ("", s.version)]
    seen = {}
    for cid, name, v, _ in kit.of("steps"):
        seen[name] = kit.m("docker", "exec", cid, "sh", "-c", "cut -d' ' -f2 /files/*.log | sort -u").split()
        if seen[name] != [v]:
            mixed.append((name, seen[name]))
    kit.check("3", "each folder holds lines of its version only", not mixed and len(seen) == 4, mixed or seen)
    kit.call("POST", "/v3/apps/steps:promote", {"to": 100})
    until("only version 2 runs", lambda: {c[2] for c in kit.of("steps")} == {"v2"}, 180, 1)
    time.sleep(3)
    new = {v["name"]: v["volume_id"] for v in kit.volumes("steps")}.get("new", "?")
    now = kit.of("steps")
    for cid, name, v, _ in now:
        slot_ = name.split("-main-")[1].split("-")[0]
        text = kit.m("docker", "exec", cid, "sh", "-c", f"grep ' /files ' /proc/mounts; awk '$1!=NR{{b=1}} END{{print NR, b?\"gap\":\"whole\"}}' /files/steps-{slot_}.log")
        had = max(n for n, ver, *_ in kit.wrote[("steps", slot_, "/files")] if ver == "v2")
        lines, whole = text.splitlines()[-1].split()
        kit.check("4", f"{name} has `new` with everything", v == "v2" and new in text and whole == "whole" and int(lines) >= had,
                  f"{text.splitlines()[0].split()[0]} {lines} lines (said {had}) {whole}")
    if len(now) != 2:
        kit.check("4", "2 pods of version 2", False, len(now))


if __name__ == "__main__":
    main(run, SENTENCES, ("1",), 1, "v006")
