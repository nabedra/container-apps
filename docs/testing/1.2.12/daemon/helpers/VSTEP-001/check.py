"""VSTEP-001: a new version reaches the visitors step by step.

    python3 check.py NCA OUT              the record: 5, 20 and 50 %, 60 s each, keep 60 s. About 6 minutes
    python3 check.py NCA OUT --control    the negative control: NCA is the release build of 1.2.11, and the same app has
                                          no declaration. The same measurement of (1) has to fail. About 3 minutes
    python3 check.py NCA OUT --steps 50 --wait 10 --keep 10 --visitors 500       a short try, no verdict on the record

OUT is a new directory, and OUT/evidence is what the evidence keeps. Exit 0: every sentence holds, or in the control
(1) does not. 1: a sentence does not hold. 3: the laptop was too slow for a verdict.

Who says what, so that the product does not grade itself:
  the visitors (load.py)       which version each request got, when a share came into effect and when it changed
  the pods and Docker          when each pod was ready and when it ended
  the API                      only what (6) is about, and when the deployment became ready
"""
import argparse
import gzip
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, say, timed, until  # noqa: E402
from visits import good  # noqa: E402

BANDS = {5: (0.03, 0.07), 20: (0.17, 0.23), 50: (0.46, 0.54)}  # of sentence (1)
PODS = 4

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("nca")
parser.add_argument("out", type=Path)
parser.add_argument("--control", action="store_true")
parser.add_argument("--steps", type=lambda text: [int(s) for s in text.split(",")], default=[5, 20, 50])
parser.add_argument("--wait", type=int, default=60)
parser.add_argument("--keep", type=int, default=60)
parser.add_argument("--visitors", type=int, default=2000)
args = parser.parse_args()
STEPS, WAIT, KEEP = args.steps, args.wait, args.keep


class Watch:
    """Asks the API four times a second for the app's status and the state of the deployment."""

    def __init__(self, cluster, app, deployment):
        self.rows, self.errors, self.over = [], [], threading.Event()
        self.ask = lambda: (cluster.status(app), cluster.get(f"/v3/deployments/{deployment}")["state"])
        self.thread = threading.Thread(target=self.follow, daemon=True)
        self.thread.start()

    def follow(self):
        while not self.over.wait(0.25):
            asked = time.time()
            try:
                status, deployment = self.ask()
            except Exception as error:  # noqa: BLE001  the check reports it, and goes on asking
                self.errors.append(f"{asked:.1f} {error!r}")
                continue
            self.rows.append({"asked": asked, "told": time.time(), "deployment": deployment, "state": status["state"],
                              "message": status.get("message"), "rollout": status.get("rollout")})

    def seen(self, predicate):
        return any(predicate(row) for row in list(self.rows))

    def stop(self):
        self.over.set()
        self.thread.join(60)
        return self.rows


def share_is(share):
    return lambda row: bool(row["rollout"]) and row["rollout"]["share"] >= share


def changes(visits, count):
    """When the share came into effect and when it grew, up to `count` times, as the visitors saw it. The first is the
    first answer of version 2. After that a visitor who got version 1 in this step gets version 2 only when the share
    has grown. Five of them within a second, so that one odd answer is no step. The first second of a step does not
    count: the two ingress machines need not change at the same instant."""
    first = visits.first("2")
    found = [first.begin] if first else []
    while found and len(found) <= count:
        had, moved = set(), []
        for v in visits.between(found[-1] + 1).answered():
            if v.version == "1":
                had.add(v.visitor)
            elif v.visitor in had:
                had.discard(v.visitor)
                moved.append(v.begin)
                if len(moved) >= 5 and moved[-1] - moved[-5] <= 1:
                    found.append(moved[-5])
                    break
        else:
            break
    return found


def shares(visits, times, steps):
    """Sentence (1), the same for both builds: the part of the visitors with version 2 between two of `times`."""
    out = []
    for share, start, end in zip(steps, times, times[1:]):
        step, (low, high) = visits.between(start, end), BANDS[share]
        part = step.share("2")
        out.append({"step": share, "seconds": round(end - start, 2), "visitors": len(step.visitors()),
                    "with_2": round(part, 4), "wanted": [low, high], "holds": low <= part <= high,
                    "with_2_by_ingress": {m: round(step.where(ingress=m).share("2"), 4) for m in ("m1", "m2")},
                    "requests": len(step), "requests_with_2": round(step.request_share("2"), 4)})
    return out


