"""VSTEP-002: a visitor keeps one version.

    python3 check.py NCA OUT              the record: 5, 20 and 50 %, 60 s each. About 7 minutes
    python3 check.py CONTROL OUT --control    the negative control: CONTROL is NCA built with control.patch, whose ingress
                                          ignores the cookie and the header. The same check, and (1) and (3) have to fail
    python3 check.py NCA OUT --steps 5 --wait 10 --visitors 400 --users 200      a short try, no verdict on the record

OUT is a new directory, and OUT/evidence is what the evidence keeps. Exit 0: every sentence holds, or in the control
(1) and (3) do not. 1: not so. 3: the laptop was too slow for a verdict.

Every sentence is judged by the answers that the visitors got (load.py records each one). From the API come only the
moments at which a share changed. Who asks, all of them from before the rollout until the end:

  cookie     2,000 visitors with a cookie jar, 200 requests a second, by turns at m1 and m2       (1) (2) (5) (6)
  m1, m2     the same 1,000 users with the header, without cookies, 100 a second at each          (3) (5) (6)
  nothing    neither cookie nor header, 200 a second                                              (4) (5)
  public     as `nothing`, and the answers say Cache-Control: public                              (5)
  zero       at an app of its own with the steps 0 and 5 %, as `nothing`                          (5)
  plain      at an app without steps, as `nothing`                                                (5)
"""
import argparse
import collections
import gzip
import http.client
import json
import re
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
from harness import Cluster, say, timed, until  # noqa: E402
from nabedra_container_apps import Rollout  # noqa: E402
from visits import Visits, good  # noqa: E402

HEADER = "X-User"
SAMPLE = 10_000  # requests of sentence (4)
BAND = (0.035, 0.065)
# A share is in effect when both ingress machines have it, and they need not get it in the same instant. What is asked
# in the first second after a change is therefore counted apart: `in_the_first_second` says what it would change.
SETTLED = 1.0

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("nca")
parser.add_argument("out", type=Path)
parser.add_argument("--control", action="store_true")
parser.add_argument("--steps", type=lambda text: [int(s) for s in text.split(",")], default=[5, 20, 50])
parser.add_argument("--wait", type=int, default=60)
parser.add_argument("--visitors", type=int, default=2000)
parser.add_argument("--users", type=int, default=1000)
args = parser.parse_args()
STEPS, WAIT = args.steps, args.wait


class Watch:
    """Asks the API three times a second how far the rollouts are."""

    def __init__(self, cluster, *apps):
        self.cluster, self.apps, self.rows, self.errors, self.over = cluster, apps, [], [], threading.Event()
        self.thread = threading.Thread(target=self.follow, daemon=True)
        self.thread.start()

    def follow(self):
        while not self.over.wait(0.3):
            for app in self.apps:
                asked = time.time()
                try:
                    rollout = self.cluster.status(app).get("rollout")
                except Exception as error:  # noqa: BLE001  the check reports it, and goes on asking
                    self.errors.append(f"{asked:.1f} {app} {error!r}")
                    continue
                self.rows.append({"asked": asked, "told": time.time(), "app": app,
                                  **{k: rollout[k] for k in ("state", "share", "next", "next_at") if rollout}})

    def said(self, app, share, state="waiting", since=0.0):
        """The answers that had this share in effect."""
        return [r for r in list(self.rows) if r["app"] == app and r["asked"] >= since
                and r.get("share") == share and r.get("state") == state]

    def stop(self):
        self.over.set()
        self.thread.join(60)
        return self.rows


def changes(events, since):
    """{(from, to): when it was committed} of one rollout, oldest first."""
    return {(e["data"].get("from"), e["data"].get("to")): e["timestamp"] / 1000 for e in events
            if e["type"] == "app.rollout" and e["timestamp"] / 1000 >= since}


def number_of(cookie):
    """The number in a Set-Cookie line, or None when it is not four digits."""
    found = re.fullmatch(r"nca-rollout=([0-9]{4})", cookie.split(";")[0].strip())
    return found and found[1]


