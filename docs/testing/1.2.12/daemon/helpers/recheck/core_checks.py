"""The core checks of gradual rollouts that no record repeated on the final build of 1.2.12.

    python3 core_checks.py NCA OUT                 all of it, about 16 minutes
    python3 core_checks.py NCA OUT --only clock    one part

NCA is the program, OUT a folder that does not exist yet. It needs Docker and a laptop with a load below 8.
One cluster of three machines (nca-core-m1 to m3, all controllers, m1 and m2 ingress), one part after another:

  clock     (1) the leader dies in every step, twice in one of them
  plain     (8) no `rollout`: a new version that crash-loops, and one that never gets ready (10 minutes). It runs beside
                the next five parts, which kill no machine and no daemon
  halts     (3) :stop, a scale of 0 and the end of max_runtime: in a step, after a failure, while the old one is kept
  takeout   (4) `rollout` taken out of the declaration in a step, and at a share that was set by hand
  hang      (5) a container that hangs, with visitors, and one that only its live check notices, once and three times
  exits     (6) one exit in the first 10 s, three later, one while everybody has it and it is judged, one after that
  keys      (7) a deploy key and a read key with the command line
  backup    (2) one backup of seven apps, each at another moment, restored on an empty machine. Always last

Every `expect` names what it wants, and where that is promised: P is plans/1.2.12/gradual-rollouts.md, V is
docs/api/v3.md, each with the words that stand there. `note` is what nobody promised. Every request is recorded.
"""
import argparse
import collections
import json
import os
import re
import shlex
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from harness import Cluster, Visits, done, run, say, timed, until  # noqa: E402
from clients import Direct  # noqa: E402
from nabedra_container_apps import Rollout  # noqa: E402

OLD, NEW = ("1", "blue"), ("2", "green")
results, lock = [], threading.Lock()


def expect(part, what, value, wanted, ok, promised):
    with lock:
        results.append({"part": part, "what": what, "value": value, "wanted": wanted, "ok": bool(ok), "promised": promised})
    say(f"  {'ok ' if ok else 'BAD'} [{part}] {what}: {value} (wanted {wanted})")
    return bool(ok)


def note(part, what, value):
    with lock:
        results.append({"part": part, "what": what, "value": value, "wanted": None, "ok": True, "promised": None})
    say(f"      [{part}] {what}: {value}")


def error_of(answer):
    return ((answer["json"] or {}).get("error") or {}).get("code")


def plainly(runs):
    return {" ".join(map(str, k)): n for k, n in runs.items()}


class Watch(threading.Thread):
    """The app's status, five times a second."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.rows, self.gaps, self.open = app, [], [], True
        self.start()

    def run(self):
        while self.open:
            at = time.time()
            try:
                answer = cluster.api.request("GET", f"/v3/apps/{self.app}/status", timeout=3)
                if answer["status"] == 200:
                    self.rows.append((at, answer["json"]))
                else:
                    self.gaps.append((at, answer["status"]))
            except Exception as error:  # noqa: BLE001  how long nobody answered is kept
                self.gaps.append((at, repr(error)[:80]))
            time.sleep(max(0.0, at + 0.2 - time.time()))

    def first(self, test, since=0.0):
        return next(((at, s) for at, s in list(self.rows) if at >= since and test(s, s.get("rollout") or {})), None)

    def save(self, start):
        lines, before = ["second\tapp\tmessage\tshare\tstate\tnext\tnext_at\tnew_ready\told_ready"], None
        for at, s in self.rows:
            r = s.get("rollout") or {}
            side = [f"{r[k]['ready_pods']}/{r[k]['pods']}" if r.get(k) else "-" for k in ("new", "old")]
            row = [str(x) for x in (s.get("state"), s.get("message"), r.get("share"), r.get("state"), r.get("next"),
                                    r.get("next_at"), *side)]
            if row != before:
                lines.append("\t".join([f"{at - start:.1f}", *row]))
            before = row
        lines += [f"{at - start:.1f}\tno answer: {why}" for at, why in self.gaps]
        (kept / f"{self.app}-status.tsv").write_text("\n".join(lines) + "\n")


class One:
    """An app with a route, its visitors with cookie jars, and version 1 (image 1, blue) with all its pods ready."""

    def __init__(self, part, app, scale=2, rate=30, visitors=300, rollout=None):
        self.part, self.app, self.scale, self.host, self.began = part, app, scale, f"{app}.test", time.time()
        self.rollout, self.env = rollout, {}
        self.seen = max((e["cursor"] for e in cluster.events()), default=0)
        ended = cluster.ended(cluster.deploy(app, image="1", host=self.host, scale=scale, env={"COLOR": "blue"},
                                             **self.declared()))
        if not ended or ended["state"] != "ready":
            raise RuntimeError(f"version 1 of {app} did not start: {ended}")
        self.watch = Watch(app)
        self.load = cluster.visitors(self.host, name=app, get=rate, visitors=visitors)
        self.warm = time.time() + min(10, visitors / rate)  # until then not every visitor has asked once

    def declared(self):
        return {"rollout": self.rollout} if self.rollout else {}

    def second(self, scale=None, rollout="as before", options=None, **env):
        """Version 2 (image 2, green). The answer of the deploy, with the time at which it was sent."""
        time.sleep(max(0.0, self.warm - time.time()))
        how = self.declared() if rollout == "as before" else {"rollout": rollout} if rollout else {}
        self.env = env or self.env
        self.deployment = cluster.deploy(self.app, image="2", host=self.host, scale=self.scale if scale is None else scale,
                                         env={"COLOR": "green", **self.env}, **how, **(options or {}))
        return self.deployment

    def status(self):
        return cluster.status(self.app)

    def at(self, share, state="waiting", limit=90, since=0.0):
        found = until(f"{self.app}: {state} at {share}%", limit, lambda: self.watch.first(
            lambda s, r: r.get("share") == share and r.get("state") == state, since))
        if not found:
            raise RuntimeError(f"{self.app} did not get to {share}% {state}: {json.dumps(self.status())[:600]}")
        return found[0]

    def ended(self, limit=90):
        return cluster.ended(self.deployment, limit) or {"state": "not ended", "message": None}

    def do(self, verb, body=None, **options):
        at = time.time()
        answer = cluster.call("POST", f"/v3/apps/{self.app}:{verb}", {} if body is None else body, **options)
        say(f"  {self.app}: {verb} {json.dumps(body or {})}: {answer['status']} {error_of(answer) or ''} "
            f"in {time.time() - at:.2f} s")
        return answer

    def boxes(self):
        return cluster.containers(self.app)

    def runs(self):
        """{(image, color): containers}"""
        return dict(collections.Counter((c["image"], c["color"]) for c in self.boxes()))

    def runs_only(self, what, limit=90):
        """Waits until exactly the declared pods of one version run and are ready. When that was, or None."""
        def there():
            return self.runs() == {what: self.scale} and self.status()["ready_pods"] == self.scale and time.time()
        return until(f"{self.app} runs only {self.scale} of {what}", limit, there, 0.4)

    def docker(self, event, generation=None, since=0.0):
        """What Docker did with the app's containers: start or die."""
        return [x for x in cluster.pods_log.find(by="docker", e=event)
                if x["alloc"].split("/")[0] == self.app and x["t"] >= since and generation in (None, x["generation"])]

    def app_says(self, event, version="2", since=0.0):
        """What the app itself logged, only of this app's containers."""
        mine = {x["container"] for x in self.docker("start")}
        return [x for x in cluster.pods_log.find(e=event) if x.get("version") == version and x["container"] in mine
                and x["t"] >= since and x.get("by") != "docker"]

    def moves(self, since=0.0):
        """[(when, from, to, by)] of each change of the share."""
        return [(e["timestamp"] / 1000, e["data"].get("from"), e["data"].get("to"), e["data"].get("by"))
                for e in cluster.events(self.seen, kind="app.rollout", app=self.app) if e["timestamp"] / 1000 >= since]

    def new(self):
        """The running containers of version 2."""
        return [c for c in self.boxes() if c["image"] == "2"]

    def close(self):
        """The visits, the evidence, and the visitors go."""
        visits = self.load.stop()
        self.watch.open = False
        self.watch.join(10)
        self.watch.save(self.began)
        held = self.load.sum
        if held["late_p99"] > 0.1:
            note(self.part, f"{self.app}: the laptop was slow, 1% of the requests were sent this late (s)", held["late_p99"])
        (kept / f"{self.app}-visitors.tsv").write_text(visits.table(self.began, 1) + "\n")
        Visits(visits.failed()[:2000]).save(kept / f"{self.app}-failed.tsv.gz")
        (kept / f"{self.app}-events.json").write_text("[\n" + ",\n".join(json.dumps(
            {"second": round(e["timestamp"] / 1000 - self.began, 2), "type": e["type"], "data": e["data"]})
            for e in cluster.events(self.seen, app=self.app)) + "\n]\n")
        return visits

    def gone(self):
        cluster.call("DELETE", f"/v3/apps/{self.app}")
        until(f"{self.app} is gone", 60, lambda: not cluster.containers(self.app), 0.5)


