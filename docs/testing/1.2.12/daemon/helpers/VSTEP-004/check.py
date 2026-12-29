"""The check of VSTEP-004: a version that breaks during a long rollout goes back, and a good one does not.

    python3 check.py NCA OUT [--lock FILE]                      the whole record, 21 minutes, 8 of them with the lock
    python3 check.py NEVER_FAILS OUT --control [--lock FILE]    the negative control, 2 minutes: (1) for (a) has to fail
    python3 check.py NCA OUT --steps 5 --wait 60                a cheap try of the check itself, 14 minutes. The three
                                                                exits of (7) take 48 s and have to be in one step

NEVER_FAILS is a release build with never-fails.diff. OUT is a new directory, and the evidence keeps OUT/keep/.
--lock is held, with the harness's own, only while times are measured: sentences (1) to (3). (4) to (7) are one app
each, side by side after that, and measure no time. Last and alone comes what no sentence asks for and what decides
nothing: 20 slow requests at once.

What each number is made of:

- What the new version got is what its pods logged, with the time at which they had read the request. The first broken
  one is the first that got no answer of the app, also when it hangs: the 3 s until it counts are inside the 20 s.
- A request failed when load.py got no whole answer below 500 in 30 s. It sends each one once.
- What happened to the containers is what Docker said on each machine.
"""
import argparse
import collections
import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, say, timed, until  # noqa: E402
from nabedra_container_apps import Rollout  # noqa: E402

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("binary")
parser.add_argument("out", type=Path)
parser.add_argument("--control", action="store_true")
parser.add_argument("--lock", help="held while times are measured")
parser.add_argument("--steps", default="5,50")
parser.add_argument("--wait", type=int, default=90, help="seconds of a step")
parser.add_argument("--only", default="web,slow,same,outage,exits,burst", help="which parts, for a try")
args = parser.parse_args()
STEPS, WAIT = [int(s) for s in args.steps.split(",")], args.wait
LOAD = {"get": 100, "post": 20, "who": "nothing", "timeout": 30}

# What the new version does, how long it may go on getting requests, how many may fail, and how its kind is named.
CASES = {
    "a": ({"FAIL": "500"}, 15, {"POST": 12}, r"\b500\b"),
    "b": ({"FAIL": "500", "FAIL_SHARE": "0.3"}, 90, {"POST": 12}, r"\b500\b"),
    "c": ({"FAIL": "close"}, 15, {"POST": 12}, r"connection closed"),
    "d": ({"FAIL": "hang"}, 20, {"GET": 15, "POST": 15}, r"no answer within 3 s"),
    "e": ({"FAIL": "500", "FAIL_AFTER": f"{40 * min(1, WAIT / 90):g}"}, 15, {"POST": 12}, r"\b500\b"),
}
AFTER = 35  # seconds that a case is still watched after its limit: a request may hang for 30 s
OF = re.compile(r"\b(\d+) of (?:its |the |their )?(\d+)\b")


class Told:
    """As Cluster.tell, but all of these containers change at one moment, `fire(at)`. What takes long on a busy
    laptop, a program in each container, is done before: a version that broke 0.3 s before the other would be worse."""

    def __init__(self, cluster, containers, **settings):
        text = "".join(f"{name}={value}\n" for name, value in settings.items())
        program = ("import os,sys,time;open('/tmp/next','w').write(sys.argv[1]);print('there',flush=True);"
                   "at=float(sys.stdin.readline());time.sleep(max(0,at-time.time()));os.rename('/tmp/next','/tmp/now')")
        self.waiting = [subprocess.Popen(
            ["docker", "exec", "-i", f"{cluster.prefix}-{c['machine']}",
             "docker", "exec", "-i", c["id"], "python3", "-c", program, text],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) for c in containers]
        for process in self.waiting:
            if process.stdout.readline() != "there\n":
                raise RuntimeError("a pod could not be told")

    def fire(self, at):
        """At the time `at`, or now when that is over. The app looks 20 times a second. Returns when it was."""
        at = max(at, time.time() + 0.3)
        for process in self.waiting:
            process.stdin.write(f"{at}\n")
            process.stdin.close()
        for process in self.waiting:
            if process.wait(at - time.time() + 30):
                raise RuntimeError("a pod could not be told")
        return at


