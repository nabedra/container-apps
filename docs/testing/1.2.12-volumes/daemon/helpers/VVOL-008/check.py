"""VVOL-008: a file server that does not answer holds up only its own apps. python3 check.py BINARY OUT [--control]"""
import http.client
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from kit import disk, folder, main, say, until  # noqa: E402

SENTENCES = {
    "1": "After the restart `plain` at most 5 s and the app with a disk at most 20 s later than normal",
    "2": "At most 60 s after the answer the 7 apps are pending with the server's name, none runs",
    "3": "15 deploys and removals: each at most 20 s later than normal, at most 5 deploys more than 3 s",
    "4": "No request to `plain` fails, neither it nor the app with a disk restarts",
    "5": "At most 390 s after the server answers all its apps are ready with everything, mounted once",
}
FILES = [f"files{n}" for n in range(1, 8)]
SILENCE = 300


class Load(threading.Thread):
    """10 requests a second to `plain` through the ingress."""

    def __init__(self, kit):
        super().__init__(daemon=True)
        self.address, self.seen, self.on = kit.ip + ".11", [], True

    def one(self, t):
        try:
            c = http.client.HTTPConnection(self.address, 80, timeout=5)
            c.request("GET", "/", headers={"Host": "plain.test"})
            status = c.getresponse().status
            c.close()
        except (OSError, http.client.HTTPException) as e:
            status = type(e).__name__
        self.seen.append((t, status))

    def run(self):
        n, t0 = 0, time.time()
        while self.on:
            threading.Thread(target=self.one, args=(time.time(),), daemon=True).start()
            n += 1
            time.sleep(max(0, t0 + n / 10 - time.time()))

    def failed(self, since, to):
        inside = [s for t, s in self.seen if since <= t <= to]
        return [s for s in inside if s != 200], len(inside)


def plain(kit, app, **more):
    return kit.writer(app, {}, size=0, web=True, **more)


def deploys(kit, prefix, count=15, enough=0):
    """Every 20 s an app without volumes is deployed and the one before it removed. [(ready after, gone after)]
    With `enough` it ends at the first one that took longer than that: a control needs no more."""
    took, before, t0, threads = [[None, None] for _ in range(count)], None, time.time(), []

    def gone(i, app, t):
        got, at = until(f"{app} is gone", lambda: not kit.of(app, True), 90 if enough else 240)
        took[i][1] = at - t if got else 999

    for i in range(count):
        time.sleep(max(0, t0 + i * 20 - time.time()))
        app, t = f"{prefix}{i}", time.time()
        if before:
            kit.call("DELETE", f"/v3/apps/{before}")
            threads.append(threading.Thread(target=gone, args=(i, before, t)))
            threads[-1].start()
        t = time.time()
        kit.deploy(plain(kit, app))
        ready = kit.wait_ready([app], 90 if enough else 240, t)[app]
        took[i][0] = 999 if ready is None else ready
        before = app
        if enough and took[i][0] > enough:
            break
    took = [d for d in took if d[0] is not None]
    for t in threads:
        t.join()
    kit.call("DELETE", f"/v3/apps/{before}")
    return took


def judge(kit, what, took, normal):
    ready = [a - normal[0] for a, _ in took]
    gone = [b - normal[1] for _, b in took if b is not None]
    kit.check("3", f"{what}: ready at most 20 s later than {normal[0]:.1f} s", max(ready) <= 20, f"later by {[round(r, 1) for r in ready]}")
    kit.check("3", f"{what}: at most 5 of 15 more than 3 s later", sum(r > 3 for r in ready) <= 5, sum(r > 3 for r in ready))
    kit.check("3", f"{what}: gone at most 20 s later than {normal[1]:.1f} s", max(gone, default=0) <= 20, f"later by {[round(r, 1) for r in gone]}")


def recovered(kit, what, mark, apps):
    back = time.time()
    kit.server("answers")
    took = kit.wait_ready(apps, 480, back, mark[2] if what == "first silence" else 0)
    slow = {a: t and round(t, 1) for a, t in took.items()}
    kit.check("5", f"{what}: all ready by themselves", all(t is not None and t <= 390 for t in took.values()), slow)
    time.sleep(4)
    starts = [s for s in kit.starts[mark[0]:] if s.app in apps]
    bad = [b for b in (kit.good(s, mark) for s in starts) if b]
    for app in apps:
        if app not in FILES:
            continue
        cid = (kit.of(app) or [("",)])[0][0]
        text = kit.m("docker", "exec", cid, "sh", "-c", f"awk '$1!=NR{{b=1}} END{{print NR, b?\"gap\":\"whole\"}}' /shared/{app}-0.log", check=False)
        if not text.endswith("whole") or int(text.split()[0]) < kit.last(app, "/shared"):
            bad.append(f"{app}: {text or 'no container'} of {kit.last(app, '/shared')}")
    kit.check("5", f"{what}: every earlier line", not bad, "; ".join(bad[:4]) or f"{len(starts)} starts, all whole")
    twice = {}
    for app in apps:
        for v in kit.volumes(app):
            n = len(kit.m("sh", "-c", f"findmnt -rn -o TARGET | grep -Fx {kit.folder_of(v)} || true").splitlines())
            if n != 1:
                twice[app] = n
    kit.check("5", f"{what}: each folder mounted once", not twice, twice or "once each")