def versions(visits):
    return {str(k): n for k, n in sorted(visits.versions().items())}


def named(name, call, *args):
    def go():
        return call(*args)
    go.name = name
    return go


def together(part, *calls):
    """The calls at once. What breaks in one is a failed line and does not end the others."""
    def one(call):
        try:
            call()
        except Exception as error:  # noqa: BLE001
            traceback.print_exc()
            expect(part, f"{call.name} ran to its end", repr(error)[:400], "no error", False, "the check")
    threads = [threading.Thread(target=one, args=(c,)) for c in calls]
    [t.start() for t in threads], [t.join() for t in threads]


# ── (1) the clock of a step and the leader ──


def leader():
    if not hasattr(cluster, "names"):
        cluster.names = {number: m for m, number in cluster.ids().items()}
    return cluster.names[until("a leader", 45, lambda: cluster.get("/v3/cluster/status")["leader_id"], 0.05)]


def listen(without=()):
    cluster.api.endpoints = [cluster.ip(m) for m in cluster.machines if m not in without]


def daemon_back(machine):
    if not until(f"the daemon of {machine}", 60, lambda: cluster.on(machine, "nca", "status").returncode == 0, 0.2):
        raise RuntimeError(f"the daemon of {machine} did not come back")


def clock():
    wait = 25
    one = One("clock", "clock", scale=4, rate=100, visitors=1000, rollout=Rollout([5, 20, 50], wait=f"{wait}s", keep="10s"))
    leader()
    at = one.second()["at"]
    kills = []

    def daemon_dies(share, began, into, off):
        """SIGKILL to the leader's daemon, and it stays off. Its pods and its ingress process go on."""
        time.sleep(max(0.0, began + into - time.time()))
        machine, told = leader(), (one.status().get("rollout") or {}).get("next_at")
        pods = [(c["alloc"], c["image"]) for c in one.boxes() if c["machine"] == machine]
        killed = time.time()
        # systemd would start it again at once, and then it can lead again.
        said = cluster.on(machine, "sh", "-c", "kill -KILL $(systemctl show -p MainPID --value nca); systemctl stop nca; "
                          "systemctl is-active nca")
        listen([machine])
        following = until("another leader", 30, lambda: next((m for m in [leader()] if m != machine), None))
        led = time.time() - killed
        time.sleep(max(0.0, killed + off - time.time()))
        cluster.on(machine, "systemctl", "start", "nca")
        daemon_back(machine)
        listen()
        kills.append({"what": "daemon", "step": share, "machine": machine, "into_the_step_s": round(killed - began, 1),
                      "was": said.stdout.strip(), "next_leader": following, "after_s": round(led, 1),
                      "off_s": round(time.time() - killed, 1), "next_at_before": told, "pods_there": pods})
        say(f"  {share}%: the daemon of leader {machine} killed {kills[-1]['into_the_step_s']} s into the step, {following} "
            f"leads after {led:.1f} s, back after {kills[-1]['off_s']} s")

    daemon_dies(5, one.at(5), 5, 8)
    second = one.at(20, limit=wait + 60)
    daemon_dies(20, second, 2, 4)
    daemon_dies(20, second, 0, 4)
    third = one.at(50, limit=wait + 60)
    # The last one with its whole machine: pods, ingress process and Docker go too.
    time.sleep(max(0.0, third + 5 - time.time()))
    machine = leader()
    pods = [(c["alloc"], c["image"]) for c in one.boxes() if c["machine"] == machine]
    asked = time.time()
    gone = cluster.kill(machine)
    left = one.load.away(machine) if machine in ("m1", "m2") else gone
    listen([machine])
    following = until("another leader", 30, lambda: next((m for m in [leader()] if m != machine), None))
    time.sleep(max(0.0, gone + 10 - time.time()))
    cluster.start(machine)
    if machine in ("m1", "m2"):
        until(f"{machine} serves", 60, lambda: cluster.on(
            machine, "curl", "-s", "-o", "/dev/null", "-m", "1", "-w", "%{http_code}", "-H", f"Host: {one.host}",
            "http://127.0.0.1/").stdout == "200", 0.3)
        one.load.away()
    listen()
    kills.append({"what": "machine", "step": 50, "machine": machine, "into_the_step_s": round(gone - third, 1),
                  "next_leader": following, "back_s": round(time.time() - gone, 1), "pods_there": pods})
    say(f"  50%: machine {machine} killed with {pods}, {following} leads, back after {kills[-1]['back_s']} s")

    ended = one.ended(180)
    until("the version before is gone", 60, lambda: set(one.runs()) == {NEW}, 0.5)
    time.sleep(3)
    moves, rows = one.moves(at), [(t, s.get("rollout") or {}) for t, s in one.watch.rows if t >= at]
    visits = one.close()
    on = "P: The share, the time it was set and whether it is held are committed, so a new leader goes on where the old one was"
    expect("clock", "leaders killed in the three steps", [f"{k['step']}% {k['what']} {k['machine']}" for k in kills],
           "4, two of them in the second step", len(kills) == 4, "the check")
    changes = [m[1:] for m in moves]
    wanted = [(5, 20, "time"), (20, 50, "time"), (50, 100, "time")]
    # The first event, 0 to 5, is not one of these three; whether there is one is not promised.
    changes = [c for c in changes if c[1] != 5]
    expect("clock", "the changes of the share", changes, wanted, changes == wanted, on)
    shares = [r["share"] for _, r in rows if r.get("share") is not None]
    down = [(a, b) for a, b in zip(shares, shares[1:]) if b < a]
    expect("clock", "the share in the status goes down", down, [], not down, on)
    steps = {m[1]: m[0] for m in moves if m[2] != 5}
    for share in (5, 20):
        told = sorted({r["next_at"] for _, r in rows if r.get("share") == share and r.get("next_at")})
        spread = (told[-1] - told[0]) / 1000 if told else None
        expect("clock", f"{share}%: how far the time of the next step moved while the leader changed (s)", spread, "at most 1",
               spread is not None and spread <= 1, f"{on}; V: `next_at`: the next one and when it comes")
        late = round(steps[share] - told[0] / 1000, 2) if told and share in steps else None
        expect("clock", f"{share}%: the next step came after that time by (s)", late, "-1 to 5", late is not None and -1 <= late <= 5,
               "V: The step ends when `wait` is over, all its pods have been ready for 10 seconds and every ingress machine has reported")
    if {20, 50} <= set(steps):
        length = round(steps[50] - steps[20], 1)
        expect("clock", "50%, its leader's machine off for 10 s: how long the step took (s)", length, f"{wait} to {wait + 60}",
               wait - 1 <= length <= wait + 60, "V: A pod that is lost with its machine starts again on another one. The bound is that of VSTEP-008")
    expect("clock", "the deployment", ended["state"], "ready", ended["state"] == "ready", "P: a new leader goes on")
    bad = visits.failed()
    flying = [v for v in bad if v.ingress == machine and v.end >= asked and v.begin < left or v.begin < gone and v.end >= asked]
    expect("clock", f"failed of {len(visits)} requests, without those under way when the machine was killed", len(bad) - len(flying), 0,
           len(bad) == len(flying), "VSTEP-008 (4), on the final build")
    note("clock", "under way at that moment and failed: [begin and end after the kill (s), method, ingress, status, why]",
         [[round(v.begin - gone, 3), round(v.end - gone, 3), v.method, v.ingress, v.status, v.reason] for v in flying])
    for v in bad:
        if v not in flying:
            note("clock", "failed otherwise: [begin and end after the kill (s), method, ingress, status, why]",
                 [round(v.begin - gone, 3), round(v.end - gone, 3), v.method, v.ingress, v.status, v.reason])
    note("clock", "visitors who went back from the new version", len({s[1] for s in visits.switches() if s[2] == "2"}))
    note("clock", "the kills", kills)
    one.gone()


