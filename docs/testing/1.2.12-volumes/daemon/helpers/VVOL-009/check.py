"""VVOL-009: a disk that a deploy drops is unmounted before it is detached. python3 check.py BINARY OUT [--control]"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from kit import disk, main, say, sh, until  # noqa: E402

SENTENCES = {
    "1": "When the detach is asked for, the disk is mounted nowhere",
    "2": "Asked once, at most 60 s after the last container with the disk is gone, the new pod untouched",
    "3": "While the version before can run it has its disk, writes, and nobody asks to detach or delete",
    "4": "With the default: retained, no request to delete, clean, and adopted with every line",
    "5": "With `retain: false`: one request to delete after the detach, gone 60 s after its answer",
    "6": "Held by a program for 120 s: no request, the status says why and where, then asked within 60 s",
}
ROUTE = lambda app: {"routes": [{"domain": f"{app}.test", "https": False}]}  # noqa: E731


class Disk:
    def __init__(self, kit, app, retain):
        self.kit, self.app, self.retain = kit, app, retain
        self.volume = next(iter(kit.volumes(app)))["volume_id"]
        self.external, self.dev = kit.disk_of[self.volume]

    def asked(self, kind):
        return [a for a in self.kit.asked if a["type"] == "volume." + kind and a["volume_id"] == self.volume]

    def left(self, where=None):
        return self.kit.left_at(self.dev, where)

    def listed(self):
        found = self.kit.call("GET", f"/v3/volumes/{self.volume}", ok=False)
        return found if found.get("volume_id") else next((v for v in self.kit.volumes(self.app) if v["volume_id"] == self.volume), None)

    def order(self):
        """(1) for this disk: None when there is no request yet, else (right, words)."""
        asks = self.asked("detach")
        if not asks:
            return None
        at, left = asks[0]["at"], self.left()
        if left is None:
            return False, f"{self.app}: asked at {at:.2f}, still mounted"
        return left < at, f"{self.app}: asked {at - left:+.2f} s after the last sample with it mounted"


def new(kit, app, version, **more):
    return kit.writer(app, {}, version, size=0, web=True, **more)


def run(kit, control):
    keep, drop = (["d1", "d2"], ["r1", "r2"]) if control else ([f"d{n}" for n in range(1, 6)], [f"r{n}" for n in range(1, 6)])
    failing, stepping, held = ([], [], []) if control else (["df", "rf"], ["ds", "rs"], ["held"])
    apps = keep + drop + failing + stepping + held
    for app in apps:
        kit.deploy(kit.writer(app, {"/files": disk("data", retain=not app.startswith("r"))}, size=4, web=True, **ROUTE(app)))
    ready = kit.wait_ready(apps, 240)
    say("ready", {a: t and round(t) for a, t in ready.items()})
    until("all files made", lambda: len(kit.made) == len(apps), 90)
    time.sleep(8)
    disks = {a: Disk(kit, a, not a.startswith("r")) for a in apps}
    dropped = {}
    for app in failing:
        kit.deploy(new(kit, app, "v2", bad=True, **ROUTE(app)))
        dropped[app] = time.time()
    for app in stepping:
        kit.deploy(new(kit, app, "v2", rollout={"steps": [50], "wait": 30000, "keep": 60000}, **ROUTE(app)))
        dropped[app] = time.time()
    tail = None
    for app in held:
        path = kit.folder_of({"volume_id": disks[app].volume}) + f"/{app}-0.log"
        kit.m("sh", "-c", f"nohup tail -f {path} >/dev/null 2>&1 & echo $! >/tmp/tail")
        tail = kit.m("cat", "/tmp/tail")
    for app in keep + drop + held:
        kit.deploy(new(kit, app, "v2", **ROUTE(app)))
        dropped[app] = time.time()
        time.sleep(1)
    pods = {a: kit.of(a) for a in keep + drop if until(f"{a} v2", lambda a=a: [c[2] for c in kit.of(a)] == ["v2"], 90)[0]}
    if held:
        hold(kit, disks["held"], tail)
    if failing:
        failed(kit, failing, disks, dropped)
        steps(kit, stepping, disks, dropped)
        for app in failing + stepping:
            if until(f"{app} new version", lambda: {c[2] for c in kit.of(app)} == {"v3" if app in failing else "v2"}, 180)[0]:
                pods[app] = kit.of(app)
    fourteen = keep + drop + failing + stepping
    # The last containers are gone. A minute for the requests, and a few seconds for those that come too early or twice.
    until("a request to detach each disk", lambda: all(disks[a].asked("detach") for a in fourteen), 75)
    time.sleep(10)
    for app in fourteen:
        o = disks[app].order()
        kit.check("1", f"{app} unmounted before the request", o and o[0], o[1] if o else "no request came")
        asks, gone = disks[app].asked("detach"), disks[app].left("pods")
        late = asks and gone is not None and asks[0]["at"] - gone
        kit.check("2", f"{app}: one request in time", len(asks) == 1 and gone is not None and late <= 60,
                  f"{len(asks)} requests, {late if late is None or late is False else round(late, 1)} s after its last container")
        kit.check("2", f"{app}: the new pod is the same", pods.get(app) and pods[app] == kit.of(app), kit.of(app) == pods.get(app))
    if control:
        return
    kept, gone = [a for a in fourteen if disks[a].retain], [a for a in fourteen if not disks[a].retain]
    retained(kit, kept, disks)
    deleted(kit, gone, disks)


def hold(kit, d, tail):
    _, at = until("no container has the held disk", lambda: d.left("pods") is not None and d.left("pods"), 90)
    gone = d.left("pods") or time.time()
    said = []
    while time.time() < gone + 120:
        said.append((d.listed() or {}).get("message") or "")
        time.sleep(1)
    kit.check("6", "no request while a program holds it", at and not d.asked("detach"), f"{len(d.asked('detach'))} requests in 120 s")
    machine = kit.call("GET", "/v3/machines")["items"][0]["id"]
    good = [m for m in said if "unmount" in m and str(machine) in m]
    kit.check("6", "the status of the volume says it and names the machine", good, (good or said or [""])[-1][:300])
    kit.m("kill", tail, check=False)
    end = time.time()
    until("the request after it", lambda: d.asked("detach"), 75)
    asks = d.asked("detach")
    kit.check("6", "asked after the program ended, mounted nowhere", asks and 0 <= asks[0]["at"] - end <= 60 and d.order()[0],
              asks and f"{asks[0]['at'] - end:.1f} s later; {d.order()[1]}")


def failed(kit, apps, disks, dropped):
    for app in apps:
        until(f"the deploy of {app} failed", lambda: "failed" in str(kit.call("GET", f"/v3/apps/{app}/status", ok=False)), 180, 1)
    time.sleep(180)
    now = time.time()
    for app in apps:
        d = disks[app]
        gap = max(kit.gap(app, "/files", since=dropped[app] - 2, to=now), now - max(t for _, _, t, _ in kit.wrote[app, "0", "/files"]))
        asks = d.asked("detach") + d.asked("delete")
        kit.check("3", f"{app}: 3 minutes after the failed deploy", gap <= 3 and not asks and d.left("pods") is None,
                  f"longest gap {gap:.1f} s, {len(asks)} requests, {'mounted in its pod' if d.left('pods') is None else 'not mounted'}")
    for app in apps:
        kit.deploy(new(kit, app, "v3", **ROUTE(app)))


def steps(kit, apps, disks, dropped):
    for app in apps:
        d = disks[app]
        until(f"{app} went through its step", lambda: d.left("pods") is not None, 180)
        gone, lines = d.left("pods") or time.time(), kit.wrote[app, "0", "/files"]
        gap, stopping = kit.gap(app, "/files", since=dropped[app] - 2), gone - lines[-1][2]
        early = [a for a in d.asked("detach") + d.asked("delete") if a["at"] < gone]
        kit.check("3", f"{app}: during the step and the 60 s", gap <= 3 and stopping <= 6 and gone - dropped[app] >= 90 and not early,
                  f"the old pod had it for {gone - dropped[app]:.0f} s, longest gap {gap:.1f} s, {len(early)} early requests")


def retained(kit, apps, disks):
    for app in apps:
        d, v = disks[app], disks[app].listed() or {}
        done = d.asked("detach") and d.asked("detach")[0]["request_id"] in kit.answers
        fsck = sh("sudo", "e2fsck", "-fn", d.dev, check=False) if done else "not detached"
        clean = done and "UNEXPECTED" not in fsck and "recover" not in fsck.lower() and "Fix?" not in fsck and "error" not in fsck.lower()
        kit.check("4", f"{app}: retained, not deleted, clean", v.get("state") == "retained" and not d.asked("delete") and clean,
                  f"{v.get('state')}, {len(d.asked('delete'))} requests to delete, e2fsck: {fsck.splitlines()[-1][:120]}")
    app = apps[0]
    mark = kit.mark()
    # A disk is adopted only while its app has no pod, so the app is removed first.
    kit.call("DELETE", f"/v3/apps/{app}")
    spec = kit.know(kit.writer(app, {"/files": disk("data")}, "v3", size=4, web=True, **ROUTE(app)))
    said = []

    def adopt():
        status, text = kit.request("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}], "adopt": [disks[app].volume]})
        said.append(text)
        return 200 <= status < 300
    if not until(f"{app} may adopt its disk", adopt, 60, 1)[0]:
        kit.check("4", f"{app}: adopted with every line", False, said[-1][:300])
        return
    until("its start with the adopted disk", lambda: kit.after(mark, app, "v3"), 120)
    starts = kit.after(mark, app, "v3")
    bad = [b for b in (kit.good(s, mark) for s in starts) if b]
    kit.check("4", f"{app}: adopted with every line", starts and not bad, "; ".join(bad) or [f"{s.lines} lines" for s in starts])


def deleted(kit, apps, disks):
    until("the requests to delete", lambda: all(disks[a].asked("delete") for a in apps), 60)
    for app in apps:
        d = disks[app]
        asks, detach = d.asked("delete"), d.asked("detach")
        after = asks and detach and kit.answers.get(detach[0]["request_id"], 1e12) <= asks[0]["seen"]
        answered = asks and kit.answers.get(asks[0]["request_id"])
        ok, at = until(f"{app} is not listed", lambda: d.listed() is None, max(1, (answered or time.time()) + 60 - time.time()))
        kit.check("5", f"{app}: deleted once, after the detach, and gone", len(asks) == 1 and after and ok and answered,
                  f"{len(asks)} requests, after the detach {bool(after)}, listed as {(d.listed() or {}).get('state')}")


if __name__ == "__main__":
    main(run, SENTENCES, ("1",), 15, "v009")