def sets(visits):
    """How many answers there were, and how many of them set the cookie."""
    return {"answers": len(visits.answered()), "by_version": dict(visits.versions()),
            "set_the_cookie": sum(bool(v.set) and "nca-rollout" in v.set for v in visits)}


def by_who(visits):
    out = collections.defaultdict(Visits)
    for v in visits.answered():
        out[v.visitor].append(v)
    return out


def went_back(visits, new, old):
    """The answers of the old version to a visitor who had had one of the new version before he asked."""
    out, first = [], {}
    for v in visits.answered():
        if v.version == new:
            first[v.visitor] = min(first.get(v.visitor, v.end), v.end)
    for v in visits.answered():
        if v.version == old and v.begin >= first.get(v.visitor, float("inf")):
            out.append(v)
    judged = sum(v.begin >= first.get(v.visitor, float("inf")) for v in visits.answered())
    return out, judged, len(first)


def same_at_both(m1, m2, start, end):
    """Sentence (3) from `start` to `end`: the users whose two clients did not always get one and the same version."""
    one, two = by_who(m1.between(start, end)), by_who(m2.between(start, end))
    both = one.keys() & two.keys()
    versions = {u: {v.version for v in one[u] + two[u]} for u in both}
    late = [v.begin - start for u in both if len(versions[u]) > 1 for v in one[u] + two[u] if v.version == "1"]
    return {"users_at_both": len(both), "answers": sum(len(one[u]) + len(two[u]) for u in both),
            "users_with_new": sum("1" not in versions[u] for u in both),
            "users_with_two_versions": sum(len(got) > 1 for got in versions.values()),
            "their_last_old_answer_after_s": round(max(late), 3) if late else None}


def first_step(visits, version, start, end):
    return visits.between(start, end).visitors(version)


def again(now, before):
    """Sentence (6): the part of those who are first now that were first in the rollout before."""
    part = len(now & before) / len(now) if now else None
    return {"first_before": len(before), "first_now": len(now), "in_both": len(now & before),
            "part": None if part is None else round(part, 4)}


def headers(cluster, machine, path):
    """One answer, whole, to somebody without cookie and header."""
    connection = http.client.HTTPConnection(cluster.ip(machine), 80, timeout=10)
    connection.request("GET", path, headers={"Host": "web.test"})
    answer = connection.getresponse()
    text = f"GET {path} at {machine}: {answer.status}\n" + "".join(f"  {k}: {v}\n" for k, v in answer.getheaders())
    connection.close()
    return text