# ── (8) no `rollout`: a new version that never works ──


def never_works(app, label, rate, change, reason, soonest, latest):
    one = One("plain", app, scale=3, rate=rate, visitors=10 * rate)
    before = one.boxes()
    sent = one.second(**change)["at"]
    path = f"/v3/deployments/{one.deployment['id']}"
    ended = until(f"the end of the deploy of {app}", latest + 60, lambda: next(
        (d for d in [cluster.get(path)] if d["state"] in ("ready", "failed", "superseded")), None), 0.5) or {"state": "not ended"}
    after = round(time.time() - sent, 1)
    seen = [x for x in one.docker("start", since=sent) if x["container"] not in {c["id"] for c in before}]
    status = one.status()
    first = "V, Rollouts: The first new pod that crash-loops (its container has exited at least three times, and the pod was " \
            "placed at least 12 seconds ago), or is not ready 10 minutes after it was placed, fails the rollout"
    expect("plain", f"{label}: [state of the deployment, after (s)]", [ended["state"], after], f"failed, {soonest} to {latest}",
           ended["state"] == "failed" and soonest <= after <= latest, first)
    said = " | ".join(str(x) for x in (ended.get("message"), status.get("message")) if x)
    expect("plain", f"{label}: the reason (deployment | app)", said, f"names it ({reason})", re.search(reason, said),
           "V: The new pod that failed stays too, so that its logs and its reason can be read")
    note("plain", f"{label}: the state of the app, starts of new containers until then", [status["state"], len(seen)])
    time.sleep(20)
    boxes = one.boxes()
    old = [c for c in boxes if c["generation"] == before[0]["generation"]]
    died = [x for x in one.docker("die") if x["container"] in {c["id"] for c in before}]
    expect("plain", f"{label}: 20 s after the failure the old containers are [the same, restarts, ends]",
           [sorted(c["id"] for c in old) == sorted(c["id"] for c in before), sum(c["restarts"] for c in old), len(died)], [True, 0, 0],
           {c["id"] for c in old} == {c["id"] for c in before} and len(before) == 3 and not died and not any(c["restarts"] for c in old),
           "V: After a failure every old pod keeps running")
    note("plain", f"{label}: new containers that run then", len(boxes) - len(old))
    note("plain", f"{label}: `rollout` in the status", one.status().get("rollout"))
    good = time.time()
    one.env = {}
    better = cluster.ended(one.second(), 120) or {"state": "not ended"}
    alone = one.runs_only(NEW, 90)
    time.sleep(3)
    visits = one.close()
    expect("plain", f"{label}: a version that works, deployed next: [deployment, only its 3 containers run]", [better["state"], bool(alone)],
           ["ready", True], better["state"] == "ready" and alone, "V: nothing more is replaced until the next deploy")
    until_then = visits.between(0, good)
    expect("plain", f"{label}: who answered before that", versions(until_then), "only 1", set(until_then.versions()) == {"1"},
           "V: Until then an old pod keeps its place")
    expect("plain", f"{label}: failed of {len(visits)} requests, from before the bad version until after the good one", len(visits.failed()), 0,
           not visits.failed() and len(visits) >= 0.95 * rate * (good - sent), "V: Until then an old pod keeps its place, so no request fails")
    one.gone()


def plain():
    together("plain", named("crash loop", never_works, "crash", "no `rollout`, crash loop", 50,
                            {"options": {"command": ["sh", "-c", "exit 3"]}}, r"crash-loop.*3", 12, 30),
             named("never ready", never_works, "never", "no `rollout`, never ready", 20, {"READY_AFTER": "100000"}, r"10 minutes", 595, 620))


# ── (3) no pods: :stop, a scale of 0, the end of max_runtime ──

NAMES = {"stop": r"stopp", "zero": r"scale|\b0 pods|zero", "max": r"max_runtime"}
WHEN = {"step": "at 20%", "fail": "after a failure", "kept": "while kept", "last": "in the last 10 s"}
HOW = {"stop": ":stop", "zero": "a scale of 0", "max": "max_runtime"}


def halt(one, way):
    """Returns when the app had no container any more."""
    if way == "stop":
        one.do("stop")
    elif way == "zero":
        one.second(scale=0)
    else:
        started = one.status()["started_at"]
        one.do("set-max-runtime", {"max_runtime": int(time.time() * 1000 - started) + 3000})
    if not until(f"{one.app} has no container", 60, lambda: not one.boxes(), 0.2):
        raise RuntimeError(f"{one.app} still runs {one.runs()}: {json.dumps(one.status())[:400]}")
    return time.time()


