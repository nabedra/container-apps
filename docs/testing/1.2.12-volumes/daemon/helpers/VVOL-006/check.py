"""VVOL-006: each version runs with its own volumes. python3 check.py BINARY OUT [--control]"""
import json
import sys
import threading
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from kit import disk, folder, main, moment, say, until  # noqa: E402

SENTENCES = {
    "1": "After each event every pod starts with the volume of its own version and every earlier line",
    "2": "At most 90 s after each event as many pods of each version are ready as before",
    "3": "No line of one version in the folder of the other",
    "4": "After going on to everybody the new version still has its folder with every line",
}
ROUTE = {"routes": [{"domain": "steps.test", "https": False}], "rollout": {"steps": [50], "wait": None, "keep": 15000}}


STEADY = 5  # seconds; the version that fails exits after 1
FAILED = {("slot", 2), ("slotdisk", 2)}


class Steady:
    """(2) says "ready". Here a pod is ready once it has been so without a break for more than STEADY seconds, in one container. The
    rule is the same for every version and app, before and after each event. A pod that exits after 1 s and is started again and
    again is `ready` for that second, and the moment of looking would decide. By the rule it counts as 0, and one that does stay
    ready is seen by `longest`. Every look is in steady.jsonl."""

    def __init__(self, kit, apps):
        self.kit, self.apps = kit, apps
        self.since, self.longest = {}, {}  # (app, generation, slot) -> ready since; (app, generation) -> seconds
        self.now, self.at = Counter(), 0.0  # how many pods of each version, and when that look began
        threading.Thread(target=self._follow, daemon=True).start()

    def _look(self):
        """{(app, generation, slot): when its container started} of the pods that are ready and have a container that runs."""
        found = {}
        for a in self.apps:
            status, text = self.kit.request("GET", f"/v3/apps/{a}/pods", timeout=3)
            if status != 200 or not self.kit.up.is_set():
                return {}
            runs = {(v, name.split("-main-")[1].split("-")[0]): moment(at) for _, name, v, at in self.kit.of(a)}
            for p in json.loads(text)["items"]:
                began = runs.get((f"v{p['generation']}", str(p["slot"])))
                if p["ready"] and began:
                    found[a, p["generation"], str(p["slot"])] = began
        return found

    def _follow(self):
        with open(self.kit.out / "steady.jsonl", "a") as f:
            while not self.kit.stop:
                t = time.time()
                try:
                    found = self._look()
                except Exception as e:  # the machine is off or on its way
                    found = {}
                    f.write(json.dumps({"t": t, "error": str(e)[:200]}) + "\n")
                self.since = {k: max(began, self.since.get(k, t)) for k, began in found.items()}
                for k, since in self.since.items():
                    self.longest[k[:2]] = max(self.longest.get(k[:2], 0), t - since)
                self.now, self.at = Counter(k[:2] for k, since in self.since.items() if t - since > STEADY), t
                f.write(json.dumps({"t": t, "ready": [[*k, round(t - s, 1)] for k, s in self.since.items()]}) + "\n")
                f.flush()
                time.sleep(0.2)

    def failed(self):
        """No pod of a version that failed was ever ready for longer, from its deploy to the last event."""
        long = {k: round(self.longest.get(k, 0), 1) for k in sorted(FAILED)}
        self.kit.check("2", f"no pod of a failed version stays ready for more than {STEADY} s", max(long.values()) <= STEADY, long)


def event(kit, apps, steady, before, what, doing, slots=None):
    """`doing` brings the containers down and returns (mark, the moment to count from)."""
    mark, since = doing()
    done = time.time()  # a look from before may still show the pods from before
    _, at = until("as many pods as before", lambda: steady.at > done and steady.now == before, 120)
    kit.check("2", f"{what}: ready again", at and at - since <= 90,
              f"{at and round(at - since, 1)} s, {dict(steady.now)} of {dict(before)}")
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
    steady = Steady(kit, apps)
    say("version 1:", until("version 1 is ready", lambda: steady.now.total() == (3 if control else 5), 120)[0])
    time.sleep(6)
    kit.deploy(*([] if control else [steps("v2", "new")]), slot("v2", {}, True), slotdisk("v2", {}, True))
    failed = lambda a: kit.call("GET", f"/v3/apps/{a}/status", ok=False)  # noqa: E731
    until("both new versions failed", lambda: all("failed" in str(failed(a)) for a in ("slot", "slotdisk")), 240, 1)
    if not control:
        until("version 2 of steps", lambda: steady.now["steps", 1] + steady.now["steps", 2] == 4, 90)
    time.sleep(8)
    before = steady.now
    keep = {("slot", 1): 2, ("slotdisk", 1): 1, **({} if control else {("steps", 1): 2, ("steps", 2): 2})}
    kit.check("2", "the state to keep: 2 pods of each version of `steps`, of `slot` 2 and 0, of `slotdisk` 1 and 0",
              before == keep, dict(before))

    def machine():
        kit.power("stop")
        mark = kit.mark()
        return mark, kit.boot()[1]

    event(kit, apps, steady, before, "the machine is stopped and started", machine)
    if control:
        return steady.failed()
    time.sleep(6)

    def containers():
        kit.m("systemctl", "stop", "nca")
        kit.m("sh", "-c", "docker kill $(docker ps -q --filter name=^nca-)")
        time.sleep(1.5)
        mark = kit.mark()
        kit.m("sh", "-c", "umount /var/lib/nca/volumes/_mounts/*/")
        kit.m("systemctl", "start", "nca")
        return mark, kit.answering()

    event(kit, apps, steady, before, "daemon off, containers killed, volumes unmounted", containers)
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

    event(kit, apps, steady, before, "a failed health check of version 1", health, {("steps", "v1")})
    time.sleep(6)
    steady.failed()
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