def run():
    with timed(), Cluster("v002control" if args.control else "v002", args.nca, args.out) as cluster:
        web = {"host": "web.test", "scale": 4,
               "rollout": Rollout(STEPS, wait=f"{WAIT}s", keep="10s", user_header=HEADER)}
        zero = {"host": "zero.test", "scale": 2, "rollout": Rollout([0, 5], wait="15s", keep="0s")}
        plain = {"host": "plain.test", "scale": 2}
        for deployment in [cluster.deploy("web", image="1", **web), cluster.deploy("zero", image="1", **zero),
                           cluster.deploy("plain", image="1", **plain)]:
            say(f"version 1: {cluster.ended(deployment)['state']}")
        one = {m: f"{m}={cluster.ip(m)}" for m in ("m1", "m2")}
        loads = {
            "cookie": cluster.visitors("web.test", "cookie", get=200, visitors=args.visitors),
            "m1": cluster.visitors("web.test", "m1", get=100, visitors=args.users, who=f"header:{HEADER}", to=one["m1"]),
            "m2": cluster.visitors("web.test", "m2", get=100, visitors=args.users, who=f"header:{HEADER}", to=one["m2"]),
            "nothing": cluster.visitors("web.test", "nothing", get=200, who="nothing"),
            "public": cluster.visitors("web.test", "public", get=50, who="nothing", path="/public")}
        time.sleep(20)  # every visitor has asked, at both ingress machines
        cursor = cluster.events()[-1]["cursor"]
        watch = Watch(cluster, "web", "zero")

        first = cluster.deploy("web", image="2", **web)
        until("the first step", 90, lambda: watch.said("web", STEPS[0]))
        time.sleep(2)
        raw = "".join(headers(cluster, m, path) for m in ("m1", "m2") for path in ("/", "/public"))
        for name in ("zero", "plain"):
            loads[name] = cluster.visitors(f"{name}.test", name, get=100, visitors=200, who="nothing")
        time.sleep(5)
        side = {"zero": cluster.deploy("zero", image="2", **zero), "plain": cluster.deploy("plain", image="2", **plain)}
        ends = {name: cluster.ended(deployment, 150)["state"] for name, deployment in side.items()}
        time.sleep(5)
        got = {name: loads[name].stop() for name in side}

        ends["first"] = cluster.ended(first, (WAIT + 30) * len(STEPS) + 60)["state"]
        until("the version before is gone", 40, lambda: cluster.status("web").get("rollout") is None)
        second = cluster.deploy("web", image="3", **web)
        until("the first step of the second rollout", 90, lambda: watch.said("web", STEPS[0], since=second["at"]))
        time.sleep(WAIT - 3)  # it ends within this first step
        got |= {name: load.stop() for name, load in loads.items() if name not in side}
        rows = watch.stop()
        events = cluster.events(after=cursor)

        result = judge(got, events, rows, first["at"], second["at"], side["zero"]["at"])
        result["deployments"], result["api_errors"] = ends, watch.errors
        result["load"] = {name: load.sum for name, load in loads.items()}
        slow = [name for name, s in result["load"].items() if abs(s["rate"] / s["asked"] - 1) > 0.02 or s["late_p99"] > 0.1]
        result["slow"] = slow or None
        result["holds"] = {s: result[s]["holds"] for s in "123456"}
        folder = keep_files(got, events, rows, raw, result)
        say(json.dumps(result, indent=1))
        say(f"evidence in {folder}")
        if slow:
            return 3
        if args.control:
            return int(result["1"]["holds"] or result["3"]["holds"])
        return int(not all(result["holds"].values()))