def halted(moment, way):
    one = One("halts", f"{moment}{way}", rollout=Rollout([20, 50], wait=None, keep="1h"))
    label = f"{WHEN[moment]}, {HOW[way]}"
    first = one.second(**({"FAIL": "500"} if moment == "fail" else {}))
    if moment == "fail":
        ended = one.ended()
        if ended["state"] != "failed":
            raise RuntimeError(f"version 2 did not fail: {ended}")
    else:
        one.at(20)
        time.sleep(12)
    if moment in ("kept", "last"):
        one.do("promote", {"to": 100})
        one.at(100, "kept" if moment == "kept" else "waiting", 60)
    down = halt(one, way)
    time.sleep(2)

    def deployments():
        """The one of version 2, and with a scale of 0 also the deploy that set it."""
        return [cluster.get(f"/v3/deployments/{number}") for number in dict.fromkeys((first["id"], halting["id"]))]

    halting = one.deployment
    idle, told = one.status(), deployments()
    note("halts", f"{label}: the status without pods", [idle["state"], idle.get("reason"), idle.get("message"),
                                                        [[d["state"], d.get("message")] for d in told]])
    up = time.time()
    one.second(scale=one.scale) if way == "zero" else one.do("start")
    if moment == "last":  # P and V did not agree here when this was written, so what happens is only written down
        whole = until("it runs again", 60, lambda: one.status()["ready_pods"] == one.scale and time.time(), 0.4)
        time.sleep(20)
        status = one.status()
        note("halts", f"{label}: what runs after it started again, the deployments, the app, `rollout`", [
            plainly(one.runs()), [[d["state"], d.get("message")] for d in deployments()], [status["state"], status.get("message")],
            {k: (status.get("rollout") or {}).get(k) for k in ("state", "share")}])
        visits = one.close()
        halted_at = down - 1
        for name, some in (("in the 5 s before", visits.between(halted_at - 5, halted_at)), ("without pods", visits.between(down, up)),
                           ("from the start on", visits.between(up)), ("once its pods were ready again", visits.between(whole or up))):
            note("halts", f"{label}: what visitors got {name}: versions, statuses of the failed", [
                versions(some), dict(collections.Counter(v.status for v in some.failed()))])
        had = {v.visitor for v in visits.between(0, halted_at) if v.version == "2"}
        note("halts", f"{label}: visitors who had version 2, and those of them who got version 1 after the start",
             [len(had), len(had & visits.between(up).visitors("1"))])
        one.gone()
        return
    if moment == "kept":
        what, other, promised = NEW, "1", "V and P, Once everybody has the new version: The app starts again with the new version, " \
                                          "and the version before is not kept any longer"
    else:
        what, other = OLD, "2"
        promised = f"V and P, {'During a step' if moment == 'step' else 'After a failure'}: The app starts again with the version before"
    ready = one.runs_only(what)
    time.sleep(10)
    runs = one.runs()
    expect("halts", f"{label}: what runs after it started again", plainly(runs), f"{one.scale} of {' '.join(what)}",
           bool(ready) and runs == {what: one.scale}, promised)
    got = one.load.visits().between(up)
    expect("halts", f"{label}: the versions that visitors got from then on", versions(got), f"none of {other}",
           other not in got.versions() and got.versions()[what[0]] >= 100, promised)
    after = got.between(ready or up).failed()
    expect("halts", f"{label}: failed requests once the pods were ready again", len(after), 0, not after, promised)
    status, later = one.status(), deployments()
    note("halts", f"{label}: the status then", [status["state"], status.get("message"), [[d["state"], d.get("message")] for d in later]])
    if moment == "kept":
        # The deployment is `stopped` after :stop and max_runtime, as for any app that was stopped. Nothing promises it.
        expect("halts", f"{label}: `rollout` in the status", status.get("rollout"), None, not status.get("rollout"), promised)
    else:
        if moment == "step":
            said = " | ".join(str(x) for x in (idle.get("reason"), idle.get("message"), status.get("message"),
                                               *(d.get("message") for d in told + later)) if x)
            states = [d["state"] for d in later]
            expect("halts", f"{label}: the rollout has failed (its deployment, and the one that set the scale)", states, "failed",
                   "failed" in states and not status.get("rollout"), "V and P, During a step: The rollout has failed")
            expect("halts", f"{label}: the status says what ended it", said, f"names it ({NAMES[way]})", re.search(NAMES[way], said),
                   "V and P, During a step: and the status says what ended it")
        sent = time.time()
        answer = one.do("redeploy")
        found = until("the first step", 60, lambda: one.watch.first(
            lambda s, r: r.get("share") is not None and r.get("state") == "waiting", sent))
        share = found and found[1]["rollout"]["share"]
        expect("halts", f"{label}: `:redeploy` begins at", [answer["status"], share], [200, 20],
               answer["status"] == 200 and share == 20, "V and P: `:redeploy` begins at the first step")
    note("halts", f"{label}: seconds without pods, and from the start to {one.scale} ready ones",
         [round(up - down, 1), ready and round(ready - up, 1)])
    one.close(), one.gone()


def halts():
    for moment in ("step", "fail", "kept", "last"):
        together("halts", *(named(f"{moment} {way}", halted, moment, way) for way in ("stop", "zero", "max")))


# ── (4) `rollout` taken out ──


def taken_out(app, by_hand):
    one = One("takeout", app, scale=4, rate=60, visitors=600, rollout=Rollout([20, 50], wait=None if by_hand else "10m", keep="1h"))
    first, share = one.second(), 20
    one.at(20)
    if by_hand:
        share = 30
        one.do("promote", {"to": 30})
        one.at(30)
    time.sleep(12)
    before = one.new()
    label = f"at {share}%{', set by hand' if by_hand else ''}"
    sent = one.second(rollout=None)["at"]
    ended = cluster.ended(first, 60) or {"state": "not ended"}
    alone = one.runs_only(NEW, 90)
    time.sleep(8)
    status, declared, runs = one.status(), cluster.get(f"/v3/apps/{app}"), one.boxes()
    moves, visits = one.moves(sent), one.close()
    promised = ("V: Without `rollout` everybody gets the new version, also when the share was set with `to`; "
                "P: Everybody gets the new version after the 10-second trial, also from a share set by `promote`")
    last = visits.last("1")
    late = round(last.begin - sent, 2) if last else None
    expect("takeout", f"{label}: the last request that got version 1, after the deploy (s)", late, "at most 30", late is not None and late <= 30, promised)
    rest = visits.between(last.end if last else sent)
    expect("takeout", f"{label}: the versions after it", versions(rest), "only 2", set(rest.versions()) == {"2"} and len(rest) > 200, promised)
    expect("takeout", f"{label}: the deployment", ended["state"], "ready", ended["state"] == "ready", promised)
    expect("takeout", f"{label}: what runs in the end", plainly(collections.Counter((c["image"], c["color"]) for c in runs)), "4 of 2 green",
           bool(alone), "P: Everybody gets the new version. Nothing asks to keep the one before")
    note("takeout", f"{label}: the pods of version 1 were told to stop after the deploy (s)",
         [round(x["t"] - sent, 1) for x in one.app_says("term", "1", sent)])
    same = {c["id"] for c in runs} >= {c["id"] for c in before} and {c["generation"] for c in runs} == {c["generation"] for c in before}
    expect("takeout", f"{label}: the new pods from before still run, and all are of their generation", same, True, same,
           "V: A change of the scale, the routes, the labels or `rollout` itself starts no new version")
    fields = [status.get("rollout"), declared.get("rollout"), (declared.get("spec") or {}).get("rollout")]
    expect("takeout", f"{label}: `rollout` in the status and in the declaration", fields, "none", not any(fields), "V: `rollout` while the steps run and while the version before is kept; An app without `rollout` has no such field when it is read")
    bad = visits.failed()
    expect("takeout", f"{label}: failed of {len(visits)} requests", len(bad), 0, not bad, "VROLL-001: No request fails. V: A `GET` that broke is sent once more")
    note("takeout", f"{label}: the events of the share", [[round(t - sent, 1), *more] for t, *more in moves])
    back = {s[1] for s in visits.switches() if s[2] == "2" and s[0] >= sent}
    note("takeout", f"{label}: visitors who had version 2 and got version 1 once more after that deploy", len(back))
    one.gone()


