"""VSTEP-007: the version before stays whole for as long as it is needed.

    python3 check.py NCA OUT                    the whole record, about 22 minutes, in two clusters
    python3 check.py NCA OUT --only kill scale  some of its parts
    python3 check.py NCA OUT --try              all of it with short waits and no wait for a quiet laptop

The negative control is the same measurement on the release build of 1.2.11, whose apps cannot declare steps. A drained
machine and a killed one each get a cluster of their own:

    python3 check.py NCA_1.2.11 OUT --control --only faileddrain
    python3 check.py NCA_1.2.11 OUT --control --only failed

Each part has an app, visitors and a history of its own. The first half of (3), which (4) repeats, is read as its 8 pods
of version 1: a version that failed gets no request, so how many pods it has is noted and not judged.

  kill         (1) (7) a machine with a pod of version 1 is killed at 5%
  scale        (3) (7) 4 pods, 8 pods and 4 again at 5%
  auto         (5) (6) (7) an app that scales with requests, one that scales with memory, one that may sleep
  drain        (2) (7) a machine with a pod of version 1 is drained at 5%. A drained machine does not come back, so this
               is the last part of its cluster
  failed       (4) (7) version 2 fails by itself, then as `kill` and as the first half of `scale`
  faileddrain  not in the criteria, but in the specification, and the control needs it: version 2 fails by itself, then
               a machine is drained

Version 1 is image 1 and blue, version 2 image 2 and green. After a failure version 2 answers 500 to everything, so a
pod of version 1 that came back with its variables would be green and break as well.

When a pod is ready is what the pod itself logged, from its ready check to its end or to the end of its machine. The
status of the API is read beside it, four times a second. What it answers is what the visitors got.

OUT/evidence/ is what the evidence keeps. Exit 0: every number is as the record wants it, or in the control as its
negative control says.
"""
import argparse
import collections
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, Visits, room_to_boot, say, timed, until  # noqa: E402
from nabedra_container_apps import Autoscale, Metric, Rollout  # noqa: E402

RATE, VISITORS, PODS = 100, 1000, 4
POST = 20  # of the 100 a second at 5%: NCA sends a GET that broke once more, and a POST never
BLUE, GREEN = {"COLOR": "blue"}, {"COLOR": "green"}
OWN = {"1": ("1", "blue"), "2": ("2", "green")}  # what each version has to answer
BACK, GROWN = 120, 60  # seconds that (1) and (3) give

results = []


def expect(criterion, part, what, value, wanted, ok):
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": wanted, "ok": bool(ok)})
    say(f"  {'ok ' if ok else 'BAD'} ({criterion}) {what}: {value} (wanted {wanted})")


def note(criterion, part, what, value):
    """Something the record sets no limit for."""
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": None, "ok": True})
    say(f"      ({criterion}) {what}: {value}")