def lives(cluster, app):
    """[(ready, ended or None, image, container)] of each pod of the app: the moment it passed its ready check, by its
    own log, and the first of its end: told to stop, by its own log, or gone, by Docker."""
    lines = cluster.pods_log.find()
    mine = {x["container"] for x in lines if x.get("alloc", "").split("/")[0] == app}
    out, open_ = [], {}
    for x in lines:
        if x["container"] not in mine:
            continue
        if x["e"] == "ready":
            open_[x["container"]] = (x["t"], x["image"])
        elif x["e"] in ("term", "die", "exit") and x["container"] in open_:
            ready, image = open_.pop(x["container"])
            out.append((ready, x["t"], image, x["container"]))
    return sorted(out + [(ready, None, image, c) for c, (ready, image) in open_.items()], key=lambda life: life[0])


def ready_at(pods, image, t):
    return sum(i == image and ready <= t and (end is None or t < end) for ready, end, i, _ in pods)


def ready_between(pods, image, start, end):
    """[(seconds after start, how many are ready)] at the start and at each change until `end`."""
    moments = {t for ready, gone, i, _ in pods if i == image for t in (ready, gone) if t and start < t < end}
    return [(round(t - start, 2), ready_at(pods, image, t)) for t in [start, *sorted(moments)]]


def slow(load, asked):
    """What makes the load no measure, or None."""
    if abs(load["rate"] / asked - 1) > 0.02 or load["late_p99"] > 0.1:
        return f"the load held {load['rate']} of {asked} requests a second, late_p99 {load['late_p99']} s"
    return None


def keep_files(cluster, visits, began, extra):
    folder = args.out / "evidence"
    folder.mkdir()
    (folder / "version.txt").write_text((args.out / "version.txt").read_text())
    (folder / "by-second.tsv").write_text(visits.table(began, 1) + "\n")
    for name, value in extra.items():
        if name.endswith(".gz"):
            with gzip.open(folder / name, "wt") as file:
                file.write(value)
        else:
            (folder / name).write_text(value)
    return folder


def by_visitor(visits, times):
    """One line for each visitor: how many answers of version 1 and 2 it got in each step, as 6/0."""
    parts = [visits.between(a, b) for a, b in zip(times, [*times[1:], float("inf")])]
    count = {}
    for index, part in enumerate(parts):
        for v in part.answered():
            count.setdefault(v.visitor, [[0, 0] for _ in parts])[index][v.version == "2"] += 1
    head = ["visitor", *(f"step_{s}" for s in STEPS), "after"][:len(parts) + 1]
    return "\n".join(["\t".join(head), *("\t".join([str(who), *(f"{a}/{b}" for a, b in got)])
                                         for who, got in sorted(count.items()))]) + "\n"


def control():
    with timed(), Cluster("v001control", args.nca, args.out) as cluster:
        app = {"host": "web.test", "scale": PODS}
        say(f"version 1: {cluster.ended(cluster.deploy('web', image='1', **app))['state']}")
        load = cluster.visitors("web.test", get=200, visitors=args.visitors)
        time.sleep(20)
        deployment = cluster.deploy("web", image="2", **app)
        state = cluster.ended(deployment)["state"]
        time.sleep(max(0, deployment["at"] + WAIT + 15 - time.time()))
        visits = load.stop()
        began = visits.first("2").begin
        first = shares(visits, [began, began + WAIT], STEPS)[0]
        result = {"control": True, "deployment": state, "sentence_1_first_step": first,
                  "last_answer_of_1_after_s": round(visits.last("1").end - began, 2),
                  "requests": len(visits), "failed": len(visits.failed()), "load": load.sum,
                  "slow": slow(load.sum, 200), "fails_1_as_it_should": not first["holds"]}
        folder = keep_files(cluster, visits.between(began - 5, began + 20), began,
                            {"result.json": json.dumps(result, indent=1) + "\n"})
        say(json.dumps(result, indent=1))
        say(f"evidence in {folder}")
        return 3 if result["slow"] else int(first["holds"])