def takeout():
    together("takeout", named("by the clock", taken_out, "outclock", False), named("by hand", taken_out, "outhand", True))


# ── (5) a container that hangs ──


def freeze(container):
    """SIGSTOP to its first process: it answers nobody, no check either, and the kernel still takes connections."""
    said = cluster.on(container["machine"], "sh", "-ec", f"kill -STOP $(docker inspect -f '{{{{.State.Pid}}}}' {container['id']})")
    if said.returncode:
        raise RuntimeError(f"no SIGSTOP: {said.stderr[-200:]}")
    return time.time()


def restarted(one, hung, limit=150):
    """When the container that hung since then started again and its app was ready again, or None."""
    generation = one.new()[0]["generation"]
    start = until(f"{one.app}: the live check starts the container again", limit,
                  lambda: next(iter(one.docker("start", generation, since=hung)), None), 0.2)
    ready = start and until(f"{one.app}: ready again", 60, lambda: next(iter(one.app_says("ready", since=start["t"] - 0.5)), None), 0.2)
    return start and start["t"], ready and ready["t"]


def hang_with_visitors():
    one = One("hang", "hangseen", scale=4, rate=100, visitors=1000, rollout=Rollout([5, 20], wait=None))
    one.second()
    one.at(5)
    time.sleep(12)
    hung = freeze(one.new()[0])
    ended = one.ended(150)
    failure = next((m for m in one.moves(hung) if m[3] == "failure"), None)
    failed = round(failure[0] - hung, 2) if failure else None
    time.sleep(10)
    boxes, visits = one.runs(), one.close()
    expect("hang", "with visitors at 5%: [deployment, the rollout failed this long after the container hung (s)]", [ended["state"], failed],
           "failed, at most 20 (the bound of VSTEP-004)", ended["state"] == "failed" and failed is not None and failed <= 20,
           "V, When a step fails: at least 3 of its requests broke; none had begun after 3 seconds. P: silence only at a pod that takes a new connection")
    note("hang", "with visitors: why", ended.get("message"))
    after = visits.between((failure[0] if failure else hung) + 1)
    expect("hang", "with visitors: the versions from 1 s after that", versions(after), "only 1", set(after.versions()) == {"1"} and len(after) > 300,
           "V: Trouble in a step: Gets no request any more, within a second")
    expect("hang", f"with visitors: failed of {len(visits)} GET", len(visits.failed()), 0, not visits.failed(),
           "V: A `GET` or `HEAD` that broke at the new version is sent once more, to the version before")
    slow = [v.end - v.begin for v in visits if v.end - v.begin > 1]
    note("hang", "with visitors: requests slower than 1 s, and the slowest (s)", [len(slow), round(max(slow, default=0), 1)])
    note("hang", "with visitors: what runs in the end", plainly(boxes))
    one.gone()


def hang_once():
    """At 0% no visitor asks the new pod, so only its checks notice."""
    wait = 20
    one = One("hang", "hangonce", rollout=Rollout([0, 50], wait=f"{wait}s", keep="10s"))
    one.second()
    one.at(0)
    time.sleep(12)
    hung = freeze(one.new()[0])
    start, ready = restarted(one, hung)
    expect("hang", "once at 0%: the live check started the container again after (s)", start and round(start - hung, 1), "20 to 90",
           start and 20 <= start - hung <= 90, "V, Health checks, Live: Every 10 seconds, three failures in a row. The container restarts 20 seconds later")
    ended = one.ended(180)
    moves, visits = one.moves(hung), one.close()
    changes = [m[1:] for m in moves]
    wanted = [(0, 50, "time"), (50, 100, "time")]
    expect("hang", "once at 0%: the changes of the share after it", changes, wanted, changes == wanted,
           "V: In between the third exit does. A container that hangs and is restarted by its live check has exited too")
    length = round(moves[0][0] - ready, 1) if moves and ready else None
    expect("hang", "once at 0%: the step ended after the pod was ready again by (s)", length, f"{wait} to {wait + 8}",
           length is not None and wait - 1 <= length <= wait + 8, "V: After each of the first two such exits the clock of the step starts again")
    expect("hang", "once at 0%: the deployment", ended["state"], "ready", ended["state"] == "ready", "V: the same")
    expect("hang", f"once at 0%: failed of {len(visits)} requests", len(visits.failed()), 0, not visits.failed(), "VROLL-001: No request fails. V: A `GET` that broke is sent once more")
    one.gone()


def hang_three_times():
    one = One("hang", "hangthree", rollout=Rollout([0, 50], wait=None))
    one.second()
    since, log = one.at(0), []
    for n in (1, 2, 3):
        time.sleep(max(0.0, since + 12 - time.time()))
        hung = freeze(one.new()[0])
        start, since = restarted(one, hung)
        if not start:
            raise RuntimeError(f"hang {n}: the container was not started again: {json.dumps(one.status())[:500]}")
        time.sleep(3)
        now, state = one.status(), cluster.get(f"/v3/deployments/{one.deployment['id']}")
        log.append([round(start - hung, 1), state["state"], (now.get("rollout") or {}).get("share"), state.get("message")])
        if state["state"] == "failed":
            break
        since = since or time.time()
    ended = one.ended(30)
    time.sleep(5)
    runs, moves, visits = one.runs(), one.moves(), one.close()
    promised = "V: In between the third exit does, if a new pod exited more than twice as often. A container that hangs and is restarted by its live check has exited too"
    expect("hang", "three times at 0%: [restarted after (s), deployment, share, message] each time", log, "goes on, goes on, failed",
           len(log) == 3 and [x[1] == "failed" for x in log] == [False, False, True] and [x[2] for x in log[:2]] == [0, 0], promised)
    expect("hang", "three times at 0%: the end", [ended["state"], ended.get("message"), [m[1:] for m in moves]], "failed",
           ended["state"] == "failed", promised)
    expect("hang", "three times at 0%: the versions that visitors got, and failed requests", [versions(visits), len(visits.failed())], ["only 1", 0],
           set(visits.versions()) == {"1"} and not visits.failed(), "V: Trouble in a step: Serves everybody (the version before)")
    note("hang", "three times at 0%: what runs in the end", plainly(runs))
    one.gone()


def hang():
    together("hang", named("with visitors", hang_with_visitors), named("once", hang_once), named("three times", hang_three_times))


# ── (6) exits ──


def all_back(visits, moment, label):
    after = visits.between(moment + 1)
    expect("exits", f"{label}: the versions from 1 s after the failure", versions(after), "only 1", set(after.versions()) == {"1"} and len(after) > 100,
           "V: Trouble in a step: Gets no request any more, within a second")
    expect("exits", f"{label}: failed of {len(visits)} GET", len(visits.failed()), 0, not visits.failed(),
           "V: A `GET` or `HEAD` that broke at the new version is sent once more, to the version before")


def failure_of(one, since=0.0):
    """When the share went back by a failure, or now."""
    return next((m[0] for m in one.moves(since) if m[3] == "failure"), None)