def restarted(kit, names):
    return {n: kit.of(n) for n in names}


def run(kit, control):
    kit.deploy(plain(kit, "plain", routes=[{"domain": "plain.test", "https": False}]), kit.writer("disk", {"/data": disk("data")}, size=1),
               *([] if control else [kit.writer(f, {"/shared": folder("shared")}, size=1) for f in FILES]))
    everybody = ["plain", "disk"] + ([] if control else FILES)
    say("ready", kit.wait_ready(everybody, 180))
    time.sleep(8)
    load = Load(kit)
    load.start()
    boots = []
    if not control:
        for i in range(3):
            kit.power("stop")
            t, _ = kit.boot()
            boots.append(kit.wait_ready(everybody, 120, t, t))
            say(f"normal restart {i + 1}:", {a: s and round(s, 1) for a, s in boots[-1].items()})
            time.sleep(8)
    normal_deploys = deploys(kit, "normal", 5 if control else 15)
    normal = (statistics.median(a for a, _ in normal_deploys), statistics.median(b for _, b in normal_deploys if b is not None))
    say(f"normal deploy: ready after {normal[0]:.1f} s, gone after {normal[1]:.1f} s; {[[round(x, 1) if x else x for x in d] for d in normal_deploys]}")
    late = lambda n: kit.writer(f"late{n}", {"/shared": folder("shared")}, size=1)  # noqa: E731
    if control:
        kit.server("silent")
        kit.deploy(late(0))
        time.sleep(3)
        judge(kit, "silent", deploys(kit, "silent", enough=normal[0] + 20), normal)
        kit.server("answers")
        return
    # 1. silent from before a restart
    kit.power("stop")
    mark = kit.mark()
    kit.server("silent")
    t, answered = kit.boot()
    pods = {}

    def watch():
        """What each app on the server shows from 60 s after the answer until it is over."""
        while time.time() < answered + 58:
            time.sleep(0.5)
        for f in FILES:
            p = kit.pods(f)
            pods[f] = (p[0]["state"], p[0].get("message")) if p else None
        pods["ran"] = sorted(n for n in kit.running().values() if "-files" in n)

    w = threading.Thread(target=watch)
    w.start()
    took = kit.wait_ready(["plain", "disk"], 200, t, t)
    for app, limit in (("plain", 5), ("disk", 20)):
        usual = statistics.median(b[app] for b in boots)
        kit.check("1", f"`{app}` after the restart with a silent server", took[app] is not None and took[app] - usual <= limit,
                  f"{took[app] and round(took[app], 1)} s, normally {usual:.1f} s")
    up = time.time()
    quiet = restarted(kit, ("plain", "disk"))
    kit.deploy(late(1))
    first = deploys(kit, "one")
    w.join()
    ran = pods.pop("ran")
    server = kit.ip + ".40"
    kit.check("2", "the 7 apps are pending and name the server", all(p and p[0] == "pending" and server in (p[1] or "") for p in pods.values()),
              sorted({str(p) for p in pods.values()}))
    kit.check("2", "none of their containers runs", not ran and not [s for s in kit.starts[mark[0]:] if s.app in FILES], ran)
    judge(kit, "silent since the restart", first, normal)
    time.sleep(max(0, answered + SILENCE - time.time()))
    end = time.time()
    failed, count = load.failed(up + 1, end)
    kit.check("4", "requests to `plain` in the first silence", not failed and count > 2000, f"{len(failed)} of {count} failed {failed[:3]}")
    kit.check("4", "`plain` and `disk` not restarted in the first silence", quiet == restarted(kit, ("plain", "disk")))
    recovered(kit, "first silence", mark, FILES + ["late1"])
    time.sleep(15)
    # 2. silent while everything runs
    quiet = restarted(kit, ("plain", "disk"))
    mark = kit.mark()
    begin = time.time()
    kit.server("silent")
    kit.deploy(late(2))
    second = deploys(kit, "two")
    judge(kit, "silent while they run", second, normal)
    time.sleep(max(0, begin + SILENCE - time.time()))
    failed, count = load.failed(begin, time.time())
    kit.check("4", "requests to `plain` in the second silence", not failed and count > 2000, f"{len(failed)} of {count} failed {failed[:3]}")
    kit.check("4", "`plain` and `disk` not restarted in the second silence", quiet == restarted(kit, ("plain", "disk")))
    recovered(kit, "second silence", mark, FILES + ["late1", "late2"])
    load.on = False


if __name__ == "__main__":
    main(run, SENTENCES, ("3",), 1, "v008")