class Check:
    def __init__(self, cluster, keep):
        self.cluster, self.keep, self.results, self.lock = cluster, keep, {}, threading.Lock()
        self.not_judged = {}
        self.log, self.apps, self.running = cluster.pods_log, [], True
        self.timeline = open(keep / "timeline.jsonl", "w", buffering=1)
        self.watcher = threading.Thread(target=self.watch, daemon=True)
        self.watcher.start()

    def watch(self):
        """Writes each change of what the API says about the apps, and every 10 s the load of the laptop."""
        last, turn = {}, 0
        while self.running:
            if turn % 5 == 0:
                self.note(load=os.getloadavg()[0])
            turn += 1
            for app in list(self.apps):
                try:
                    status = self.cluster.status(app)
                except (OSError, RuntimeError) as error:
                    status = {"message": repr(error)}
                rollout = status.get("rollout") or {}
                now = {"app": app, "message": status.get("message"), "state": status.get("state"),
                       **{k: rollout.get(k) for k in ("share", "next")}, "rollout": rollout.get("state")}
                if last.get(app) != now:
                    last[app] = now
                    self.note(**now)
            time.sleep(2)

    def note(self, **what):
        self.timeline.write(json.dumps({"t": round(time.time(), 2), **what}) + "\n")

    def result(self, sentence, right, **seen):
        with self.lock:
            self.results[sentence] = {"right": bool(right), **seen}
        say(f"{'ok ' if right else 'BAD'} {sentence} {json.dumps(seen)[:1500]}")

    # ── one app ──

    def first(self, app, **options):
        """Version 1 on 4 pods, serving for 12 s, and its load."""
        state = self.cluster.ended(self.cluster.deploy(app, image="1", host=f"{app}.test", scale=4, **options))["state"]
        if state != "ready":
            raise RuntimeError(f"version 1 of {app} is {state}")
        self.apps.append(app)
        load = self.cluster.visitors(f"{app}.test", name=app, **LOAD)
        time.sleep(12)
        return load

    def next(self, app, version, image="2", env=None):
        """Deploys a new version with the steps. `version` is the name in its answers and in its log."""
        cursor = self.cluster.events()[-1]["cursor"]
        deployment = self.cluster.deploy(app, image=image, host=f"{app}.test", scale=4,
                                         env={"VERSION": version, **(env or {})},
                                         rollout=Rollout(STEPS, wait=f"{WAIT}s", keep="10m"))
        say(f"{app}: version {version} deployed")
        return {**deployment, "app": app, "version": version, "cursor": cursor}

    def state(self, deployment):
        return self.cluster.get(f"/v3/deployments/{deployment['id']}")

    def events(self, deployment):
        return self.cluster.events(deployment["cursor"], app=deployment["app"])

    def moves(self, deployment):
        """Each change of the share as (seconds since 1970, from, to, by)."""
        return [(e["timestamp"] / 1000, *(e["data"].get(k) for k in ("from", "to", "by")))
                for e in self.events(deployment) if e["type"] == "app.rollout"]

    def share(self, deployment, share, limit):
        """When the share came into effect, or None when the rollout failed before. The deploy itself sets the first
        one, without an event."""
        def reached():
            moves = self.moves(deployment)
            if any(m[3] == "failure" for m in moves):
                return [None]
            rollout = self.cluster.status(deployment["app"]).get("rollout") or {}
            if share == 100:
                return [m[0] for m in moves if m[2] == 100]
            if rollout.get("share") == share and rollout["state"] == "waiting" and rollout["next_at"]:
                return [rollout["next_at"] / 1000 - WAIT]

        return (until(f"{deployment['app']} {deployment['version']} at {share}%", limit, reached, 1) or [None])[0]

    def end(self, deployment, limit):
        """Whether everybody has the new version and the 10 s after that are over, as numbers."""
        at = self.share(deployment, 100, limit)
        if at:
            time.sleep(max(0, at + 20 - time.time()))
        state, status, moves = self.state(deployment), self.cluster.status(deployment["app"]), self.moves(deployment)
        rollout = status.get("rollout") or {}
        return {"passed": bool(at) and state["state"] == "ready" and rollout.get("share") == 100
                and [m[1:] for m in moves] == [(a, b, "time") for a, b in zip(STEPS, [*STEPS[1:], 100])],
                "deploy": state["state"], "rollout": rollout.get("state"), "share": rollout.get("share"),
                "message": status.get("message"),
                "moves": [[round(m[0] - deployment["at"], 1), *m[1:]] for m in moves]}

    def failed(self, deployment):
        """What the API says of a rollout that failed: the deployment, and the event that ended it."""
        state = self.state(deployment)
        moves = [m for m in self.moves(deployment) if m[3] == "failure"]
        return {"failed": state["state"] == "failed", "message": state.get("message"),
                "failed_after_s": round(moves[0][0] - deployment["at"], 1) if moves else None,
                "failure_events": len(moves)}

    def pods_of(self, app, version):
        return [c for c in self.cluster.containers(app) if c["version"] == version]

    # ── (1), (2), (3) ──

    def web(self, names):
        load = self.first("web")
        kept, counts = [], {}
        for name in names:
            env, limit, may_fail, kind = CASES[name]
            old = self.cluster.containers("web")
            old = [c for c in old if c["version"] == "1"]
            deployment = self.next("web", name, env=env)
            first = until(f"a broken request at {name}", 180, lambda: next(
                (x for x in self.log.find(e="request", version=name) if x["got"] != "answer"), None))
            if not first:
                raise RuntimeError(f"no request broke at {name}: {self.cluster.status('web')}")
            time.sleep(max(0, first["t"] + limit + AFTER - time.time()))

            got = self.log.find(e="request", version=name)
            rows = load.visits().between(deployment["at"], first["t"] + limit + AFTER - 31)
            last = got[-1]["t"] - first["t"]
            after = [v for v in rows.between(got[-1]["t"] + 0.5) if v.version]
            logged = {x["id"] for x in got}  # what a client got from the new version has to be in its log
            unlogged = [v for v in rows if v.version == name and str(v.id) not in logged]
            self.result(f"1{name}", last <= limit and not unlogged
                        and {(v.version, v.ingress) for v in after} == {("1", "m1"), ("1", "m2")},
                        last_request_after_s=round(last, 2), limit_s=limit, requests_it_got=len(got),
                        broken=sum(x["got"] != "answer" for x in got), answered_but_not_logged=len(unlogged),
                        first_broken_after_deploy_s=round(first["t"] - deployment["at"], 1),
                        then_answered=dict(collections.Counter(f"version {v.version} over {v.ingress}" for v in after)))

            failed = collections.Counter(v.method for v in rows.failed())
            ids = {x["id"] for x in got if x["got"] != "answer"}
            saved = [v for v in rows if str(v.id) in ids and v.status == 200]
            how = collections.Counter(f"{v.method} {v.status} {v.reason or ''}".strip() for v in rows.failed())
            self.result(f"2{name}", all(failed[m] <= may_fail.get(m, 0) for m in failed)
                        and sum(failed.values()) <= max(may_fail.values()),
                        failed=dict(failed), requests=len(rows), may_fail=may_fail, how=dict(how),
                        broken_but_answered=len(saved),
                        slowest_of_them_s=round(max((v.end - v.begin for v in saved), default=0), 2))

            ids = {c["id"] for c in old}
            touched = [x for x in self.log.find(by="docker") if x["container"] in ids and x["t"] >= deployment["at"]]
            now = {c["id"]: c for c in self.cluster.containers("web", running=False)}
            same = [c for c in old if now.get(c["id"], {}).get("running") and now[c["id"]]["started"] == c["started"]
                    and now[c["id"]]["restarts"] == c["restarts"]]
            state, status, events = self.state(deployment), self.cluster.status("web"), self.events(deployment)

            def names(text):
                numbers = OF.search(text or "")
                return bool(numbers) and re.search(kind, text, re.I) is not None \
                    and 3 <= int(numbers[1]) <= int(numbers[2]) <= len(got)

            telling = [e for e in events if OF.search(json.dumps(e["data"]))]
            self.result(f"3{name}", len(old) == len(same) == 4 and not touched and state["state"] == "failed"
                        and names(status["message"]) and len(telling) == 1 and names(json.dumps(telling[0]["data"])),
                        old_containers=len(old), untouched=len(same),
                        docker_did=[(x["e"], x["alloc"]) for x in touched],
                        deploy=state["state"], status=status["message"],
                        events=[(e["type"], e["data"]) for e in events if not e["type"].startswith("pod.")])
            counts[name] = len(got)
            kept += ["\t".join((name, f"{x['t'] - first['t']:.3f}", x["method"], x["got"], x["pod"], x["id"] or "-"))
                     for x in got]
            (self.keep / f"by-second-{name}.tsv").write_text(rows.table(first["t"], 1) + "\n")
            rows.failed().save(self.keep / f"failed-{name}.tsv")
        # Nor did one get a request after its case was looked at, until the next one was deployed or the end.
        later = {name: len(self.log.find(e="request", version=name)) - count for name, count in counts.items()}
        self.result("1 later", not any(later.values()), requests=later)
        (self.keep / "requests-at-the-new-versions.tsv").write_text(
            "\n".join(["case\tsecond\tmethod\tgot\tpod\tid", *kept]) + "\n")
        load.stop()
        self.result("load", load.sum["late_p99"] < 0.1, **load.sum)

    # ── (4) ──

    def slow(self):
        """20 requests to an address that only the new version is asked for, over all the steps. Their cookie is one
        that an answer of the new version has set, so all of them go there, without the preview."""
        load = self.first("slow", env={"LOG": "1"})
        deployment = self.next("slow", "2", env={"LOG": "1"})
        mine = until("a visitor of version 2", 120, lambda: next(
            (v for v in load.visits() if v.version == "2" and "nca-rollout=" in (v.set or "")), None), 0.5)
        cookie = re.search(r"nca-rollout=\d{4}", mine.set)[0]
        span = len(STEPS) * WAIT - 12  # the last one is answered before the steps are over
        began = time.time()
        asks = self.cluster.visitors("slow.test", name="slow-asks", path="/slow/5", get=20 / span, post=0, visitors=1,
                                     who="cookie", cookie=cookie, timeout=30, seconds=span - 0.1)
        asks.process.wait(span + 60)
        rows = asks.stop()
        ids, pods = {str(v.id) for v in rows}, self.ids("slow")  # the other load is far past these numbers
        old = [x for x in self.log.find(e="request", version="1")
               if x["id"] in ids and x["t"] > began and x["container"] in pods]
        end = self.end(deployment, WAIT * len(STEPS) + 60)
        shares = [(0, STEPS[0])] + [(at, to) for at, _, to, _ in self.moves(deployment)]
        good = [v for v in rows if v.status == 200 and v.version == "2" and v.end - v.begin >= 5]
        self.result("4", len(rows) == len(good) == 20 and not old, asked=len(rows), got_200_of_the_new=len(good),
                    took_s=[round(f(v.end - v.begin for v in rows), 2) for f in (min, max)],
                    asked_the_version_before=len(old), over=dict(collections.Counter(v.ingress for v in rows)),
                    at_share=dict(collections.Counter(max(s for s in shares if s[0] <= v.begin)[1] for v in rows)),
                    then=end)
        load.stop()

    # ── (5) ──

    def same(self):
        env = {"FAIL": "500", "FAIL_SHARE": "0.1"}
        load, ends = self.first("same", env=env), []
        for number, image in enumerate("212", 1):
            version = f"same{number}"
            deployment = self.next("same", version, image=image, env=env)
            end = self.end(deployment, WAIT * len(STEPS) + 120)
            pods = self.ids("same")
            asked = collections.Counter((x["version"], x["got"] != "answer") for x in self.log.find(e="request")
                                        if x["container"] in pods and x["t"] >= deployment["at"])
            end["broken"] = {v: f"{asked[v, True]} of {asked[v, True] + asked[v, False]}" for v, _ in asked}
            ends.append(end)
            say(f"same: {end}")
        self.result("5", len(ends) == 3 and all(e["passed"] for e in ends), passed=sum(e["passed"] for e in ends),
                    deploys=ends)
        load.stop()

    def ids(self, app):
        """The containers that the app has had."""
        return {x["container"] for x in self.log.find(by="docker") if x["alloc"].split("/")[0] == app}

    # ── (6) ──

    def outage(self):
        """All pods of both versions answer 500 for 20 s, once in the middle of each step."""
        load = self.first("outage")
        deployment, seen = self.next("outage", "2"), []
        for share in STEPS:
            began = self.share(deployment, share, WAIT + 120)
            if not began:
                break
            at = began + WAIT / 2 - 10
            time.sleep(max(0, at - 20 - time.time()))  # by then the pods of the next share are there
            pods = self.cluster.containers("outage")
            at = Told(self.cluster, pods, FAIL=500, FAIL_FOR=20).fire(at)
            time.sleep(max(0, at + 23 - time.time()))
            ids = {c["id"] for c in pods}
            told = [x["t"] - at for x in self.log.find(e="told") if x["container"] in ids and abs(x["t"] - at) < 5]
            rows = load.visits().between(at + 0.1, at + 19.9)
            got = collections.Counter(x["version"] for x in self.log.find(e="request", got="500")
                                      if at - 1 < x["t"] < at + 22 and x["container"] in ids)
            seen.append({"share": share, "second_of_the_step": round(at - began, 1), "pods": len(pods),
                         "pods_told_within_s": round(max(told) - min(told), 3) if len(told) == len(pods) else None,
                         "requests": len(rows), "failed": len(rows.failed()), "broken_at": dict(got)})
        end = self.end(deployment, WAIT + 120)
        self.result("6", end["passed"] and len(seen) == len(STEPS) and all(
            s["requests"] == s["failed"] > 0 and s["pods_told_within_s"] is not None and len(s["broken_at"]) == 2
            for s in seen), outages=seen, then=end)
        load.stop()

    # ── (7) ──

    def exits(self):
        load = self.first("exits")

        # One container of the new version exits once, 3 s after it got ready.
        deployment = self.next("exits", "early", env={"READY_AFTER": "8"})  # time to get there before it is ready
        pod = until("a pod", 120, lambda: next(iter(self.log.find(e="start", version="early")), None))
        told = Told(self.cluster, [{"machine": pod["machine"], "id": pod["container"]}], EXIT_AFTER=0)
        ready = until("it is ready", 120, lambda: next(
            iter(self.log.find(e="ready", container=pod["container"])), None), 0.05)
        told.fire(ready["t"] + 3)
        time.sleep(20)
        died = self.died(deployment, "early")
        end = self.failed(deployment)
        self.result("7 one early exit", end["failed"] and len(died) == 1, exits=len(died),
                    after_ready_s=[round(x["t"] - ready["t"], 2) for x in died], **end)

        for name, old_too in (("late", False), ("both", True)):
            deployment = self.next("exits", name)
            olds = self.pods_of("exits", "1")
            began = self.share(deployment, STEPS[0], 120)
            if not began:
                raise RuntimeError(f"{name} never began: {self.failed(deployment)}")
            time.sleep(max(0, began + 15 - time.time()))
            rounds = []
            for number in range(3):
                # In turn, so that no container exits three times: that would be a crash loop, another rule.
                pods = self.pods_of("exits", name)
                chosen = [pods[number % 2]]
                if old_too:  # as often for each pod: one of two here, two of four there
                    chosen += [olds[(2 * number + i) % len(olds)] for i in range(len(olds) // len(pods) or 1)]
                at = Told(self.cluster, chosen, EXIT_AFTER=0).fire(0)
                back = until("the containers are ready again", 60, lambda: all(any(
                    x["container"] == c["id"] and x["t"] > at for x in self.log.find(e="ready")) for c in chosen), 0.5)
                time.sleep(max(0, at + 15 - time.time()))
                end = self.failed(deployment)
                new, old = self.died(deployment, name), self.died(deployment, "1")
                rounds.append({"second_of_the_rollout": round(at - began, 1),
                               "exits_new": len(new), "pods_new": len(pods),
                               "exits_old": len(old), "pods_old": len(olds), "back": bool(back), **end})
                say(f"exits {name}: {rounds[-1]}")
                if end["failed"]:
                    break
            if old_too:
                end = self.end(deployment, (WAIT + 60) * len(STEPS) + 60)
                self.result("7 three exits at both", len(rounds) == 3 and end["passed"]
                            and [r["exits_new"] for r in rounds] == [1, 2, 3]
                            and rounds[-1]["exits_old"] / rounds[-1]["pods_old"] >= 3 / rounds[-1]["pods_new"],
                            rounds=rounds, then=end)
            else:
                self.result("7 three late exits", [r["failed"] for r in rounds] == [False, False, True]
                            and [r["exits_new"] for r in rounds] == [1, 2, 3], rounds=rounds)
        load.stop()

    # ── not judged ──

    def burst(self):
        """The 20 requests of (4) at one moment, 15 s into the first step: whether that stops a good version."""
        load = self.first("burst", env={"LOG": "1"})
        deployment = self.next("burst", "2", env={"LOG": "1"})
        began = self.share(deployment, STEPS[0], 120)
        cookie = re.search(r"nca-rollout=\d{4}", until("a visitor of version 2", 60, lambda: next(
            (v for v in load.visits() if v.version == "2" and "nca-rollout=" in (v.set or "")), None), 0.5).set)[0]
        time.sleep(max(0, began + 15 - time.time()))
        before = self.cluster.status("burst")["rollout"]
        asks = self.cluster.visitors("burst.test", name="burst-asks", path="/slow/5", get=2000, post=0, visitors=20,
                                     who="cookie", cookie=cookie, timeout=30, seconds=0.00975)
        asks.process.wait(60)
        rows = asks.stop()
        time.sleep(max(0, rows[0].begin + 20 - time.time()))
        moves = [m for m in self.moves(deployment) if m[3] == "failure"]
        load.stop()
        self.not_judged["20 slow requests at once"] = {
            "sent": len(rows), "within_s": round(rows[-1].begin - rows[0].begin, 3),
            "over": dict(collections.Counter(v.ingress for v in rows)),
            "second_of_the_step": round(rows[0].begin - began, 1),
            "requests_of_the_new_before": before["new"]["requests"], "stopped": bool(moves),
            "stopped_after_s": round(moves[0][0] - rows[0].begin, 2) if moves else None,
            "deploy": self.state(deployment)["state"], "message": self.cluster.status("burst")["message"],
            "answers": dict(collections.Counter(
                f"{v.status} of version {v.version} {v.reason or ''}".strip() for v in rows)),
            "took_s": sorted(round(v.end - v.begin, 2) for v in rows)}
        say(f"not judged: {json.dumps(self.not_judged)}")

    def died(self, deployment, version):
        """The exits that Docker saw of this version's containers since the deployment. A pod that NCA stops ends
        with 0, as those of a version that has failed do."""
        ids = {x["container"] for x in self.log.find(e="start", version=version)} & self.ids(deployment["app"])
        return [x for x in self.log.find(e="die", by="docker") if x["container"] in ids and x["t"] >= deployment["at"]
                and x["exit_code"] == 1]


def attempt(check, part):
    """One part. A fault of the check is written down and is no verdict."""
    try:
        getattr(check, part)()
    except Exception as error:
        traceback.print_exc()
        check.result(f"fault in {part}", False, error=repr(error))


def main():
    parts = ["web"] if args.control else args.only.split(",")
    name = "v004control" if args.control else "v004"
    with contextlib.ExitStack() as cluster_life:
        with contextlib.ExitStack() as quiet:
            if args.lock and "web" in parts:
                lock = quiet.enter_context(open(args.lock, "a"))
                say("waiting for the lock")
                fcntl.flock(lock, fcntl.LOCK_EX)
            if "web" in parts:
                quiet.enter_context(timed())
            started = time.time()
            cluster = cluster_life.enter_context(Cluster(name, args.binary, args.out))
            keep = args.out / "keep"
            keep.mkdir()
            check = Check(cluster, keep)
            if "web" in parts:
                try:
                    check.web("a" if args.control else "abcde")
                except Exception as error:
                    traceback.print_exc()
                    check.result("fault in web", False, error=repr(error))
                say(f"timed part over after {time.time() - started:.0f} s")
        if len(parts) > ("web" in parts):  # nothing here is measured in seconds, but a build would disturb it
            until("a load below 8", 900, lambda: os.getloadavg()[0] < 8, 2)
        rest = [threading.Thread(target=attempt, args=(check, p), daemon=True)
                for p in parts if p not in ("web", "burst")]
        for thread in rest:
            thread.start()
        for thread in rest:
            thread.join()
        if "burst" in parts:  # after everything that is judged, and it decides nothing
            try:
                check.burst()
            except Exception as error:
                traceback.print_exc()
                check.not_judged["fault"] = repr(error)
        check.running = False
        check.watcher.join(30)
        took = round(time.time() - started)
        (keep / "result.json").write_text(json.dumps(
            {"build": (args.out / "version.txt").read_text().split(), "steps": STEPS, "wait_s": WAIT, "took_s": took,
             "loads": {load.path.stem: load.sum for load in cluster.loads if Path(f"{load.path}.sum").exists()},
             "results": check.results, "not_judged": check.not_judged}, indent=1) + "\n")
        (keep / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in cluster.events()))
        (keep / "docker.jsonl").write_text("".join(json.dumps(x) + "\n" for x in check.log.find(by="docker")))
    bad = [sentence for sentence, seen in check.results.items() if not seen["right"]]
    say(f"{len(check.results) - len(bad)} of {len(check.results)} right after {took} s, not: {bad}")
    if args.control:
        say(f"the control {'fails (1) for (a), as the record says' if '1a' in bad else 'PASSED (1) for (a)'}")
        return 0 if "1a" in bad else 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