def exit_early():
    one = One("exits", "exitearly", rollout=Rollout([20, 50], wait=None))
    one.second(EXIT_AFTER="3")
    ended = one.ended(90)
    moment = failure_of(one) or time.time()
    time.sleep(6)
    out, ready, visits = one.app_says("exit"), one.app_says("ready"), one.close()
    before = [x for x in out if x["t"] <= moment]
    expect("exits", "in the first 10 s: [deployment, exits until it failed, seconds from the exit to the failure]",
           [ended["state"], len(before), out and round(moment - out[0]["t"], 2)], "failed at the first, at most 5 s after it",
           ended["state"] == "failed" and len(before) == 1 and moment - out[0]["t"] <= 5,
           "V and P: In the first 10 seconds of the first step one exit of a new container fails the rollout")
    note("exits", "in the first 10 s: the exit came after its pod was ready (s), why", [
        round(out[0]["t"] - ready[0]["t"], 1) if out and ready else None, ended.get("message")])
    all_back(visits, moment, "in the first 10 s")
    one.gone()


def exit_three_times():
    wait = 30
    one = One("exits", "exitthree", rollout=Rollout([20, 50], wait=f"{wait}s"))
    one.second()
    since, path = one.at(20), f"/v3/deployments/{one.deployment['id']}"
    for n in (1, 2, 3):
        time.sleep(max(0.0, since + 13 - time.time()))
        before = (one.status().get("rollout") or {}).get("next_at")
        told = cluster.tell(one.new()[:1], EXIT_AFTER=0)
        out = until("the exit", 20, lambda: one.app_says("exit", since=told - 1), 0.1)
        if n == 3:
            break
        since = until("ready again", 60, lambda: one.app_says("ready", since=out[-1]["t"]), 0.1)[-1]["t"]
        time.sleep(4)
        now, state = one.status(), cluster.get(path)["state"]
        roll = now.get("rollout") or {}
        due = roll.get("next_at") and round(roll["next_at"] / 1000 - since, 1)
        expect("exits", f"exit {n} at 20%, later than 10 s: [deployment, share, the next step comes after the pod was ready again by (s)]",
               [state, roll.get("share"), due], f"not failed, 20, {wait} to {wait + 5}",
               state != "failed" and roll.get("share") == 20 and due and wait - 1 <= due <= wait + 5,
               "V: In between the third exit does. After each of the first two such exits the clock of the step starts again")
        note("exits", f"exit {n}: the next step comes later than it was due before by (s)",
             roll.get("next_at") and before and (roll["next_at"] - before) / 1000)
    ended = one.ended(40)
    moment, changes = failure_of(one) or time.time(), [m[1:] for m in one.moves()]
    time.sleep(6)
    visits = one.close()
    expect("exits", "exit 3 at 20%: [deployment, seconds from the exit to the failure, changes of the share]",
           [ended["state"], round(moment - out[-1]["t"], 2), changes], "failed, at most 5 s after it, never at 50",
           ended["state"] == "failed" and 0 <= moment - out[-1]["t"] <= 5 and not any(c[1] == 50 for c in changes),
           "V and P: In between the third exit does, if a new pod exited on average more than twice as often as one of the version before (here 0)")
    note("exits", "exit 3 at 20%: why", ended.get("message"))
    all_back(visits, moment, "the third exit")
    one.gone()


def exit_at_the_end(app, after_it_passed):
    label = "after it passed, while the one before is kept" if after_it_passed else "while everybody has it and it is judged once more"
    one = One("exits", app, scale=4, rate=60, visitors=600, rollout=Rollout([50], wait="10s", keep="40s"))
    one.second()
    since = one.at(100, "kept" if after_it_passed else "waiting", 120)
    time.sleep(3)
    old = {c["id"] for c in one.boxes() if c["image"] == "1"}
    told = cluster.tell(one.new()[:1], EXIT_AFTER=0)
    gone = until("the exit", 20, lambda: one.app_says("exit", since=told - 1), 0.1)[0]["t"]
    ended = one.ended(40)
    if after_it_passed:
        time.sleep(8)
        now, moves, visits = one.status(), one.moves(told), one.close()
        roll = now.get("rollout") or {}
        promised = "P: After that the rollout has passed, and going back is the owner's decision for as long as the version before is kept"
        value = [ended["state"], roll.get("state"), roll.get("share"), [m[1:] for m in moves]]
        expect("exits", f"{label}: [deployment, state, share, changes of the share]", value, ["ready", "kept", 100, []],
               value == ["ready", "kept", 100, []], promised)
        got = versions(visits.between(gone))
        expect("exits", f"{label}: who answered after the exit", got, "only 2", set(got) == {"2"}, promised)
        note("exits", f"{label}: failed of {len(visits)} GET", len(visits.failed()))
        one.gone()
        return
    moment = failure_of(one, told) or time.time()
    time.sleep(6)
    there = {c["id"] for c in one.boxes() if c["image"] == "1"}
    visits = one.close()
    expect("exits", f"{label}: [the exit after 100% (s), deployment, seconds from the exit to the failure]",
           [round(gone - since, 1), ended["state"], round(moment - gone, 2)], "under 10, failed, at most 5",
           gone - since < 10 and ended["state"] == "failed" and 0 <= moment - gone <= 5,
           "V: and so does one while everybody has the new version and it is judged once more. P: At 100% the 1.2.6 rule applies for its 10 seconds")
    note("exits", f"{label}: why", ended.get("message"))
    expect("exits", f"{label}: the old containers that ran before and after it", len(old & there), "4 of 4", len(old) == 4 and old <= there,
           "V, What happens in a step, after the last step: Stays ready for `keep`, then stops")
    all_back(visits, moment, label)
    one.gone()


def exits():
    together("exits", named("early", exit_early), named("three", exit_three_times), named("judged", exit_at_the_end, "exitjudged", False),
             named("kept", exit_at_the_end, "exitkept", True))


# ── (7) keys, on the command line ──


