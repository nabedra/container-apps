"""VSTEP-006: a rollout is moved, and a version is taken back, by hand at any moment.

    flock -o ~/nca1212.lock python3 check.py NCA OUT      the whole record, about 20 minutes
    python3 check.py NCA OUT --only back5 late    some of its parts
    python3 check.py NCA OUT --try                all of it with short waits and no wait for a quiet laptop

Each part has an app, 2,000 visitors and a history of its own, so nothing that goes wrong in one is there in the next:

  steps       (1) nobody commands anything, (2) the next step, (8) another list of steps at 20%
  shares      (2) an exact share in an app whose steps last 30 s, on from there, down, and to the end
  back5, back50, backkept, backfailed         (3) back at each of the four moments
  late        (4) back when the version before is gone
  between     (5) back over a revision that failed
  race        (6) two commands at the same time, ten times
  nothing     (7) nothing to move and nothing to go back to
  more        (8) not judged: a list at 20% whose next share, 60%, needs more pods than there are

Version 1 is image 1 and blue, version 2 image 2 and green, version 3 image 3, red, and answers 500 to everything.
All of them declare the same steps, so a way back that took steps would have some to take.

The negative control is the same check with a build whose rollback is a rollout like any other (control.diff):

    python3 check.py NCA_CONTROL OUT --name v006control --only back5 back50 backkept backfailed

OUT/evidence/ is what the evidence keeps. Exit 0: every number is as the record wants it.
"""
import argparse
import json
import os
import sys
import threading
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, Visits, say, timed, until  # noqa: E402
from nabedra_container_apps import Rollout  # noqa: E402

RATE, VISITORS = 200, 2000
ROUND = VISITORS / RATE  # seconds in which every visitor asks once
ENV = {"1": {"COLOR": "blue"}, "2": {"COLOR": "green"}, "3": {"COLOR": "red", "FAIL": "500"}}
# The record gives the bounds of 35 and 10. Those of 5, 20 and 50 are VSTEP-001's, 30 and 60 have those of 35 and 50.
NEAR = {5: (.03, .07), 10: (.07, .13), 20: (.17, .23), 30: (.26, .34), 35: (.31, .39), 50: (.46, .54), 60: (.56, .64)}

results = []


def expect(criterion, part, what, value, wanted, ok):
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": wanted, "ok": bool(ok)})
    say(f"  {'ok ' if ok else 'BAD'} ({criterion}) {what}: {value} (wanted {wanted})")


def note(criterion, part, what, value):
    """Something the record sets no limit for."""
    results.append({"criterion": criterion, "part": part, "what": what, "value": value, "wanted": None, "ok": True})
    say(f"      ({criterion}) {what}: {value}")


def quiet():
    if not options.short and os.getloadavg()[0] >= 8:
        say(f"waiting for a load below 8, it is {os.getloadavg()[0]:.1f}")
        until("a load below 8", 1800, lambda: os.getloadavg()[0] < 8, 2)


class Watch(threading.Thread):
    """What the status says of the rollout, four times a second."""

    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.rows, self.open = app, [], True
        self.start()

    def run(self):
        while self.open:
            at = time.time()
            try:
                status = cluster.status(self.app)
            except (RuntimeError, OSError):
                status = None
            if status is not None:
                self.rows.append((at, status.get("rollout") or {}, status))
            time.sleep(max(0, at + 0.25 - time.time()))

    def shares(self, start, end=float("inf")):
        return [rollout.get("share") for at, rollout, _ in self.rows if start <= at < end]

    def table(self, start):
        """One line for each change."""
        def side(rollout, name):
            return f"{rollout[name]['ready_pods']}/{rollout[name]['pods']}" if rollout else "-"

        lines, before = ["second\tshare\tstate\tnext\tnew_ready\told_ready\tapp\tmessage"], None
        for at, r, status in self.rows:
            row = [str(r.get("share", "-")), r.get("state", "-"), str(r.get("next", "-")), side(r, "new"), side(r, "old"),
                   str(status.get("state")), str(status.get("message") or "-")]
            if row != before:
                lines.append("\t".join([f"{at - start:.1f}", *row]))
            before = row
        return "\n".join(lines) + "\n"