class Watch(threading.Thread):
    """What the status says, four times a second."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.rows, self.errors, self.open = app, [], [], True
        self.start()

    def run(self):
        while self.open:
            at = time.time()
            try:
                status = cluster.status(self.app)
                self.rows.append((at, status.get("rollout") or {}, status))
            except (RuntimeError, OSError) as error:
                self.errors.append(f"{at:.1f} {error!r}")
            time.sleep(max(0, at + 0.25 - time.time()))

    def between(self, start, end=float("inf")):
        return [row for row in self.rows if start <= row[0] < end]

    def table(self, start):
        """One line for each change."""
        lines, before = ["second\tshare\tstate\tnew_ready\told_ready\twanted\tready\tapp\tmessage"], None
        for at, r, status in self.rows:
            sides = [f"{r[side]['ready_pods']}/{r[side]['pods']}" if r else "-" for side in ("new", "old")]
            row = [str(r.get("share", "-")), r.get("state", "-"), *sides, str(status["desired_pods"]),
                   str(status["ready_pods"]), str(status.get("state")), str(status.get("message") or "-")]
            if row != before:
                lines.append("\t".join([f"{at - start:.1f}", *row]))
            before = row
        return "\n".join(lines) + "\n"


Life = collections.namedtuple("Life", "ready end image color pod container machine alloc generation")


def settled(counts, wanted):
    """The moment from which on a count is what was wanted, until its end. None: it is not at the end."""
    other = [index for index, (_, n) in enumerate(counts) if n != wanted]
    last = other[-1] if other else -1
    return counts[last + 1][0] if last + 1 < len(counts) else None


class Part:
    """One app with its visitors, from its first version to its removal."""

    def __init__(self, name, env=BLUE, **declaration):
        self.name, self.marks, self.visits, self.loads, self.extra = name, {}, None, [], {}
        self.declaration = {"host": f"{name}.test", "scale": PODS, **declaration}
        if not options.control:
            self.declaration = {"rollout": Rollout([5, 50], wait=None, keep="20s"), **self.declaration}
        self.seen = max((e["cursor"] for e in cluster.events()), default=0)
        self.began = time.time()
        say(f"── {name}, the laptop's load is {os.getloadavg()[0]:.1f}")
        self.loadavg = [round(os.getloadavg()[0], 1)]
        first = cluster.ended(self.deploy("1", env))
        if not first or first["state"] != "ready":
            raise RuntimeError(f"version 1 of {name} did not start: {first}")
        self.watch = Watch(name)

    def __enter__(self):
        return self

    def __exit__(self, kind, error, _):
        if isinstance(error, Exception):
            traceback.print_exception(error)
            expect("-", self.name, "the part ran to its end", repr(error)[:300], "no error", False)
        self.stop()
        self.save()
        cluster.call("DELETE", f"/v3/apps/{self.name}")
        until(f"{self.name} is gone", 60, lambda: not cluster.containers(self.name), 1)
        return isinstance(error, Exception)

    def mark(self, what):
        self.marks[what] = time.time()
        return self.marks[what]

    def deploy(self, version, env, **changes):
        deployment = cluster.deploy(self.name, image=version, env=env, **{**self.declaration, **changes})
        self.marks[" ".join(["deploy", version, *(f"scale {n}" for n in changes.values())])] = deployment["at"]
        return deployment

    def visit(self, rate=RATE, visitors=VISITORS, name=None, post=0, **more):
        self.loads.append((rate, cluster.visitors(self.declaration["host"], name=name or self.name, get=rate - post,
                                                  post=post, visitors=visitors, **more)))

    def stop(self):
        """The visitors go. What they got is `visits` from here on."""
        self.watch.open = False
        self.watch.join(20)
        if not self.loads or self.visits is not None:
            return
        self.visits = Visits()
        for asked, load in self.loads:
            got, held = load.stop(), load.sum
            self.visits += got
            expect("-", self.name, "requests a second, and those that were recorded", [held["rate"], len(got)],
                   [asked, held["requests"]], abs(held["rate"] / asked - 1) < 0.02 and len(got) == held["requests"])
            note("-", self.name, "how late the latest 1% of them began (s), above 0.1 on a busy laptop", held["late_p99"])
        self.visits.sort(key=lambda v: v.begin)
        self.loadavg.append(round(os.getloadavg()[0], 1))

    def rollout(self):
        return cluster.status(self.name).get("rollout") or {}

    def at(self, share, limit=90, state="waiting"):
        """Waits until this share is in effect with the pods that it needs."""
        if not until(f"{self.name} at {share}% and {state}", limit, lambda: (
                lambda r: (r.get("share"), r.get("state")) == (share, state))(self.rollout()), 0.1):
            raise RuntimeError(f"{self.name} did not get to {share}% and {state}: {cluster.status(self.name)}")
        return self.mark(f"{share}%")

    def promote(self):
        answer = cluster.call("POST", f"/v3/apps/{self.name}:promote", {})
        if answer["status"] != 200:
            raise RuntimeError(f"promote of {self.name}: {answer['status']} {answer['body'][:300]}")

    def to_5(self):
        """Version 1 with visitors, then version 2 at 5%."""
        self.visit(post=POST)
        time.sleep(SOME)
        self.deploy("2", GREEN)
        at = self.at(5)
        time.sleep(SOME)
        return at

    def fail(self):
        """Version 1 with visitors, then version 2, which breaks every request. Only GET, because a POST that version 2
        broke is lost, as it should be."""
        self.visit()
        time.sleep(SOME)
        ended = cluster.ended(self.deploy("2", {**GREEN, "FAIL": "500"})) or {}
        expect("4", self.name, "version 2 failed by itself", [ended.get("state"), ended.get("message")], "failed",
               ended.get("state") == "failed")
        time.sleep(15)  # past everything that a trial still does
        self.mark("failed")

    # ── its pods ──

    def lives(self):
        """Each time that a container of the app was ready: from the pass of its ready check to its end, by its own
        log, by Docker, or by the end of its machine."""
        lines = cluster.pods_log.find()
        mine = {x["container"]: x for x in lines if x.get("alloc", "").split("/")[0] == self.name}
        lines += [{"t": t, "e": "down", "machine": machine, "container": None} for machine, t in downs]
        out, now = [], {}
        for x in sorted(lines, key=lambda x: x["t"]):
            c = x["container"]
            if x["e"] == "down":
                out += [now.pop(c)._replace(end=x["t"]) for c in list(now) if now[c].machine == x["machine"]]
            elif c not in mine:
                continue
            elif x["e"] == "ready" and c not in now:
                now[c] = Life(x["t"], None, x["image"], x["color"], x["pod"], c, x["machine"], mine[c]["alloc"],
                              mine[c]["generation"])
            elif x["e"] in ("term", "exit", "die") and c in now and x["t"] >= now[c].ready:
                out.append(now.pop(c)._replace(end=x["t"]))
        return sorted([*out, *now.values()], key=lambda life: life.ready)

    def ready(self, version, at=None):
        """The pods of a version that are ready at a moment, now without one."""
        at = at or time.time()
        return [x for x in self.lives() if x.image == version and x.ready <= at and (x.end is None or x.end > at)]

    def counts(self, version, start, end):
        """[(seconds after start, how many are ready)] at the start and at each change until `end`."""
        lives = [x for x in self.lives() if x.image == version]
        moments = {t for x in lives for t in (x.ready, x.end) if t and start < t < end}
        return [(round(t - start, 2), sum(x.ready <= t and (x.end is None or x.end > t) for x in lives))
                for t in [start, *sorted(moments)]]

    def answers(self, criterion, pods, start, what):
        """Each of these pods answered since `start`, and only what its version answers."""
        asked = collections.defaultdict(collections.Counter)
        for v in self.visits.between(start):
            if v.pod:
                asked[v.pod][v.image, v.color] += 1
        got = [dict(asked[x.pod]) for x in pods]
        expect(criterion, self.name, f"{what}: what each of the {len(pods)} pods answered",
               [" and ".join(f"{n} times image {i} {c}" for (i, c), n in one.items()) or "nothing" for one in got],
               "each one, and only image 1 blue", pods and all(set(one) == {OWN["1"]} for one in got))

    def no_other(self, criterion="-"):
        """No visitor got the image of one version with the color of the other."""
        mixed = collections.Counter((v.image, v.color) for v in self.visits if v.version)
        expect(criterion, self.name, "the images and colors that all visitors got",
               {f"image {i} {c}": n for (i, c), n in sorted(mixed.items())}, "image 1 blue, image 2 green",
               set(mixed) <= set(OWN.values()))

    def victim(self):
        """A machine that is neither ingress nor the leader and has a pod of version 1, best also one of version 2."""
        leader, there = cluster.leader(), cluster.containers(self.name)
        fit = [m for m in ("m4", "m3") if m != leader and any((c["machine"], c["image"]) == (m, "1") for c in there)]
        if not fit:
            raise RuntimeError(f"no machine to take away: leader {leader}, {[(c['machine'], c['image']) for c in there]}")
        machine = max(fit, key=lambda m: any((c["machine"], c["image"]) == (m, "2") for c in there))
        lost = [f"image {c['image']} {c['color']} slot {c['slot']}" for c in there if c["machine"] == machine]
        say(f"  {machine} goes (leader {leader}) with {lost}")
        self.extra.setdefault("taken away", []).append({"machine": machine, "leader": leader, "pods": lost})
        return machine

    def failures(self, *killed):
        """(7): `killed` are the kills of this part, as (begin, end) of the command."""
        bad = [v for v in self.visits if v.version is None or v.status != 200]
        flying = [v for v in bad if any(v.begin <= end and v.end >= begin for begin, end in killed)]
        rest = [v for v in bad if v not in flying]
        if killed:
            slowest = max((v.end - v.begin for begin, end in killed for v in self.visits.between(begin - 10, end + BACK)), default=0)
            note("7", self.name, "the slowest answer around the kill (s)", round(slowest, 2))
            note("7", self.name, "failed requests that had begun when the machine was gone, so in flight there", len(flying))
        expect("7", self.name, f"other failed requests of {len(self.visits)}", len(rest), 0, self.visits and not rest)
        for v in rest[:5]:
            say(f"      {v.begin - self.began:.2f} s to {v.end - self.began:.2f} s, {v.ingress}, {v.status} {v.reason} "
                f"version {v.version} pod {v.pod}, over a used connection: {v.reused}")
        self.bad = bad

    def save(self):
        lives = [{**x._asdict(), "ready": round(x.ready - self.began, 2), "container": x.container[:12],
                  "end": round(x.end - self.began, 2) if x.end else None} for x in self.lives()]
        events = [{"second": round(e["timestamp"] / 1000 - self.began, 2), "type": e["type"],
                   "data": {k: v for k, v in e["data"].items() if k != "app_id"}}
                  for e in cluster.events(self.seen, app=self.name)]
        info = {"loadavg": self.loadavg, "marks": {k: round(v - self.began, 2) for k, v in self.marks.items()},
                **self.extra, "api_errors": self.watch.errors, "events": events, "ready_pods": lives}
        if self.loads:
            info |= {"load": [load.sum for _, load in self.loads]}
            (kept / f"{self.name}-visitors.tsv").write_text(self.visits.table(self.began, 2) + "\n")
            if bad := getattr(self, "bad", None) or self.visits.failed():
                Visits(bad[:500]).save(kept / f"{self.name}-failed.tsv.gz")
        (kept / f"{self.name}-status.tsv").write_text(self.watch.table(self.began))
        lines = ",\n".join(f'"{k}": ' + (json.dumps(v) if not isinstance(v, list) else "[\n" + ",\n".join(
            " " + json.dumps(x) for x in v) + "]") for k, v in info.items())
        (kept / f"{self.name}.json").write_text("{" + lines + "}\n")


def kill(part):
    """(1): (the machine, when the command began, when it was over, the pods that were ready)."""
    machine, before = part.victim(), {x.container for x in part.ready("1")}
    begin = part.mark(f"kill {machine}")
    end = cluster.kill(machine)
    downs.append((machine, begin))
    return machine, begin, end, before


def healed(part, criterion, killed):
    """Waits for (1), and gives the visitors some time with the pods. Returns what `judge_healed` needs."""
    _, begin, _, _ = killed
    until(f"{PODS} pods of version 1 are ready", BACK + 30 - (time.time() - begin), lambda: len(part.ready("1")) >= PODS, 0.5)
    time.sleep(SOME + 5)  # a pod gets requests once each ingress has loaded it
    return time.time()


def judge_healed(part, criterion, killed, seen):
    machine, begin, end, before = killed
    counts = part.counts("1", begin, seen)
    since = settled(counts, PODS)
    note(criterion, part.name, "pods of version 1 that were ready, by seconds after the kill", counts)
    expect(criterion, part.name, f"{PODS} pods of version 1 are ready again, and stay, after (s), counted from the kill of "
           f"{machine}", since, f"at most {BACK}", counts[0][1] < PODS and since is not None and since <= BACK)
    pods = part.ready("1", seen)
    new = [x for x in part.lives() if x.image == "1" and x.container not in before and begin < x.ready < seen]
    note(criterion, part.name, "pods of version 1 that came back", [
        f"image {x.image} {x.color}, slot {x.alloc.split('/')[-1]} on {x.machine} after {x.ready - begin:.1f} s" for x in new])
    part.answers(criterion, pods, begin + (since or 0), "after it")


def machine_back(part, machine):
    cluster.start(machine)
    part.mark(f"{machine} is back")
    if not until("four active machines", 120, lambda: [m["state"] for m in cluster.get("/v3/machines")["items"]] == ["active"] * 4, 1):
        raise RuntimeError(f"the machines are {cluster.get('/v3/machines')['items']}")
    time.sleep(SOME)


def scaled(part, scale, env):
    """The app is declared with another number of pods. Returns when that was sent and until when it was watched."""
    sent = part.deploy("2", env, scale=scale)["at"]
    until(f"{scale} pods of version 1", GROWN + 20, lambda: len(part.ready("1")) == scale, 0.5)
    time.sleep(max(0, sent + 20 - time.time()))
    time.sleep(HOLD)
    return sent, time.time()


def judge_scaled(part, criterion, scale, new, sent, seen):
    """(3): how long each version took to its number, and that it stays there. `new` None: no number is wanted."""
    for version, wanted in (("1", scale), ("2", new)):
        counts = part.counts(version, sent, seen)
        note(criterion, part.name, f"scaled to {scale}: ready pods of version {version}, by seconds after it", counts)
        if wanted is None:
            continue
        since = settled(counts, wanted)
        expect(criterion, part.name, f"scaled to {scale}: {wanted} pods of version {version} are ready, and stay, after (s)",
               since, f"at most {GROWN}", since is not None and since <= GROWN)


# ── the parts ──


def part_kill():
    with Part("kill") as part:
        at5 = part.to_5()
        killed = kill(part)
        seen = healed(part, "1", killed)
        during = [r for _, r, _ in part.watch.between(at5, seen)]
        said = part.rollout()
        part.stop()
        expect("1", "kill", "the share all the time", sorted({str(r.get("share")) for r in during}), ["5"],
               {r.get("share") for r in during} == {5})
        judge_healed(part, "1", killed, seen)
        note("1", "kill", "what the status says of version 1 at the end", said.get("old"))
        note("1", "kill", "what the status says of version 2 at the end", said.get("new"))
        part.no_other("1")
        part.failures(killed[1:3])
        machine_back(part, killed[0])


def part_scale():
    with Part("scale") as part:
        at5 = part.to_5()
        up = scaled(part, 8, GREEN)
        eight, said8, containers = part.ready("1"), part.rollout(), {c["id"] for c in cluster.containers("scale")}
        down = scaled(part, 4, GREEN)
        left, said4 = cluster.containers("scale"), part.rollout()
        during = [r for _, r, _ in part.watch.between(at5, down[1])]
        part.stop()
        judge_scaled(part, "3", 8, 4, *up)
        part.answers("3", eight, up[0], "scaled to 8")
        judge_scaled(part, "3", 4, 2, *down)
        expect("3", "scale", "scaled to 4: the containers that remain", dict(collections.Counter(
            f"image {c['image']} {c['color']}" for c in left)), {"image 1 blue": 4, "image 2 green": 2},
            sorted((c["image"], c["color"]) for c in left) == [OWN["1"]] * 4 + [OWN["2"]] * 2)
        expect("3", "scale", "scaled to 4: those of them that are new or started again",
               sum(c["id"] not in containers or c["restarts"] > 0 for c in left), 0,
               all(c["id"] in containers and not c["restarts"] for c in left))
        for scale, said in ((8, said8), (4, said4)):
            pods = [said.get(side, {}).get("ready_pods") for side in ("old", "new")]
            expect("3", "scale", f"scaled to {scale}: ready pods of version 1 and 2 in the status", pods, [scale, scale // 2],
                   pods == [scale, scale // 2])
        expect("3", "scale", "the share all the time", sorted({str(r.get("share")) for r in during}), ["5"],
               {r.get("share") for r in during} == {5})
        part.no_other("3")
        part.failures()


def drained(part):
    """A machine is drained. Returns when that was sent, until when it was watched, and the pods that were ready."""
    machine, before = part.victim(), {x.container for x in part.ready("1")}
    sent = part.mark(f"drain {machine}")
    answer = cluster.drain(machine)
    if answer["status"] >= 300:
        raise RuntimeError(f"drain of {machine}: {answer['status']} {answer['body'][:300]}")
    until(f"no pod of {part.name} on {machine}", 120, lambda: not any(
        c["machine"] == machine for c in cluster.containers(part.name)), 0.5)
    part.mark(f"{machine} is empty")
    time.sleep(SOME + 15)
    return sent, time.time(), before


def judge_drained(part, criterion, drain):
    sent, seen, before = drain
    counts = part.counts("1", sent - 1, seen)
    expect(criterion, part.name, "the fewest pods of version 1 that were ready at any moment, by their own logs",
           min(n for _, n in counts), PODS, min(n for _, n in counts) >= PODS)
    note(criterion, part.name, "pods of version 1 that were ready, by seconds from 1 s before the drain on", counts)
    if not options.control and criterion == "2":
        said = [r["old"]["ready_pods"] if r else None for _, r, _ in part.watch.between(sent - 1, seen)]
        expect(criterion, part.name, f"the same in {len(said)} reads of the status", min(n or 0 for n in said), PODS,
               said and min(n or 0 for n in said) >= PODS)
    moved = [x for x in part.lives() if x.container not in before and sent < x.ready < seen and x.image == "1"]
    note(criterion, part.name, "pods of version 1 that moved", [
        f"image {x.image} {x.color}, slot {x.alloc.split('/')[-1]} to {x.machine} after {x.ready - sent:.1f} s" for x in moved])
    part.answers(criterion, moved, sent, "after the drain, those that moved")
    return moved


def part_drain():
    with Part("drain") as part:
        at5 = part.to_5()
        drain = drained(part)
        during = [r for _, r, _ in part.watch.between(at5, drain[1])]
        part.stop()
        expect("2", "drain", "the share all the time", sorted({str(r.get("share")) for r in during}), ["5"],
               {r.get("share") for r in during} == {5})
        judge_drained(part, "2", drain)
        part.no_other("2")
        part.failures()


def part_failed():
    with Part("failed") as part:
        part.fail()
        killed = kill(part)
        seen = healed(part, "4", killed)
        machine_back(part, killed[0])
        until(f"{PODS} pods of version 1", 60, lambda: len(part.ready("1")) == PODS, 0.5)
        up = scaled(part, 8, {**GREEN, "FAIL": "500"})
        eight, state = part.ready("1"), cluster.status("failed")
        part.stop()
        judge_healed(part, "4", killed, seen)
        judge_scaled(part, "4", 8, None, *up)
        part.answers("4", eight, up[0], "scaled to 8")
        expect("4", "failed", "the state of the app at the end, and the share", [
            state["state"], (state.get("rollout") or {}).get("share")], ["failed", None],
            state["state"] == "failed" and not state.get("rollout"))
        part.no_other("4")
        part.failures(killed[1:3])


def part_faileddrain():
    with Part("faileddrain") as part:
        part.fail()
        drain = drained(part)
        part.stop()
        moved = judge_drained(part, "spec", drain)
        part.no_other("spec")
        part.failures()
        came_back.extend((x.image, x.color) for x in moved)


def flying(visits, start, end):
    """[(from, to, how many requests were under way)] from `start` to `end`."""
    now, since, out = 0, start, []
    for t, change in sorted([(v.begin, 1) for v in visits] + [(v.end, -1) for v in visits]):
        if start <= t < end:
            out.append((since, t, now))
            since = t
        now += change
    return out


def part_auto():
    """Requests: 44 a second that take 0.8 s each are 35 at once, and with 10 for each pod that is 4 pods. If the load
    of a version were counted for itself, 17 at 50% would be 2 pods. Each ingress machine has visitors of its own, so
    that the load is constant at each of them: they report at different moments. Memory: a pod always has some 88% of the target, so 4
    pods stay 4, while a sum over both versions would be 6 or more, and one version alone at the first step 2."""
    quick = {"max": 12, "scale_up_cooldown": "5s", "scale_down_cooldown": "10s"}
    memory = {"rules": [Metric.memory(target=55)], **quick}
    ballast = {"MEMORY": "46"}
    with Part("requests", scale=Autoscale(min=1, rules=[Metric.requests(concurrent=10)], **quick)) as requests, \
            Part("memory", env={**BLUE, **ballast}, scale=Autoscale(min=PODS, **memory)) as mem:
        time.sleep(45)  # until the memory of all 4 pods was measured
        # From here on it may shrink as well. That is no new version, only another scale.
        mem.declaration["scale"] = Autoscale(min=1, **memory)
        mem.deploy("1", {**BLUE, **ballast})
        for m in ("m1", "m2"):
            requests.visit(22, 220, f"requests-{m}", path="/slow/0.8", to=f"{m}={cluster.ip(m)}")
        mem.visit(20, 200)
        if not until("4 pods wanted by both", 120, lambda: all(cluster.status(a)["desired_pods"] == 4 and cluster.status(
                a)["ready_pods"] == 4 for a in ("requests", "memory")), 1):
            raise RuntimeError(f"{cluster.status('requests')} {cluster.status('memory')} {cluster.get('/v3/apps/memory/metrics')}")
        start = requests.mark("4 pods wanted")
        mem.marks["4 pods wanted"] = start
        note("5", "memory", "the memory of the app's pods before the rollout", cluster.get("/v3/apps/memory/metrics"))

        time.sleep(max(0, start + STEP - time.time()))
        with Part("sleepy", scale=Autoscale(min=0, max=4, scale_up_cooldown="5s", scale_down_cooldown=f"{COOLDOWN}s")) as sleepy, \
                Part("twin", scale=Autoscale(min=0, max=4, scale_up_cooldown="5s", scale_down_cooldown=f"{COOLDOWN}s")) as twin:
            sleepy.deploy("2", GREEN)
            quiet_from = sleepy.at(5)
            for part in (requests, mem):
                part.deploy("2", GREEN if part is requests else {**GREEN, **ballast})
            for share in (5, 50):
                for part in (requests, mem):
                    part.at(share)
                time.sleep(STEP)
                for part in (requests, mem):
                    note("5", part.name, f"what the status says at {share}%", {
                        side: part.rollout()[side]["ready_pods"] for side in ("old", "new")})
                    part.mark(f"end of {share}%")
                    part.promote()
            quiet_to = time.time()
            slept = [(round(at - quiet_from, 1), s["message"]) for at, _, s in twin.watch.rows if s["desired_pods"] == 0]
            awake = sleepy.watch.between(quiet_from, quiet_to)
            pods = [r["old"]["ready_pods"] + r["new"]["ready_pods"] if r else 0 for _, r, _ in awake]
            left = cluster.containers("sleepy")
            expect("6", "sleepy", f"without a request for {quiet_to - quiet_from:.0f} s, with a cooldown of {COOLDOWN} s: the "
                   f"fewest pods wanted in {len(awake)} reads", min(s["desired_pods"] for _, _, s in awake), 1,
                   min(s["desired_pods"] for _, _, s in awake) >= 1 and quiet_to - quiet_from > COOLDOWN + 60)
            expect("6", "sleepy", "the fewest ready pods of both versions", min(pods), 2, min(pods) == 2)
            expect("6", "sleepy", "its containers are those of before", [(c["image"], c["color"], c["restarts"]) for c in left],
                   "one of each version, never stopped", sorted((c["image"], c["color"], c["restarts"]) for c in left) == [
                       (*OWN["1"], 0), (*OWN["2"], 0)] and all(c["started"] < quiet_from for c in left))
            expect("6", "twin", "the same app without a rollout slept after (s)", slept[:1], "within the same time", slept)
            sleepy.stop(), twin.stop()

        for part in (requests, mem):
            if not until(f"the version before of {part.name} is gone", 120, lambda: not part.rollout() and {
                    c["image"] for c in cluster.containers(part.name)} == {"2"}, 0.5):
                raise RuntimeError(f"{part.name}: the version before is still there: {cluster.status(part.name)}")
            part.mark("the version before is gone")
        time.sleep(STEP)
        end = time.time()
        requests.stop(), mem.stop()
        for part in (requests, mem):
            marks = {**part.marks, "end": end}
            rows, phases = part.watch.between(start, end), {}
            for name, a, b in (("before", start, marks["deploy 2"]), ("until 5%", marks["deploy 2"], marks["5%"]),
                               ("at 5%", marks["5%"], marks["end of 5%"]), ("at 50%", marks["end of 5%"], marks["end of 50%"]),
                               ("at 100%", marks["end of 50%"], marks["the version before is gone"]),
                               ("after", marks["the version before is gone"], end)):
                phases[f"{name}, {b - a:.0f} s"] = sorted({s["desired_pods"] for _, _, s in part.watch.between(a, b)})
            expect("5", part.name, f"the numbers of pods wanted in {len(rows)} reads of the status", phases, "only 4",
                   rows and {s["desired_pods"] for _, _, s in rows} == {4})
            part.no_other("5")
            part.failures()
        # A laptop that stands still for half a second is a load of 50, for which 5 pods are right. So whether the load
        # was constant at the moment of a wrong number says whose fault it is.
        for m in ("m1", "m2"):
            under = flying(requests.visits.where(ingress=m), start, end)
            off = [(a, b, n) for a, b, n in under if not 16 <= n <= 20]
            note("5", "requests", f"requests under way at once at {m}", {
                "fewest": min(n for *_, n in under), "most": max(n for *_, n in under),
                "not 16 to 20 for s": round(sum(b - a for a, b, _ in off), 2), "of s": round(end - start),
                "in the seconds": sorted({int(a - requests.began) for a, *_ in off})[:40]})
        note("5", "memory", "the memory of the app's pods after the rollout", cluster.get("/v3/apps/memory/metrics"))


CLUSTERS = [("v007", ["kill", "scale", "auto", "drain"]), ("v007failed", ["failed", "faileddrain"])]
PARTS = {name: globals()[f"part_{name}"] for _, names in CLUSTERS for name in names}

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("binary")
parser.add_argument("out", type=Path)
parser.add_argument("--only", nargs="+", choices=PARTS, default=list(PARTS))
parser.add_argument("--try", action="store_true", dest="short")
parser.add_argument("--control", action="store_true")
options = parser.parse_args()
SOME, HOLD, STEP, COOLDOWN = (5, 5, 40, 20) if options.short else (15, 20, 90, 30)
came_back = []


def main():
    global cluster, kept, downs
    options.out.mkdir(parents=True)
    kept = options.out / "evidence"
    kept.mkdir()
    for name, parts in CLUSTERS:
        parts = [part for part in parts if part in options.only]
        if not parts:
            continue
        downs = []
        room_to_boot()  # both clusters have a killed machine that boots again
        with Cluster(name, options.binary, options.out / name, machines=4) as cluster:
            (kept / "version.txt").write_text((options.out / name / "version.txt").read_text())
            for part in parts:
                try:
                    PARTS[part]()
                except Exception as error:  # its first version did not start, or its end could not be read
                    traceback.print_exception(error)
                    expect("-", part, "the part ran", repr(error)[:300], "no error", False)
                (kept / "result.json").write_text(json.dumps(results, indent=1) + "\n")


if options.short:
    main()
else:
    with timed():
        main()
bad = [r for r in results if not r["ok"]]
say(f"{len(results) - len(bad)} of {len(results)} as wanted")
for r in bad:
    say(f"BAD ({r['criterion']}) {r['part']}: {r['what']}: {r['value']} (wanted {r['wanted']})")
if options.control:
    if "faileddrain" in options.only:
        green = bool(came_back) and all(one == ("1", "green") for one in came_back)
        say(f"control: the pods that were drained came back as {came_back}, as the record says: {green}")
        sys.exit(not green)
    sys.exit(not any(r["criterion"] == "4" for r in bad))
sys.exit(bool(bad))