def keys():
    # Not in threads of their own: the visitors end with the thread that starts them (harness.with_parent).
    mine, theirs = (One("keys", app, rollout=Rollout([20, 50], wait=None, keep="1h")) for app in ("mine", "theirs"))

    def context(name, *words):
        """A key and a context for it on m1. The key goes from one command to the other and is never shown."""
        made = cluster.on("m1", "nca", "--context", "local", "token", "create", *words)
        if made.returncode:
            raise RuntimeError(f"no {name}: {made.stderr[-300:]}")
        said = cluster.on("m1", "nca", "--context", "local", "context", "add", name, "--endpoint", f"https://{cluster.ip('m2')}:7400", "--api-key-stdin",
                          input=made.stdout)
        if said.returncode:
            raise RuntimeError(f"no context {name}, exit {said.returncode}")  # without its words, they could hold the key

    context("deploykey", "--scope", "deploy", "--workload", "app/mine")
    context("readkey", "--scope", "read")

    def nca(who, *words):
        said = cluster.on("m1", "nca", "--context", who, *words, timeout=60)
        text = " ".join((said.stderr or said.stdout).split())[:220]
        say(f"  nca --context {who} {shlex.join(words)}: exit {said.returncode} {text[:120]}")
        return said.returncode, text

    def everything(one):
        return {"declaration": cluster.get(f"/v3/apps/{one.app}"), "history": [h["id"] for h in cluster.history(one.app)],
                "share": (one.status().get("rollout") or {}).get("share"), "containers": sorted((c["id"], c["generation"]) for c in one.boxes()),
                "events": [e["cursor"] for e in cluster.events(one.seen, app=one.app)]}

    [one.second() for one in (mine, theirs)]
    [one.at(20) for one in (mine, theirs)]
    time.sleep(3)
    actions = (("promote",), ("promote", "--to", "40"), ("rollback",), ("redeploy",), ("redeploy", "--image", cluster.image("1")))
    before = {one.app: everything(one) for one in (mine, theirs)}
    refused = []
    for who, one in (("deploykey", theirs), ("readkey", mine), ("readkey", theirs)):
        for verb, *more in actions:
            code, text = nca(who, "app", verb, one.app, *more)
            refused.append([who, one.app, " ".join([verb, *more]), code, text])
    good = [r for r in refused if r[3] == 1 and "forbidden" in r[4]]
    expect("keys", "commands with a key that must not: exit 1 and `forbidden`", f"{len(good)} of {len(refused)}", "15 of 15", len(good) == len(refused) == 15,
           "V, Routes and authorization: admin; deploy keys for the apps they may deploy. V, Command line: exits 1 when it failed")
    for r in refused:
        if r not in good:
            note("keys", "not refused as it should be", r)
    changed = [f"{one.app}: {k}" for one in (mine, theirs) for k, v in everything(one).items() if before[one.app][k] != v]
    expect("keys", "what these commands changed", changed, [], not changed, "V: the same")
    note("keys", "what the command line says", refused[0][4])
    code, _ = nca("readkey", "app", "status", "mine")
    expect("keys", "the read key reads the status: exit", code, 0, code == 0, "V: Read keys can use ordinary reads and logs")

    promised = "V: deploy keys for the apps they may deploy; P: May `redeploy` and `promote` the apps they may deploy, and `rollback` them"

    def works(what, words, then):
        code, text = nca("deploykey", "app", *words)
        seen = code == 0 and until(what, 60, then, 0.3)
        expect("keys", f"the deploy key on its app: {what}", [code, bool(seen)], [0, True], code == 0 and seen, promised)

    def share(number):
        return lambda: (mine.status().get("rollout") or {}).get("share") == number
    works("promote, and it is at 50%", ("promote", "mine"), share(50))
    works("promote --to 30, and it is at 30%", ("promote", "mine", "--to", "30"), share(30))
    works("rollback, and only version 1 runs", ("rollback", "mine"), lambda: mine.runs() == {OLD: 2} and not mine.status().get("rollout"))
    known = {c["id"] for c in mine.boxes()}
    works("redeploy, and a new pod of the same image is at 20%", ("redeploy", "mine"),
          lambda: share(20)() and {c["image"] for c in mine.boxes() if c["id"] not in known} == {"1"})
    works("redeploy --image, and a pod of that image is at 20%", ("redeploy", "mine", "--image", cluster.image("2")), lambda: share(20)() and mine.new())
    for verb, *more in (("promote", "--to", "40"), ("rollback",), ("redeploy",)):
        code, text = nca("local", "app", verb, "theirs", *more)
        expect("keys", f"an admin after that on the other app: {verb}: exit", code, 0, code == 0, "so it was the key that was refused, not the state of the app")
        time.sleep(1)
    for one in (mine, theirs):
        visits = one.close()
        expect("keys", f"{one.app}: failed of {len(visits)} requests", len(visits.failed()), 0, not visits.failed(), "VROLL-001: No request fails. V: A `GET` that broke is sent once more")
        one.gone()


# ── (2) a backup ──


def another_machine():
    """m9 has Docker and no nca, and never was in the cluster."""
    name = f"{cluster.prefix}-m9"
    done("docker", "run", "-d", "--name", name, "--hostname", "m9", "--privileged", "--cgroupns=private", "--cpus", "4", "--memory", "4g",
         "--network", f"{cluster.prefix}-net", "--ip", cluster.ip("m9"), "--tmpfs", "/run", "--tmpfs", "/run/lock", "--tmpfs", "/tmp",
         "-v", f"{name}-docker:/var/lib/docker", "-v", "/lib/modules:/lib/modules:ro", "nca-check-machine:1")
    if not until("Docker on m9", 120, lambda: cluster.on("m9", "docker", "version").returncode == 0, 0.5):
        raise RuntimeError("the machine for the restore has no Docker")
    done("docker", "cp", "-q", cluster.binary, f"{name}:/usr/local/bin/nca")


MOMENTS = {"bzero": "at 0%", "bstep": "at 20%", "bjudged": "in the last 10 s at 100%", "bkept": "while the version before is kept",
           "bfailed": "after a failure", "bended": "after the end", "bplain": "without `rollout`, after the end"}


