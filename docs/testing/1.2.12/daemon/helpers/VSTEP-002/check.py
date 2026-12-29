"""VSTEP-002: a visitor keeps one version.

    python3 check.py NCA OUT              the record: 5, 20 and 50 %, 60 s each. About 7 minutes
    python3 check.py CONTROL OUT --control    the negative control: CONTROL is NCA built with control.patch, whose ingress
                                          ignores the cookie and the header. The same check, and (1) and (3) have to fail
    python3 check.py NCA OUT --steps 5 --wait 10 --visitors 400 --users 200      a short try, no verdict on the record
    ... --judge                           judges the raw files in OUT again, without a cluster

OUT is a new directory, and OUT/evidence is what the evidence keeps. Exit 0: every sentence holds, or in the control
(1) and (3) do not. 1: not so. 3: the laptop was too slow for a verdict.

Every sentence is judged by the answers that the visitors got (load.py records each one), also the moment at which each
ingress machine had a share (`effect`). Who asks, all of them from before the rollout until the end:

  cookie     2,000 visitors with a cookie jar, 200 requests a second, by turns at m1 and m2       (1) (2) (5) (6)
  m1, m2     the same 1,000 users with the header, without cookies, 100 a second at each          (3) (5) (6)
  nothing    neither cookie nor header, 600 a second, so that a new share shows within 0.05 s     (4) (5)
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
GAP = 0.3  # seconds: the longest that one ingress machine may have a share before the other

parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
parser.add_argument("nca")
parser.add_argument("out", type=Path)
parser.add_argument("--control", action="store_true")
parser.add_argument("--judge", action="store_true")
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


def who(name, visit):
    """One name for the two clients of a user."""
    return ("user" if name in ("m1", "m2") else name), visit.visitor


def effect(got, since, had_old=None):
    """When a share was in effect, by the answers of each ingress machine and nothing else. What shows it is an answer
    of version 2, in the first step to anybody, later to somebody who had version 1 in the step before (`had_old`).
    `begins`: when the first request with such an answer was sent, at any machine. Until then the share before was in
    effect. `both`: when the second machine had given its first one. What is sent from then on meets the new share
    everywhere. Between the two lies the gap, and it contains the whole time in which the machines can differ."""
    shows = [v for name in ("cookie", "m1", "m2", *(() if had_old else ("nothing", "public"))) for v in got[name]
             if v.begin >= since and good(v) and v.version == "2" and (not had_old or who(name, v) in had_old)]
    at = {m: min((v.end for v in shows if v.ingress == m), default=float("nan")) for m in ("m1", "m2")}
    return {"begins": min((v.begin for v in shows), default=float("nan")), "both": max(at.values()), "at": at}


def same_at_both(m1, m2, start, end):
    """Sentence (3) from `start` to `end`: the users whose two clients did not always get one and the same version."""
    one, two = by_who(m1.between(start, end)), by_who(m2.between(start, end))
    both = one.keys() & two.keys()
    versions = {u: {v.version for v in one.get(u, []) + two.get(u, [])} for u in one.keys() | two.keys()}
    mixed = sorted(u for u, got in versions.items() if len(got) > 1)
    named = {f"user-{u}": [f"{v.ingress} version {v.version} after {v.begin - start:.3f} s"
                           for v in sorted(one.get(u, []) + two.get(u, []), key=lambda v: v.begin)][:4] for u in mixed}
    return {"users_at_both": len(both), "answers": sum(len(x) for x in (*one.values(), *two.values())),
            "users_with_new": sum(got == {"2"} for got in versions.values()), "users_with_two_versions": len(mixed),
            "named": dict(list(named.items())[:10 if args.control else None])}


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
            "nothing": cluster.visitors("web.test", "nothing", get=600, who="nothing"),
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
        for name in side:
            loads[name].stop()

        ends["first"] = cluster.ended(first, (WAIT + 30) * len(STEPS) + 60)["state"]
        until("the version before is gone", 40, lambda: cluster.status("web").get("rollout") is None)
        second = cluster.deploy("web", image="3", **web)
        until("the first step of the second rollout", 90, lambda: watch.said("web", STEPS[0], since=second["at"]))
        time.sleep(WAIT - 3)  # it ends within this first step
        for load in loads.values():
            load.stop()
        rows = watch.stop()
        ready = [x["t"] for x in cluster.pods_log.find(e="ready", image="2") if x["t"] >= first["at"]]
        (args.out / "raw.json").write_text(json.dumps({
            "first_at": first["at"], "second_at": second["at"], "zero_at": side["zero"]["at"], "first_new_pod_ready": min(ready),
            "deployments": ends, "api_errors": watch.errors, "answers": raw, "events": cluster.events(after=cursor),
            "rows": rows}))


def verdict():
    """Reads what `run` left in OUT, judges it and writes the evidence."""
    raw = json.loads((args.out / "raw.json").read_text())
    got = {name: Visits.read(args.out / f"{name}.tsv") for name in ("cookie", "m1", "m2", "nothing", "public", "zero", "plain")}
    result = judge(got, raw)
    result["deployments"], result["api_errors"] = raw["deployments"], raw["api_errors"]
    result["load"] = {name: json.loads((args.out / f"{name}.tsv.sum").read_text()) for name in got}
    slow = [name for name, s in result["load"].items() if abs(s["rate"] / s["asked"] - 1) > 0.02 or s["late_p99"] > 0.1]
    result["slow"] = slow or None
    result["holds"] = {s: result[s]["holds"] for s in "123456"}
    folder = keep_files(got, raw, result)
    say(json.dumps(result, indent=1))
    say(f"evidence in {folder}")
    if slow:
        return 3
    if args.control:
        return int(result["1"]["holds"] or result["3"]["holds"])
    return int(not all(result["holds"].values()))


def judge(got, raw):
    first_at, second_at, zero_at, events, rows = (raw[k] for k in ("first_at", "second_at", "zero_at", "events", "rows"))
    after = [*STEPS[1:], 100]
    cookie, m1, m2, nothing = got["cookie"], got["m1"], got["m2"], got["nothing"]
    committed = changes([e for e in events if e["app_id"] == "web"], first_at)
    again_began = min(v.begin for name in ("cookie", "m1", "m2", "nothing") for v in got[name] if v.version == "3")

    # When each share was in effect. The event only says from when to look: no machine has a share before it is committed.
    # A machine that had it would show here as users with two versions, not as nothing.
    shares = [effect(got, first_at)]
    for pair in zip(STEPS, after):
        since = committed.get(pair, float("nan")) - 0.02
        had_old = {who(name, v) for name in ("cookie", "m1", "m2") for v in got[name].between(shares[-1]["both"], since)
                   if v.version == "1"}
        shares.append(effect(got, since, had_old or {None}))
    times = [s["begins"] for s in shares]
    whole = all(a <= b < c for a, b, c in zip(times, (s["both"] for s in shares), [*times[1:], second_at]))
    # share, sent before: the share before; from `both` on: this share at both machines; end
    spans = [(share, s["begins"], s["both"], end) for share, s, end in zip([*STEPS, 100], shares, [*times[1:], second_at])]
    result = {"steps": STEPS, "wait_s": WAIT, "times": {
        "deployed": first_at, "shares_began": times, "steps_lasted_s": [round(b - a, 2) for a, b in zip(times, times[1:])],
        "began_after_the_event_s": [round(t - committed.get(pair, float("nan")), 3) for t, pair in zip(times[1:], zip(STEPS, after))],
        "second_deployed": second_at, "second_began": again_began}}

    # (1) By the letter: from the first step until nobody asks any more, for each visitor in the order of his answers.
    # Two requests of one visitor at the same time would have no order. There are none.
    back, judged, had = went_back(cookie.between(first_at), "2", "1")
    last, together = {}, 0
    for v in cookie:
        together += v.begin < last.get(v.visitor, 0)
        last[v.visitor] = max(v.end, last.get(v.visitor, 0))
    turns = [who_ for who_, mine in by_who(cookie.between(times[0], second_at)).items() if {v.ingress for v in mine} != {"m1", "m2"}]
    result["1"] = {
        "visitors": len(cookie.between(times[0]).visitors()), "visitors_who_got_the_new": had,
        "answers_after_the_first_new_one": judged, "of_the_old_version": len(back),
        "visitors_who_went_back": len({v.visitor for v in back}), "examples": [v._asdict() for v in back[:5]],
        "visitors_at_one_ingress_only": len(turns), "requests_of_one_visitor_at_the_same_time": together,
        "without_a_whole_answer": len(cookie.failed()),
        "holds": whole and not back and not turns and not together and had == args.visitors}

    # (2) Who had it in a step and what they got in the next one, up to everybody.
    two = []
    for (share, start, _, end), (following, start_, _, end_) in zip(spans, spans[1:]):
        had_it, then = cookie.between(start, end).visitors("2"), by_who(cookie.between(start_, end_))
        two.append({"step": share, "visitors": len(cookie.between(start, end).visitors()), "with_new": len(had_it),
                    "next": following, "of_them_asked_in_the_next": len(had_it & then.keys()),
                    "of_them_only_new_in_the_next": sum(all(v.version == "2" for v in then[who]) for who in had_it & then.keys())})
    result["2"] = {"steps": two, "holds": whole and all(
        s["with_new"] and s["with_new"] == s["of_them_asked_in_the_next"] == s["of_them_only_new_in_the_next"] for s in two)}

    # (3) The two clients of each user. A step begins when both ingress machines have its share. `by_the_letter` is the
    # whole time from the first of them on, and names everybody whom the gap gave two versions.
    three = []
    for (share, start, both, end), s in zip(spans, shares):
        three.append({"step": share, "seconds": round(end - both, 2), "gap_s": round(both - start, 4),
                      "between_the_first_answers_s": round(abs(s["at"]["m1"] - s["at"]["m2"]), 4),
                      "first_was": min(s["at"], key=s["at"].get), "after_the_gap": same_at_both(m1, m2, both, end),
                      "by_the_letter": same_at_both(m1, m2, start, end)})
    result["3"] = {"steps": three, "gap_limit_s": GAP, "users_went_back": len({v.visitor for v in went_back(
        Visits(sorted([*m1, *m2], key=lambda v: v.begin)).between(first_at), "2", "1")[0]}),
        "holds_by_the_letter": whole and not any(s["by_the_letter"]["users_with_two_versions"] for s in three),
        "holds": whole and all(s["gap_s"] < GAP and s["after_the_gap"]["users_at_both"] == args.users
                               and not s["after_the_gap"]["users_with_two_versions"] for s in three)}

    # (4) Those whom nothing recognises: the first 10,000 in the first step.
    share, _, start, end = spans[0]
    sample = Visits(nothing.between(start, end).answered()[:SAMPLE])
    low, high = BAND if share == 5 else (share / 100 * 0.7, share / 100 * 1.3)
    part = sample.request_share("2")
    result["4"] = {"requests": len(sample), "with_new": sample.versions()["2"], "part": round(part, 4), "wanted": [low, high],
                   "seconds": round(sample[-1].begin - sample[0].begin, 1) if sample else None,
                   "by_ingress": {m: round(sample.where(ingress=m).request_share("2"), 4) for m in ("m1", "m2")},
                   "over_a_used_connection": round(sample.where(reused=True).request_share("2"), 4),
                   "in_the_whole_step": {s: round(nothing.between(a, b).request_share("2"), 4) for s, _, a, b in spans},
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
    zero_all = max((v.end for v in zero if v.version == "1"), default=float("nan"))  # from then on everybody has it
    none = {
        "before_the_rollout": sets(ours.between(0, first_at)),
        "at_0_percent": sets(zero.between(at_0[0]["told"], min(at_0[-1]["asked"], zero_5)) if at_0 else Visits()),
        "everybody_has_it": sets(nothing.between(shares[-1]["both"], second_at)),
        "everybody_has_it_after_0_and_5": sets(zero.between(zero_all)),
        "without_steps": sets(plain),
        "with_the_header": sets(Visits([*m1, *m2]).between(first_at)),
        "cache_control_public": sets(public.between(first_at, times[-1]))}
    result["5"] = {
        "cookies_set": len(set_), "not_four_digits": numbers.count(None), "different_numbers": len(set(numbers)),
        "lines": collections.Counter(re.sub(r"=\d+;", "=N;", v.set, count=1) for v in set_).most_common(5),
        "nothing_sets_it": none,
        # The same measurement where it has to find one, or its zeros would say nothing. Not in the last second: who asks
        # just before the visitors see a change can already get its answer.
        "it_is_set": {"without_cookie_in_the_steps": sets(nothing.between(shares[0]["both"], times[-1] - 1)),
                      "at_5_percent_after_0": sets(zero.between(zero_5 + 1, zero_100 - 1)),
                      "visitors_who_got_one": len({v.visitor for v in cookie if v.set}),
                      "to_visitors_who_had_one": sum(bool(v.set and v.sent) for v in cookie)},
        # No sentence says anything about this time: the rollout has begun with the deploy, and its step is not 0 %.
        "while_the_first_new_pods_start": {
            "first_cookie_after_the_deploy_s": round(min((v.begin for v in set_ if v.begin >= first_at), default=float("nan")) - first_at, 3),
            "first_new_pod_ready_after_the_deploy_s": round(raw["first_new_pod_ready"] - first_at, 3),
            "first_new_answer_after_the_deploy_s": round(times[0] - first_at, 3),
            "without_cookie": sets(nothing.between(first_at, times[0]))},
        "zero_everybody_after_the_event_s": round(zero_all - zero_100, 3),
        # Sent after the first machine had 100 %, until the second had it.
        "set_in_the_last_gap": sets(nothing.between(times[-1], shares[-1]["both"]))}
    found = result["5"]["it_is_set"]
    result["5"]["holds"] = bool(
        whole and set_ and None not in numbers
        and all(n["answers"] >= 100 and not n["set_the_cookie"] for n in none.values())
        and set(none["without_steps"]["by_version"]) == set(none["cache_control_public"]["by_version"]) == {"1", "2"}
        and all(found[k]["set_the_cookie"] == found[k]["answers"] > 0 for k in ("without_cookie_in_the_steps", "at_5_percent_after_0")))

    # (6) Who is first in the second rollout, by the cookie and by the header.
    end = again_began + WAIT
    six = {"visitors": again(first_step(cookie, "3", again_began, end), first_step(cookie, "2", times[0], times[1])),
           "users": again(first_step(Visits([*m1, *m2]), "3", again_began, end), first_step(Visits([*m1, *m2]), "2", times[0], times[1]))}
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


def keep_files(got, raw, result):
    events, rows = raw["events"], raw["rows"]
    folder = args.out / "evidence"
    folder.mkdir(exist_ok=True)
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
    (folder / "answers.txt").write_text(raw["answers"])
    (folder / "events.json").write_text(json.dumps(
        [{k: e[k] for k in ("type", "app_id", "timestamp", "data")} for e in events if e["type"] == "app.rollout"], indent=1) + "\n")
    for name in ("cookie", "nothing"):
        (folder / f"{name}-by-second.tsv").write_text(got[name].table(times[0], 2) + "\n")
    return folder


if __name__ == "__main__":
    if not args.judge:
        run()
    sys.exit(verdict())