def record():
    from nabedra_container_apps import Rollout
    with timed(), Cluster("v001", args.nca, args.out) as cluster:
        app = {"host": "web.test", "scale": PODS, "rollout": Rollout(STEPS, wait=f"{WAIT}s", keep=f"{KEEP}s")}
        first, other = cluster.deploy("web", image="1", **app), cluster.deploy("other", image="1", host="other.test")
        say(f"version 1: web {cluster.ended(first)['state']}, other {cluster.ended(other)['state']}")
        load = cluster.visitors("web.test", get=200, visitors=args.visitors)
        time.sleep(20)  # every visitor has asked, at both ingress machines
        cursor = cluster.events()[-1]["cursor"]
        deployment = cluster.deploy("web", image="2", **app)
        watch = Watch(cluster, "web", deployment["id"])

        # Sentence (7), while the other app is in the middle of its steps.
        middle = STEPS[min(1, len(STEPS) - 1)]
        until(f"{middle} % in the status", 60 + (WAIT + 30) * 2, lambda: watch.seen(share_is(middle)))
        time.sleep(WAIT / 3)
        side = cluster.visitors("other.test", name="other", get=100, visitors=200)
        time.sleep(3)
        plain = cluster.deploy("other", image="2", host="other.test")
        plain_state = cluster.ended(plain)["state"]
        time.sleep(15)
        plain_visits = side.stop()

        until("the deployment is ready", (WAIT + 30) * len(STEPS) + 60,
              lambda: watch.seen(lambda row: row["deployment"] in ("ready", "failed", "superseded")))
        old = {pod[3] for pod in lives(cluster, "web") if pod[2] == "1"}
        until("the old pods are gone", KEEP + 90, lambda: old <= {
            x["container"] for x in cluster.pods_log.find(e="die")})
        time.sleep(10)
        visits, rows = load.stop(), watch.stop()
        left = [(c["machine"], c["alloc"], c["image"], c["generation"]) for c in cluster.containers("web", running=False)]
        events = cluster.events(after=cursor, app="web")
        pods, plain_pods = lives(cluster, "web"), lives(cluster, "other")
        dead = {x["container"]: x["t"] for x in cluster.pods_log.find(e="die")}
        final = cluster.get(f"/v3/deployments/{deployment['id']}")

        result = judge(visits, load.sum, rows, watch.errors, events, pods, dead, left, final, deployment["at"])
        ready = max((r for r, _, image, _ in plain_pods if image == "2"), default=None)
        after = plain_visits.between(ready + 4) if ready else plain_visits
        result["7"] = {
            "deployment": plain_state, "new_pods_ready": sum(p[2] == "2" for p in plain_pods),
            "last_answer_of_1_after_the_last_pod_was_ready_s": round(plain_visits.last("1").end - ready, 2) if ready else None,
            "answers_from_4_s_on": dict(after.versions()), "failed": len(plain_visits.failed()), "load": side.sum,
            "during": f"the step of {middle} %",
            "holds": ready is not None and sum(p[2] == "2" for p in plain_pods) == PODS
            and set(after.versions()) == {"2"} and len(after) >= 500}
        result["slow"] = slow(load.sum, 200) or slow(side.sum, 100)
        result["holds"] = {s: result[s]["holds"] for s in "1234567"}
        times = result["times"]["visitors_saw"]
        folder = keep_files(cluster, visits, times[0] if times else deployment["at"], {
            "result.json": json.dumps(result, indent=1) + "\n",
            "events.json": json.dumps([{k: e[k] for k in ("type", "timestamp", "data")} for e in events], indent=1) + "\n",
            "status.jsonl.gz": "".join(json.dumps(row) + "\n" for row in rows),
            "pods.json": json.dumps({"web": pods, "other": plain_pods}, indent=1) + "\n",
            "visitors.tsv.gz": by_visitor(visits, times) if times else "",
            "other-by-second.tsv": plain_visits.table(ready, 1) + "\n"})
        say(json.dumps(result, indent=1))
        say(f"evidence in {folder}")
        return 3 if result["slow"] else int(not all(result["holds"].values()))