class Part:
    """One app with its visitors, from its first version to its removal."""

    def __init__(self, name, steps=(5, 20, 50), wait=None, keep="10m", visitors=True):
        self.name, self.host, self.commands, self.visits, self.marks = name, f"{name}.test", [], None, {}
        self.rollout = Rollout(list(steps), wait=wait, keep=keep)
        quiet()
        say(f"── {name}, the laptop's load is {os.getloadavg()[0]:.1f}")
        self.loadavg = [round(os.getloadavg()[0], 1)]
        self.seen = max((e["cursor"] for e in cluster.events()), default=0)
        first = cluster.ended(self.deploy("1"))
        if not first or first["state"] != "ready":
            raise RuntimeError(f"version 1 did not start: {first}")
        self.earlier, self.earlier_images = cluster.get(f"/v3/apps/{name}"), self.images()
        self.returned = {"version 1": self.earlier}
        self.began = time.time()
        self.watch = Watch(name)
        self.load = cluster.visitors(self.host, name=name, get=RATE, visitors=VISITORS) if visitors else None
        if visitors:
            time.sleep(ROUND)

    def __enter__(self):
        return self

    def __exit__(self, kind, error, _):
        if error is not None and isinstance(error, Exception):
            traceback.print_exception(error)
            expect("-", self.name, "the part ran to its end", repr(error)[:300], "no error", False)
        self.stop()
        self.save()
        cluster.call("DELETE", f"/v3/apps/{self.name}")
        until(f"{self.name} is gone", 60, lambda: not cluster.containers(self.name), 1)
        return isinstance(error, Exception)

    def stop(self):
        """The visitors go. What they got is `visits` from here on."""
        self.watch.open = False
        self.watch.join(20)
        if self.load and self.visits is None:
            self.visits = self.load.stop()
            self.loadavg.append(round(os.getloadavg()[0], 1))
            held = self.load.sum
            say(f"  {len(self.visits)} requests, {len(self.visits.failed())} failed, {held}")
            expect("-", self.name, "requests a second", held["rate"], RATE, abs(held["rate"] / RATE - 1) < 0.02)
            note("-", self.name, "how late the latest 1% of them began (s), above 0.1 on a busy laptop", held["late_p99"])

    def deploy(self, version, rollout=None):
        self.marks[f"deploy {version}"] = time.time()
        return cluster.deploy(self.name, image=version, env=ENV[version], host=self.host, rollout=rollout or self.rollout)

    def images(self):
        """The images that the newest revision is pinned to."""
        return cluster.history(self.name)[0]["resolved_images"]

    def status(self):
        return cluster.status(self.name).get("rollout") or {}

    def at(self, share, limit=60, state="waiting"):
        """Waits until this share is in effect with the pods that it needs. The time, or an error."""
        if not until(f"{self.name} at {share}% and {state}", limit, lambda: (
                self.status().get("share"), self.status().get("state")) == (share, state), 0.1):
            raise RuntimeError(f"{self.name} did not get to {share}% and {state}: {cluster.status(self.name)}")
        return time.time()

    def command(self, action, api=None, cli=()):
        """`promote` or `rollback`, over the API with a body or as the command line on m1. Returns when it was sent and
        when it had returned. Refused: an error."""
        sent = time.time()
        if api is not None:
            answer = cluster.call("POST", f"/v3/apps/{self.name}:{action}", api)
            returned, right, said, why = time.time(), answer["status"] == 200, answer["body"], answer["body"]
        else:
            answer = cluster.on("m1", "nca", "app", action, self.name, *cli, "--json")
            returned, right, said, why = time.time(), answer.returncode == 0, answer.stdout, answer.stderr
        how = f"{action} {json.dumps(api) if api is not None else ' '.join(cli) + ' (nca)'}"
        self.commands.append({"what": how, "sent": round(sent - self.began, 3), "took": round(returned - sent, 3),
                              "said": said[:1500]})
        self.marks[how] = sent
        say(f"  {how}: {returned - sent:.2f} s")
        if not right:
            raise RuntimeError(f"{how} was refused: {why[:500]}")
        return sent, returned, json.loads(said)

    def shares(self, start, end):
        """The part of the visitors with version 2, in each whole round from `start` on."""
        return [round(self.visits.between(start + n * ROUND, start + (n + 1) * ROUND).share("2"), 4)
                for n in range(int((end - start + 0.01) // ROUND))]

    def moved(self, sent, end):
        """How many seconds after `sent` the last request began that got another version than its visitor had at `end`."""
        rows = self.visits.between(sent, end).answered()
        last = {v.visitor: v.version for v in sorted(rows, key=lambda v: v.end)}
        return round(max((v.begin for v in rows if v.version != last[v.visitor]), default=sent) - sent, 2)

    def stays(self, criterion, share, start, end, what):
        """From `start` to `end` the visitors, each single one of them, and the status stay at `share`."""
        low, high = NEAR[share]
        got = self.shares(start, end)
        expect(criterion, self.name, f"{what}: visitors with the new version, each {ROUND:g} s of {end - start:.0f} s",
               f"{min(got):.1%} to {max(got):.1%} in {len(got)}", f"{low:.0%} to {high:.0%}", all(low <= s <= high for s in got))
        there = self.visits.between(start, end)
        expect(criterion, self.name, f"{what}: visitors who got both versions in that time", len(there.mixed()), 0,
               not there.mixed())
        said = self.watch.shares(start, end)
        expect(criterion, self.name, f"{what}: the share in {len(said)} reads of the status", sorted(set(map(str, said))),
               [str(share)], set(said) == {share})

    def went_back(self, criterion, command, color="blue"):
        """What (3) wants of a way back, once its visitors are gone."""
        sent, returned, _ = command
        late = self.visits.between(returned + 1)
        wrong = [v for v in late if (v.version, v.image, v.color) != ("1", "1", color)]
        last = max((v.begin for v in self.visits.between(sent) if v.version not in ("1", None)), default=sent)
        expect(criterion, self.name, f"answers of another version among {len(late)} requests from 1 s after the return on",
               len(wrong), 0, late and not wrong)
        expect(criterion, self.name, "the last request that another version answered began after the return (s)",
               round(last - returned, 3), "less than 1", last - returned < 1)

    def declared(self, criterion, when):
        """What the cluster says is declared, against what it said of version 1."""
        now = self.returned[when] = cluster.get(f"/v3/apps/{self.name}")
        other = {k: (self.earlier.get(k), now.get(k)) for k in {*self.earlier, *now} - {"version"}
                 if self.earlier.get(k) != now.get(k)}
        expect(criterion, self.name, f"fields of the declaration that differ from version 1, {when}", other or 0, 0, not other)
        images = self.images()
        expect(criterion, self.name, f"the image is that of version 1, {when}", json.dumps(images)[:200], "the same digest",
               images and images == self.earlier_images)

    def over(self, deployment):
        """The way back is over: its deployment has ended, and only the 4 pods of version 1 are left."""
        state = (cluster.ended(deployment, 60) or {}).get("state")

        def alone():
            return [(c["image"], c["color"]) for c in cluster.containers(self.name)] == [("1", "blue")] * 4

        left = state == "ready" and bool(until(f"only version 1 in {self.name}", 60, alone, 1))
        say(f"  the way back ended {state}, only pods of version 1: {left}")
        time.sleep(3)
        return state, left

    def events(self):
        """Of the app, not of each pod."""
        return [{"second": round(e["timestamp"] / 1000 - self.began, 2), "type": e["type"],
                 "data": {k: v for k, v in e["data"].items() if k != "app_id"}}
                for e in cluster.events(self.seen, app=self.name) if e["type"].startswith("app.")]

    def save(self):
        info = {"loadavg": self.loadavg, "commands": self.commands, "events": self.events(),
                "marks": {k: round(v - self.began, 2) for k, v in self.marks.items()},
                "history": [{"revision": h["id"], "images": h["resolved_images"]} for h in cluster.history(self.name)],
                "declarations": self.returned}
        if self.load:
            info |= {"requests": len(self.visits), "failed": len(self.visits.failed()), "load": self.load.sum}
            (kept / f"{self.name}-visitors.tsv").write_text(self.visits.table(self.began, 1) + "\n")
            if failed := self.visits.failed():
                Visits(failed[:500]).save(kept / f"{self.name}-failed.tsv.gz")
        (kept / f"{self.name}-status.tsv").write_text(self.watch.table(self.began))
        lines = ",\n".join(f'"{k}": ' + (json.dumps(v) if not isinstance(v, list) else "[\n" + ",\n".join(
            " " + json.dumps(x) for x in v) + "]") for k, v in info.items())
        (kept / f"{self.name}.json").write_text("{" + lines + "}\n")


def no_failure(part, criterion):
    failed = part.visits.failed()
    expect(criterion, part.name, f"failed requests of {len(part.visits)}",
           len(failed), 0, len(part.visits) and not failed)


# ── the parts ──


def steps():
    with Part("steps") as part:
        part.deploy("2")
        start = part.at(5)
        time.sleep(HOLD + 2)
        go = part.command("promote", {})
        time.sleep(2 * ROUND + 5)

        # (8) at 20%
        pods, deployed = {c["id"] for c in cluster.containers("steps")}, time.time()
        part.deploy("2", Rollout([10, 30, 60], wait=None, keep="10m"))  # 20% has 2 pods for 50%, and 30% needs no more
        state = part.status()
        time.sleep(ROUND + 5)
        same = {c["id"] for c in cluster.containers("steps")}
        started = [x for x in cluster.pods_log.find(by="docker", e="start")
                   if x["alloc"].startswith("steps/") and x["t"] > deployed]
        to30 = part.command("promote", {})
        time.sleep(ROUND + 4)
        said30 = part.status()
        to60 = part.command("promote", {})
        at60 = part.at(60)
        time.sleep(ROUND + 4)
        said60 = part.status()
        part.stop()

        part.stays("1", 5, start + 1, start + 1 + HOLD, "without a command")
        moves = [e for e in part.events() if e["type"] == "app.rollout"
                 and start - part.began + 1 < e["second"] < go[0] - part.began]
        expect("1", "steps", "changes of the share without a command", len(moves), 0, not moves)

        expect("2", "steps", "the command to go on: every visitor has the version of 20% after (s)",
               part.moved(go[0], deployed), "at most 2", part.moved(go[0], deployed) <= 2)
        part.stays("2", 20, go[0] + 2, go[0] + 2 + 2 * ROUND, "at 20%")

        part.stays("8", 20, deployed, deployed + ROUND, "after the new list")
        expect("8", "steps", "the next step after the new list", state.get("next"), 30, state.get("next") == 30)
        expect("8", "steps", "pods that the new list started or stopped", [len(started), len(same ^ pods)], [0, 0],
               not started and same == pods)
        part.stays("8", 30, to30[0] + 2, to30[0] + 2 + ROUND, "the first command after it")
        expect("8", "steps", "the share after the first command", said30.get("share"), 30, said30.get("share") == 30)
        part.stays("8", 60, max(to60[0] + 2, at60), max(to60[0] + 2, at60) + ROUND, "the second command after it")
        expect("8", "steps", "the share after the second command", said60.get("share"), 60, said60.get("share") == 60)
        no_failure(part, "-")


def shares():
    with Part("shares", wait=f"{WAIT}s", keep="15s") as part:
        deployment = part.deploy("2")
        part.at(5)
        to35 = part.command("promote", cli=("--to", "35"))
        at35 = part.at(35)
        time.sleep(max(0, at35 + 2 + STAY - time.time()))
        on = part.command("promote", cli=())
        at50 = part.at(50)
        time.sleep(ROUND + 3)
        to10 = part.command("promote", cli=("--to", "10"))
        at10 = part.at(10)
        time.sleep(WAIT + ROUND + 3)
        to100 = part.command("promote", cli=("--to", "100"))
        ended = cluster.ended(deployment)
        until("the version before is gone", 90, lambda: not part.status() and {
            c["image"] for c in cluster.containers("shares")} == {"2"}, 1)
        time.sleep(3)
        part.stop()

        note("2", "shares", "--to 35 was in effect after (s)", round(at35 - to35[0], 2))
        part.stays("2", 35, at35 + 1, at35 + 1 + STAY, f"--to 35 for {STAY} s with steps of {WAIT} s")
        note("2", "shares", "the next command was in effect after (s)", round(at50 - on[0], 2))
        part.stays("2", 50, at50 + 1, at50 + 1 + ROUND, "the next command")
        note("2", "shares", "--to 10 was in effect after (s)", round(at10 - to10[0], 2))
        part.stays("2", 10, at10 + 1, at10 + 1 + ROUND * (WAIT // ROUND + 1), "--to 10")
        last = part.visits.last("1")
        note("2", "shares", "--to 100: the last request that version 1 answered began after (s)",
             round(last.begin - to100[0], 2))
        everybody = part.visits.between(last.end).share("2")
        expect("2", "shares", "--to 100: the end of the deployment, and the visitors with version 2 from then on",
               [ended and ended["state"], everybody], ["ready", 1.0], ended and ended["state"] == "ready" and everybody == 1)
        no_failure(part, "-")


def back(name, prepare):
    with Part(name) as part:
        prepare(part)
        command = part.command("rollback", {})
        part.declared("3", "as soon as the command returned")
        state, alone = part.over(command[2])
        part.declared("3", "at the end")
        part.stop()
        part.went_back("3", command)
        expect("3", name, "the way back ended, with the pods of version 1 alone", [state, alone], ["ready", True],
               state == "ready" and alone)
        no_failure(part, "3")
        part.visits.between(command[0] - 0.5, command[1] + 1.5).save(kept / f"{name}-around.tsv.gz")


def back5():
    def prepare(part):
        part.deploy("2")
        part.at(5)
        time.sleep(ROUND + 2)
    back("back5", prepare)


def back50():
    def prepare(part):
        part.deploy("2")
        part.at(5)
        part.command("promote", {})
        part.at(20)
        part.command("promote", {})
        part.at(50)
        time.sleep(ROUND + 2)
    back("back50", prepare)


def backkept():
    def prepare(part):
        ended = part.deploy("2")
        part.at(5)
        part.command("promote", {"to": 100})
        part.at(100, state="kept")
        say(f"  version 2 is {cluster.ended(ended)['state']}, version 1 is kept")
        time.sleep(ROUND + 2)
    back("backkept", prepare)


def backfailed():
    def prepare(part):
        ended = cluster.ended(part.deploy("3")) or {}
        say(f"  version 3: {ended.get('state')}: {ended.get('message')}")
        expect("3", "backfailed", "the rollout failed by itself", ended.get("state"), "failed", ended.get("state") == "failed")
        time.sleep(5)
    back("backfailed", prepare)


def gone(part):
    """Version 2 has everybody, and the time to go back is over: no pod of version 1 is left."""
    part.at(5)
    part.command("promote", {"to": 100})
    if not until("the version before is gone", 120, lambda: not part.status() and [
            c["image"] for c in cluster.containers(part.name)] == ["2"] * 4, 1):
        raise RuntimeError("the version before is still there")
    time.sleep(3)


def later(part, criterion):
    """The command deploys version 1 again. (4) wants that everybody has it within 30 s and without steps."""
    sent, returned, deployment = part.command("rollback", cli=())
    part.declared(criterion, "as soon as the command returned")
    state, alone = part.over(deployment)
    end = time.time()
    part.stop()
    last = max((v.begin for v in part.visits.between(sent) if v.version != "1"), default=sent)
    expect(criterion, part.name, "the versions of the answers in the last 3 s", dict(part.visits.between(end - 3).versions()),
           "only 1", set(part.visits.between(end - 3).versions()) == {"1"})
    expect("4", part.name, "the last request that version 1 did not answer began after (s)", round(last - sent, 2),
           "at most 30", last - sent <= 30)
    steps = {s for s in part.watch.shares(sent) if s is not None}
    moves = [e["data"] for e in part.events() if e["type"] == "app.rollout" and e["second"] > sent - part.began]
    expect("4", part.name, "shares of the status and changes of the share on the way back", [sorted(steps), moves],
           [[], []], not steps and not moves)
    expect(criterion, part.name, "the way back ended, with the pods of version 1 alone", [state, alone], ["ready", True],
           state == "ready" and alone)
    no_failure(part, "-")


def late():
    with Part("late", keep="10s") as part:
        part.deploy("2")
        gone(part)
        later(part, "4")


def between():
    with Part("between", keep="10s") as part:
        ended = cluster.ended(part.deploy("3")) or {}
        expect("5", "between", "the revision in between", ended.get("state"), "failed", ended.get("state") == "failed")
        part.deploy("2")
        gone(part)
        later(part, "5")


def race():
    with Part("race", visitors=False) as part:
        part.deploy("2")
        part.at(5)
        answers, apart, after = [], [], []
        for turn in range(10):
            if turn:
                part.command("promote", {"to": 5})
                until("5%", 10, lambda: part.status().get("share") == 5)
            seen = max(e["cursor"] for e in cluster.events())
            barrier, got = threading.Barrier(2), [None, None]

            def one(index):
                machine = cluster.machines[(turn + index) % 3]
                barrier.wait()
                sent = time.time()
                answer = cluster.call("POST", "/v3/apps/race:promote", {"from": 5}, endpoint=cluster.ip(machine))
                got[index] = sent, answer["status"], ((answer["json"] or {}).get("error") or {}).get("code")

            threads = [threading.Thread(target=one, args=(n,)) for n in (0, 1)]
            [t.start() for t in threads], [t.join() for t in threads]
            time.sleep(1)
            answers.append(sorted(g[1] for g in got))
            apart.append(round(abs(got[0][0] - got[1][0]) * 1000, 2))
            after.append((part.status().get("share"), [(e["data"].get("from"), e["data"].get("to")) for e in cluster.events(
                seen, kind="app.rollout", app="race")]))
            part.commands.append({"what": "two at once", "answers": [g[1:] for g in got], "apart_ms": apart[-1],
                                  "then": after[-1]})
            say(f"  {[g[1:] for g in got]}, sent {apart[-1]} ms apart, then {after[-1]}")
        expect("6", "race", f"answers of the two commands, sent at most {max(apart)} ms apart, {len(answers)} times",
               sorted(set(map(str, answers))), "[200, 409]", all(a == [200, 409] for a in answers))
        expect("6", "race", "the share after them, and its changes", sorted(set(map(str, after))), "(20, [(5, 20)])",
               all(a == (20, [(5, 20)]) for a in after))


def nothing():
    with Part("nothing", visitors=False) as part:
        def seen():
            return {"declaration": cluster.get("/v3/apps/nothing"), "history": cluster.history("nothing"),
                    "pods": sorted((p["id"], p["generation"], p["state"]) for p in cluster.pods("nothing")),
                    "containers": sorted((c["id"], c["started"]) for c in cluster.containers("nothing")),
                    "rollout": part.status(), "events": len(part.events()),
                    "revision": cluster.get("/v3/cluster/status")["revision"]}

        time.sleep(5)
        for action in ("promote", "rollback"):
            before = seen()
            answer = cluster.call("POST", f"/v3/apps/nothing:{action}", {})
            time.sleep(3)
            after = seen()
            part.commands.append({"what": action, "status": answer["status"], "said": answer["body"][:500]})
            say(f"  {action}: {answer['status']} {answer['body'][:300]}")
            expect("7", "nothing", f"the answer to `{action}`", answer["status"], 409, answer["status"] == 409)
            other = [k for k in before if before[k] != after[k]]
            expect("7", "nothing", f"what `{action}` changed", other or 0, 0, not other)


def more():
    with Part("more") as part:
        part.deploy("2")
        part.at(5)
        part.command("promote", {})
        part.at(20)
        time.sleep(3)
        listed = time.time()
        part.deploy("2", Rollout([60], wait=None, keep="10m"))
        until("a third pod of version 2", 60, lambda: (part.status().get("new") or {}).get("ready_pods") == 3)
        ready = time.time()
        time.sleep(ROUND + 1)
        to60 = part.command("promote", {})
        at60 = part.at(60)
        time.sleep(ROUND + 2)
        started = [round(x["t"] - listed, 2) for x in cluster.pods_log.find(by="docker", e="start")
                   if x["alloc"].startswith("more/") and listed < x["t"] < to60[0]]
        part.stop()
        note("8", "more", "pods that started after the list with 60%, before the command (s)", started)
        note("8", "more", "the third pod of version 2 was ready after (s)", round(ready - listed, 2))
        note("8", "more", "the share in the status until the command", sorted(set(map(str, part.watch.shares(listed, to60[0])))))
        note("8", "more", "visitors with version 2 until the command, each 10 s", part.shares(listed, to60[0]))
        note("8", "more", "the command was in effect after (s)", round(at60 - to60[0], 2))
        note("8", "more", "visitors with version 2 from then on, each 10 s", part.shares(at60 + 1, at60 + 1 + ROUND))
        note("8", "more", f"failed requests of {len(part.visits)}", len(part.visits.failed()))


PARTS = {f.__name__: f for f in (steps, shares, back5, back50, backkept, backfailed, late, between, race, nothing, more)}

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("binary")
parser.add_argument("out", type=Path)
parser.add_argument("--only", nargs="+", choices=PARTS, default=list(PARTS))
parser.add_argument("--try", action="store_true", dest="short")
parser.add_argument("--name", default="v006", help="of the cluster")
options = parser.parse_args()
HOLD, WAIT, STAY = (20, 20, 30) if options.short else (180, 30, 90)


def main():
    global cluster, kept
    with Cluster(options.name, options.binary, options.out) as cluster:
        kept = options.out / "evidence"
        kept.mkdir()
        cluster.image("3")
        (kept / "version.txt").write_text((options.out / "version.txt").read_text())
        for name in options.only:
            try:
                PARTS[name]()
            except Exception as error:  # its first version did not start, or its end could not be read
                traceback.print_exception(error)
                expect("-", name, "the part ran", repr(error)[:300], "no error", False)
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
sys.exit(bool(bad))