def judge(got, events, rows, first_at, second_at, zero_at):
    mine = [e for e in events if e["app_id"] == "web"]
    after = [*STEPS[1:], 100]
    asked = Visits(sorted((v for name in ("cookie", "m1", "m2", "nothing") for v in got[name]), key=lambda v: v.begin))
    committed = changes(mine, first_at)
    began, again_began = asked.first("2").begin, asked.first("3").begin
    # When each share began, by the first answer of the new version and the events, and the deploy of version 3.
    times = [began, *(committed.get(pair, float("nan")) for pair in zip(STEPS, after))]
    whole = all(a < b for a, b in zip(times, [*times[1:], second_at]))
    spans = list(zip([*STEPS, 100], times, [*times[1:], second_at]))
    cookie, m1, m2, nothing = got["cookie"], got["m1"], got["m2"], got["nothing"]
    result = {"steps": STEPS, "wait_s": WAIT, "times": {
        "deployed": first_at, "shares_began": times, "steps_lasted_s": [round(b - a, 2) for a, b in zip(times, times[1:])],
        "second_deployed": second_at, "second_began": again_began}}

    # (1) From the first step to the end, for each visitor in the order of his answers.
    back, judged, had = went_back(cookie.between(began, second_at), "2", "1")
    turns = [who for who, mine_ in by_who(cookie.between(began, second_at)).items() if {v.ingress for v in mine_} != {"m1", "m2"}]
    result["1"] = {
        "visitors": len(cookie.between(began, second_at).visitors()), "visitors_who_got_the_new": had,
        "answers_after_the_first_new_one": judged, "of_the_old_version": len(back),
        "visitors_who_went_back": len({v.visitor for v in back}), "examples": [v._asdict() for v in back[:5]],
        "visitors_at_one_ingress_only": len(turns),
        "holds": whole and not back and not turns and had == args.visitors}

    # (2) Who had it in a step and what they got in the next one, up to everybody.
    two = []
    for (share, start, end), (following, start_, end_) in zip(spans, spans[1:]):
        had_it, then = cookie.between(start, end).visitors("2"), by_who(cookie.between(start_, end_))
        two.append({"step": share, "visitors": len(cookie.between(start, end).visitors()), "with_new": len(had_it),
                    "next": following, "of_them_asked_in_the_next": len(had_it & then.keys()),
                    "of_them_only_new_in_the_next": sum(all(v.version == "2" for v in then[who]) for who in had_it & then.keys())})
    result["2"] = {"steps": two, "holds": whole and all(
        s["with_new"] and s["with_new"] == s["of_them_asked_in_the_next"] == s["of_them_only_new_in_the_next"] for s in two)}

    # (3) The two clients of each user.
    three = [{"step": share, **same_at_both(m1, m2, start + SETTLED, end),
              "in_the_first_second": same_at_both(m1, m2, start, start + SETTLED)} for share, start, end in spans]
    result["3"] = {"steps": three, "users_went_back": len({v.visitor for v in went_back(
        Visits(sorted([*m1, *m2], key=lambda v: v.begin)).between(began, second_at), "2", "1")[0]}),
        "holds": whole and all(s["users_at_both"] == args.users and not s["users_with_two_versions"] for s in three)}

    # (4) Those whom nothing recognises.
    share, start, end = spans[0]
    inside = nothing.between(start + SETTLED, end).answered()
    sample = Visits(inside[:SAMPLE])
    low, high = BAND if share == 5 else (share / 100 * 0.7, share / 100 * 1.3)
    part = sample.request_share("2")
    result["4"] = {"requests": len(sample), "with_new": sample.versions()["2"], "part": round(part, 4), "wanted": [low, high],
                   "by_ingress": {m: round(sample.where(ingress=m).request_share("2"), 4) for m in ("m1", "m2")},
                   "over_a_used_connection": round(sample.where(reused=True).request_share("2"), 4),
                   "in_the_other_steps": {s: round(nothing.between(a + SETTLED, b).request_share("2"), 4) for s, a, b in spans[1:]},
                   "holds": low <= part <= high and (len(sample) == SAMPLE or WAIT < 60)}

    # (5) The cookie: what it is, and where nothing sets it.
    everything = Visits(v for visits in got.values() for v in visits)
    set_ = [v for v in everything if v.set]
    numbers = [number_of(v.set) for v in set_]
    ours = Visits(v for name in ("cookie", "m1", "m2", "nothing", "public") for v in got[name])
    zero_events = changes([e for e in events if e["app_id"] == "zero"], zero_at)
    zero_5, zero_100 = zero_events.get((0, 5), float("nan")), zero_events.get((5, 100), float("nan"))
    at_0 = [r for r in rows if r["app"] == "zero" and r["asked"] >= zero_at and r.get("share") == 0 and r.get("state") == "waiting"]
    zero, plain, public = got["zero"], got["plain"], got["public"]
    none = {
        "before_the_rollout": sets(ours.between(0, first_at)),
        "at_0_percent": sets(zero.between(at_0[0]["told"], min(at_0[-1]["asked"], zero_5)) if at_0 else Visits()),
        "everybody_has_it": sets(nothing.between(times[-1] + SETTLED, second_at)),
        "everybody_has_it_after_0_and_5": sets(zero.between(zero_100 + SETTLED)),
        "without_steps": sets(plain),
        "with_the_header": sets(Visits([*m1, *m2]).between(first_at)),
        "cache_control_public": sets(public.between(first_at, times[-1]))}
    result["5"] = {
        "cookies_set": len(set_), "not_four_digits": numbers.count(None), "different_numbers": len(set(numbers)),
        "lines": collections.Counter(re.sub(r"=\d+;", "=N;", v.set, count=1) for v in set_).most_common(5),
        "nothing_sets_it": none,
        # The same measurement where it has to find one, or its zeros would say nothing.
        "it_is_set": {"without_cookie_in_the_steps": sets(nothing.between(began + SETTLED, times[-1])),
                      "at_5_percent_after_0": sets(zero.between(zero_5 + SETTLED, zero_100)),
                      "visitors_who_got_one": len({v.visitor for v in cookie if v.set}),
                      "to_visitors_who_had_one": sum(bool(v.set and v.sent) for v in cookie)},
        # No sentence says anything about this time: the rollout has begun with the deploy, and its step is not 0 %.
        "while_the_first_new_pods_start": {"seconds": round(began - first_at, 2), "without_cookie": sets(
            nothing.between(first_at, began))},
        "last_one_after_everybody_had_it_s": round(max((v.begin for v in nothing.between(times[-1] - 5, second_at) if v.set),
                                                       default=float("nan")) - times[-1], 3)}
    found = result["5"]["it_is_set"]
    result["5"]["holds"] = bool(
        whole and set_ and None not in numbers
        and all(n["answers"] >= 100 and not n["set_the_cookie"] for n in none.values())
        and set(none["without_steps"]["by_version"]) == set(none["cache_control_public"]["by_version"]) == {"1", "2"}
        and all(found[k]["set_the_cookie"] == found[k]["answers"] > 0 for k in ("without_cookie_in_the_steps", "at_5_percent_after_0")))

    # (6) Who is first in the second rollout, by the cookie and by the header.
    end = again_began + WAIT
    six = {"visitors": again(first_step(cookie, "3", again_began, end), first_step(cookie, "2", *spans[0][1:])),
           "users": again(first_step(Visits([*m1, *m2]), "3", again_began, end), first_step(Visits([*m1, *m2]), "2", *spans[0][1:]))}
    back, judged, had = went_back(cookie.between(again_began), "3", "2")
    result["6"] = {**six, "went_back_in_the_second": len(back),
                   "holds": all(s["first_before"] and s["first_now"] and s["part"] < 0.3 for s in six.values())}

    bad = [v for v in everything if not good(v) or v.status != 200]
    result["requests"] = {"recorded": len(everything), "failed": len(bad), "examples": [v._asdict() for v in bad[:10]]}
    return result