def backup():
    another_machine()
    stay = {"wait": None, "keep": "1h"}
    plans = {"bzero": Rollout([0], **stay), "bstep": Rollout([20, 50], wait="10m"), "bjudged": Rollout([50], **stay), "bkept": Rollout([50], **stay),
             "bfailed": Rollout([20, 50], **stay), "bended": Rollout([50], wait="10s", keep="0s"), "bplain": None}
    first_step = {"bzero": 0, "bstep": 20, "bjudged": 50, "bfailed": 20}
    # Not in threads of their own: the visitors end with the thread that starts them (harness.with_parent).
    apps, made = {app: One("backup", app, rate=20, visitors=200, rollout=r) for app, r in plans.items()}, {}

    def arrange(app):
        one = apps[app]
        made[app] = one.second(**({"FAIL": "500"} if app == "bfailed" else {}))["id"]
        if app in ("bzero", "bstep", "bjudged", "bkept"):
            one.at(first_step.get(app, 50))
        if app == "bkept":
            one.do("promote", {"to": 100})
            one.at(100, "kept", 60)
        if app in ("bfailed", "bended", "bplain"):
            ended = one.ended(120)
            if ended["state"] != ("failed" if app == "bfailed" else "ready"):
                raise RuntimeError(f"{app} ended {ended}")
            if app != "bfailed":
                one.runs_only(NEW, 60)
    together("backup", *(named(app, arrange, app) for app in plans))
    time.sleep(3)

    def moments():
        out = {}
        for app, one in apps.items():
            r = one.status().get("rollout") or {}
            out[app] = [r.get("share"), r.get("state"), cluster.get(f"/v3/deployments/{made[app]}")["state"]]
        return out

    apps["bjudged"].do("promote", {"to": 100})
    apps["bjudged"].at(100, limit=20)
    taken = time.time()
    said = cluster.on("m1", "nca", "--context", "local", "--json", "cluster", "backup", "--out", "/root/cluster.db", timeout=90)
    took, after = time.time() - taken, moments()
    authority = cluster.on("m1", "nca", "--context", "local", "--json", "cluster", "restore-authority", "--out", "/root/authority.json", timeout=90)
    if said.returncode or authority.returncode:
        raise RuntimeError(f"no backup: {said.stderr[-300:]} {authority.stderr[-300:]}")
    digest = json.loads(authority.stdout)["sha256"]
    note("backup", f"[share, state, deployment] of the seven right after the backup, which took {took:.1f} s", after)
    wanted = {"bzero": [0, "waiting"], "bstep": [20, "waiting"], "bkept": [100, "kept"], "bfailed": [None, None], "bended": [None, None],
              "bplain": [None, None], "bjudged": [100, "waiting"]}
    wrong = {app: after[app] for app, w in wanted.items() if after[app][:2] != w}
    expect("backup", "apps that were not at their moment right after the backup", wrong, {}, not wrong, "the check")
    for file in ("cluster.db", "authority.json"):
        done("docker", "cp", "-q", f"{cluster.prefix}-m1:/root/{file}", cluster.work / file)
        done("docker", "cp", "-q", cluster.work / file, f"{cluster.prefix}-m9:/root/{file}")
    for one in apps.values():
        one.close()
    cluster.save_logs("logs-before-the-restore")
    cluster.each(cluster.kill)

    address, began = cluster.ip("m9"), time.time()
    said = cluster.on("m9", "nca", "--json", "setup", "--restore", "/root/cluster.db", "--restore-authority", "/root/authority.json",
                      "--restore-authority-sha256", digest, "--advertise", f"{address}:7400", timeout=300)
    if said.returncode:  # its output has the new key, its errors do not
        raise RuntimeError(f"no restore: {said.stderr[-400:]}")
    file = cluster.work / "api_key_restored"
    file.touch(0o600)
    file.write_text(json.loads(said.stdout)["api_key"])
    cluster.api = Direct(file, [address])
    cluster.machines.append("m9")
    threading.Thread(target=cluster.pods_log.follow, args=("m9", began), daemon=True).start()
    loads = {app: cluster.visitors(f"{app}.test", name=f"{app}-restored", to=f"m9={address}", get=20, visitors=200) for app in apps}
    whole = {}

    def wait_whole(app):
        whole[app] = until(f"{app}: 2 ready pods", 240, lambda: cluster.status(app)["ready_pods"] == 2 and time.time(), 0.5)
    together("backup", *(named(app, wait_whole, app) for app in apps))
    time.sleep(20)

    row = "P: A backup made during a rollout is restored: Before the new version passed, everybody gets the version before and the rollout has " \
          "failed; `redeploy` starts it again. After that everybody gets the new one"
    step = "V: A backup made during a step comes back with the version before for everybody. The rollout has failed then"
    for app, moment in MOMENTS.items():
        what = NEW if app in ("bkept", "bended", "bplain") else OLD
        runs, seen = apps[app].runs(), loads[app].visits()
        visits, everybody = seen.between(whole[app] or began), sorted(versions(seen))
        status, deployment = cluster.status(app), cluster.call("GET", f"/v3/deployments/{made[app]}")
        d = deployment["json"] if deployment["status"] == 200 else {"state": deployment["status"]}
        expect("backup", f"{moment}: what runs", plainly(runs), f"2 of {' '.join(what)}", runs == {what: 2}, row)
        expect("backup", f"{moment}: the versions that {len(seen.visitors())} visitors got", everybody, [what[0]], everybody == [what[0]], row)
        expect("backup", f"{moment}: failed of {len(visits)} requests once its pods were ready", len(visits.failed()), 0,
               not visits.failed() and len(visits) > 200, "P: everybody gets the version before; after that everybody gets the new one")
        if app in first_step:
            expect("backup", f"{moment}: the deployment, `rollout` in the status", [d["state"], status.get("rollout")], ["failed", None],
                   d["state"] == "failed" and not status.get("rollout"), step if app != "bfailed" else "V: After a failure every old pod keeps running")
        else:
            expect("backup", f"{moment}: the deployment", d["state"], "ready", d["state"] == "ready", row)
            note("backup", f"{moment}: `rollout` in the status", (status.get("rollout") or {}).get("state"))
        note("backup", f"{moment}: [state, message, message of the deployment, answers that set the rollout cookie]",
             [status["state"], status.get("message"), d.get("message"), sum(v.set is not None for v in seen)])
    for app in ("bzero", "bstep", "bjudged"):
        answer = cluster.call("POST", f"/v3/apps/{app}:promote", {})
        expect("backup", f"{MOMENTS[app]}: `:promote` after the restore", answer["status"], 409, answer["status"] == 409,
               "V: Without a rollout in progress it is `409 conflict`")
    for app, first in first_step.items():
        sent = time.time()
        answer = cluster.call("POST", f"/v3/apps/{app}:redeploy", {})
        seen = until(f"{app} at its first step", 60, lambda: next(
            (r for r in [cluster.status(app).get("rollout")] if r and r["state"] == "waiting"), None), 0.05)
        share = seen and seen["share"]
        expect("backup", f"{MOMENTS[app]}: `:redeploy` after the restore begins at", [answer["status"], share], [200, first],
               answer["status"] == 200 and share == first, "V: and `:redeploy` starts it again")
        note("backup", f"{MOMENTS[app]}: what runs then, and after how long (s)", [plainly(apps[app].runs()), round(time.time() - sent, 1)])
    time.sleep(12)
    got = loads["bstep"].visits().between(time.time() - 10)
    expect("backup", "at 20%, after `:redeploy`: both versions answer", versions(got), "about 20% of 2", 0.10 <= got.share("2") <= 0.32, "V: and `:redeploy` starts it again")
    for app, load in loads.items():
        (kept / f"{app}-restored-visitors.tsv").write_text(load.stop().table(began, 1) + "\n")


PARTS = {f.__name__: f for f in (clock, plain, halts, takeout, hang, exits, keys, backup)}


def whole_again():
    """After a part that broke: every machine and its daemon run, for the next one."""
    listen()
    for m in list(cluster.machines):
        if run("docker", "inspect", "-f", "{{.State.Running}}", f"{cluster.prefix}-{m}").stdout.strip() != "true":
            cluster.start(m)
        elif cluster.on(m, "systemctl", "is-active", "nca").stdout.strip() != "active":
            cluster.on(m, "systemctl", "start", "nca")
            daemon_back(m)


def part(name):
    began = time.time()
    say(f"── {name}, the laptop's load is {os.getloadavg()[0]:.1f}")
    try:
        PARTS[name]()
    except Exception as error:  # noqa: BLE001  the next part still runs
        traceback.print_exc()
        expect(name, "the part ran to its end", repr(error)[:400], "no error", False, "the check")
        if name == "clock":
            whole_again()
    say(f"── {name} took {time.time() - began:.0f} s, the load is {os.getloadavg()[0]:.1f}")
    with lock:  # the token of a preview link is worth nothing after its rollout, and still does not belong into a file
        text = re.sub(r"nca-preview=\w+", "nca-preview=TOKEN", json.dumps(results, indent=1))
    (kept / "result.json").write_text(text + "\n")


def main(args):
    global cluster, kept
    with timed(), Cluster("core", args.binary, args.out) as cluster:
        kept = args.out / "evidence"
        kept.mkdir()
        (kept / "version.txt").write_text((args.out / "version.txt").read_text())
        say((args.out / "version.txt").read_text().strip())
        beside = None
        for name in [p for p in PARTS if p in args.only]:  # the backup stays the last
            if name == "plain":  # its ten minutes pass beside the parts that kill no machine
                beside = threading.Thread(target=part, args=(name,))
                beside.start()
                continue
            if name == "backup" and beside:
                beside.join()
            part(name)
        if beside:
            beside.join()
    judged = [r for r in results if r["wanted"] is not None]
    bad = [r for r in judged if not r["ok"]]
    say(f"{len(judged) - len(bad)} of {len(judged)} as wanted")
    for r in bad:
        say(f"BAD [{r['part']}] {r['what']}: {r['value']} (wanted {r['wanted']}; {r['promised']})")
    return int(bool(bad))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("binary")
    parser.add_argument("out", type=Path)
    parser.add_argument("--only", nargs="+", choices=PARTS, default=list(PARTS))
    sys.exit(main(parser.parse_args()))