def judge(visits, load, rows, errors, events, pods, dead, left, final, at):
    """Sentences (1) to (6)."""
    times = changes(visits, len(STEPS))
    whole = len(times) == len(STEPS) + 1
    changed = [e for e in events if e["type"] == "app.rollout"]
    committed = {(e["data"].get("from"), e["data"].get("to")): e["timestamp"] / 1000 for e in changed}
    after = [*STEPS[1:], 100]
    result = {"steps": STEPS, "wait_s": WAIT, "keep_s": KEEP, "times": {
        "deployed": at, "visitors_saw": times, "events": [[*key, t] for key, t in committed.items()]}}

    one = shares(visits, times, STEPS)
    result["1"] = {"steps": one, "holds": whole and all(s["holds"] for s in one)}

    # (2) A share lasts from its first effect to its last instant, as the visitors saw both. They see a change a little
    # late: at 5 % a new visitor comes every 0.1 s, by chance 0.5 s after the last. So each moment also has the
    # earliest at which it can have been: the event of the change, and for the first share the last answer of the API
    # that did not have it in effect yet. Too short is what is too short from the earliest on, and that is at most a
    # second before the visitors saw it, so that a wrong event excuses nothing.
    lasted = [round(b - a, 2) for a, b in zip(times, times[1:])]
    before = [row["asked"] for row in rows if times and row["asked"] < times[0]
              and not (row["rollout"] and row["rollout"]["state"] == "waiting")]
    earliest = [before[-1] if before else None, *(committed.get(change) for change in zip(STEPS, after))]
    late = [round(t - e, 2) if e else None for t, e in zip(times, earliest)]
    known = whole and all(e is not None and -0.2 <= e <= 1 for e in late)
    longest = [round(b - e, 2) for e, b in zip(earliest, times[1:])] if known else None
    result["2"] = {"seconds": lasted, "seconds_at_most": longest, "visitors_saw_it_after_the_earliest_s": late,
                   "wanted": [WAIT, WAIT + 15],
                   "event_after_visitors_saw_it_s": [round(committed[(s, n)] - t, 3) if (s, n) in committed else None
                                                     for s, n, t in zip(STEPS, after, times[1:])],
                   "holds": bool(known and all(s <= WAIT + 15 for s in lasted) and all(s >= WAIT for s in longest))}

    # (3) The pods that the next share needs, counted by the pods' own logs, and by the status in (6).
    three = []
    for share, following, start, end in zip(STEPS, after, times, times[1:]):
        need = PODS if following == 100 else max(1, -(-PODS * following // 100))
        new, before = ready_between(pods, "2", start, end), ready_between(pods, "1", start, end)
        three.append({"step": share, "need": need, "new_ready": new, "old_ready": before,
                      "all_ready_after_s": next((s for s, n in new if n >= need), None),
                      "holds": new[-1][1] == need and max(n for _, n in new) == need and {n for _, n in before} == {PODS}})
    result["3"] = {"steps": three, "holds": whole and all(s["holds"] for s in three)}

    # (4) Everybody, the time to go back, and the end of the version before.
    not_yet = [row for row in rows if row["deployment"] != "ready"]
    since = [row for row in rows if row["deployment"] == "ready"]
    four = {"holds": False}
    if whole and not_yet and since:
        passed = [not_yet[-1]["asked"], since[0]["told"]]  # it passed between these two
        old = [pod for pod in pods if pod[2] == "1"]
        ends = [end for _, end, _, _ in old if end]
        gone = [dead.get(c) for _, _, _, c in old]
        kept = [row["rollout"]["kept_until"] / 1000 for row in rows if row["rollout"] and row["rollout"]["kept_until"]]
        during = {row["rollout"]["old"]["ready_pods"] if row["rollout"] else 0 for row in since
                  if row["told"] < passed[0] + KEEP}
        last = visits.last("1")
        four = {
            "last_answer_of_1_after_the_last_step_s": round(last.end - times[-1], 2),
            "last_request_of_1_after_the_last_step_s": round(last.begin - times[-1], 2),
            "passed_after_the_last_step_s": [round(t - times[-1], 2) for t in passed],
            "old_pods": len(old), "old_ready_when_passed": ready_at(pods, "1", passed[1]),
            "old_ready_in_the_status_while_kept": sorted(during),
            "first_old_pod_told_to_stop_after_it_passed_s": [round(min(ends) - t, 2) for t in reversed(passed)] if ends else None,
            "last_old_pod_gone_after_it_passed_s": [round(max(gone) - t, 2) for t in reversed(passed)] if all(gone) else None,
            "kept_until_after_it_passed_s": [round(max(kept) - t, 2) for t in reversed(passed)] if kept else None,
            "containers_left": left}
        four["holds"] = bool(
            four["last_answer_of_1_after_the_last_step_s"] <= 5 and len(old) == PODS
            and four["old_ready_when_passed"] == PODS and during == {PODS} and len(ends) == PODS and all(gone)
            and min(ends) - passed[0] >= KEEP and max(gone) - passed[1] <= KEEP + 45
            and not [c for c in left if c[2] == "1"])
    result["4"] = four

    bad = [v for v in visits if not good(v) or v.status != 200]
    result["5"] = {"requests": load["requests"], "recorded": len(visits), "failed": len(bad),
                   "examples": [v._asdict() for v in bad[:10]], "load": load,
                   "by_ingress": {m: len(visits.where(ingress=m)) for m in ("m1", "m2")},
                   "holds": not bad and len(visits) == load["requests"]}

    # (6) What the status said in each step, against what happened.
    six = []
    for share, following, start, end in zip(STEPS, after, times, times[1:]):
        inside = [row for row in rows if start < row["asked"] and row["told"] < end and row["rollout"]
                  and row["rollout"]["share"] == share]
        said = [row["rollout"]["next_at"] / 1000 - end for row in inside if row["rollout"]["next_at"]]
        if not inside:
            six.append({"step": share, "answers": 0, "holds": False})
            continue
        one, new, old = inside[-1], inside[-1]["rollout"]["new"], inside[-1]["rollout"]["old"]
        # Requests of the load until this answer: since the first answer of version 2, and since the deploy.
        until_now = [v for v in visits.between(at, one["told"]).answered() if v.end <= one["told"]]
        got = {version: [sum(v.version == version and v.begin >= t for v in until_now) for t in (times[0], at)]
               for version in ("1", "2")}
        entry = {"step": share, "answers": len(inside), "states": sorted({r["rollout"]["state"] for r in inside}),
                 "next": sorted({r["rollout"]["next"] for r in inside}, key=str),
                 "next_at_minus_the_change_s": [round(min(said), 2), round(max(said), 2)] if said else None,
                 "next_at_missing_for_s": round(next((r["asked"] for r in inside if r["rollout"]["next_at"]), end) - start, 2),
                 "at_the_end": {"new": new, "old": old, "message": one["message"]},
                 "the_load_got": {"new": got["2"], "old": got["1"]},
                 "ready_by_the_pods": [ready_at(pods, "2", one["told"]), ready_at(pods, "1", one["told"])],
                 "old_ready_all_the_time": {r["rollout"]["old"]["ready_pods"] for r in inside} == {PODS}}
        # The ingress machines report once in a while, so the numbers are a little behind the load.
        entry["requests_are_right"] = all(0.9 * low - 10 <= said_ <= high + 10 for said_, (low, high) in (
            (new["requests"], got["2"]), (old["requests"], got["1"])))
        entry["holds"] = bool(entry["next"] == [following] and said and max(map(abs, said)) <= 3
                              and [new["ready_pods"], old["ready_pods"]] == entry["ready_by_the_pods"]
                              and entry["requests_are_right"])
        six.append(entry)
    wanted = [(s, n) for s, n in zip(STEPS, after)]
    seen = [(e["data"].get("from"), e["data"].get("to")) for e in changed]
    result["6"] = {"steps": six, "deployment": final["state"], "events": [e["data"] for e in changed],
                   "api_errors": errors,
                   "holds": whole and all(s["holds"] for s in six) and final["state"] == "ready"
                   and all(seen.count(pair) == 1 for pair in wanted)}
    return result


if __name__ == "__main__":
    sys.exit(control() if args.control else record())