def per_step(visits, spans):
    """{who: ["6/0", ...]}: how many answers of the old and the new version each one got in each part of the time."""
    count = collections.defaultdict(lambda: [collections.Counter() for _ in spans])
    for index, (start, end) in enumerate(spans):
        for v in visits.between(start, end).answered():
            count[v.visitor][index][v.version] += 1
    return {who: ["/".join(str(c[v]) for v in "123") for c in parts] for who, parts in count.items()}


def keep_files(got, events, rows, raw, result):
    folder = args.out / "evidence"
    folder.mkdir()
    times = [*result["times"]["shares_began"], result["times"]["second_began"], float("inf")]
    spans, head = list(zip(times, times[1:])), [*(f"step_{s}" for s in STEPS), "everybody", "second"]
    numbers = {v.visitor: number_of(v.set) for v in got["cookie"] if v.set}
    tables = {
        "visitors.tsv.gz": [["visitor", "cookie", *head], *([str(who), str(numbers.get(who)), *parts] for who, parts in
                                                              sorted(per_step(got["cookie"], spans).items()))],
        "users.tsv.gz": [["user", "client", *head], *([str(who), m, *parts] for who, m, parts in sorted(
            (who, m, parts) for m in ("m1", "m2") for who, parts in per_step(got[m], spans).items()))]}
    for name, lines in tables.items():
        with gzip.open(folder / name, "wt") as file:
            file.write("# answers of version 1/2/3 in each part of the time\n" + "".join("\t".join(x) + "\n" for x in lines))
    with gzip.open(folder / "status.jsonl.gz", "wt") as file:
        file.writelines(json.dumps(row) + "\n" for row in rows)
    (folder / "version.txt").write_text((args.out / "version.txt").read_text())
    (folder / "result.json").write_text(json.dumps(result, indent=1) + "\n")
    (folder / "answers.txt").write_text(raw)
    (folder / "events.json").write_text(json.dumps(
        [{k: e[k] for k in ("type", "app_id", "timestamp", "data")} for e in events if e["type"] == "app.rollout"], indent=1) + "\n")
    for name in ("cookie", "nothing"):
        (folder / f"{name}-by-second.tsv").write_text(got[name].table(times[0], 2) + "\n")
    return folder


if __name__ == "__main__":
    sys.exit(run())
