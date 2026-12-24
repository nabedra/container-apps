#!/usr/bin/env python3
"""judge.py OUT [SECOND_OUT] [--control CONTROL_OUT]

One line for each sentence, `PASS`, `FAIL` or `NOT OBSERVED`, with its number; EXPECTED.md says what each
one means. Exit 0 only when every line is PASS and, when --control is given, the control failed (6)."""
import collections
import json
import pathlib
import sys

A, B, U, I = DOMAINS = ("a.nca.test", "b.nca.test", "up.nca.test", "in.nca.test")
INGRESS = ("m1", "m2")
KINDS = ("new", "kept1", "kept2")
SLACK = 2  # s a request may have started before a fault and still be hit by it


class Run:
    def __init__(self, out):
        self.out = pathlib.Path(out)
        self.marks = {m["mark"]: m["t"] for m in self.lines("marks.jsonl")}
        self.secs, self.fails, self.sights, self.conns = [], [], [], []
        self.totals, self.reused, self.stopped, self.rates, self.streams = {}, 0, False, {}, []
        for e in self.lines("load.jsonl"):
            k = e["k"]
            if k == "sec":
                self.secs.append(e)
            elif k == "fail":
                self.fails.append(e)
            elif k == "total_sight":
                self.sights.append(e)
            elif k == "conn":
                self.conns.append(e)
            elif k == "total":
                self.totals[e["m"], e["d"], e["c"]] = e
            elif k == "reused":
                self.reused += 1
            elif k == "start":
                self.rates = {"new": e["new"], "kept1": e["kept"], "kept2": e["kept"]}
                self.streams = [tuple(x.split()) for x in e["streams"]]
            elif k == "stop":
                self.stopped = True

        # What reached a pod (the pods' logs) and when Caddy was stopped on each machine (its Docker's
        # events): together they prove reading VING-003 (3) for a failed request.
        self.arrived = set()
        for machine in INGRESS:
            path = self.out / f"pods-{machine}.log"
            if path.exists():
                self.arrived.update(line.strip() for line in path.read_text().splitlines())
        self.stops = {}
        for machine in INGRESS:
            path = self.out / f"caddy-events-{machine}.txt"
            began, stops = None, []
            for line in path.read_text().splitlines() if path.exists() else []:
                parts = line.split()
                # Docker's filter by name also gives the resolver beside Caddy, nca-caddy-dns.
                if len(parts) < 3 or not parts[0].isdigit() or parts[2] != "nca-caddy":
                    continue
                t, action = int(parts[0]) / 1e9, parts[1]
                if action == "kill" and began is None:
                    began = t
                elif action == "die" and began is not None:
                    stops.append((began, t))
                    began = None
            if began is not None:
                stops.append((began, began + 20))
            self.stops[machine] = stops

    def excused(self, fail):
        """Reading VING-003 (3): a request on a kept connection to Caddy that was on its way when Caddy
        closed the connection at its stop: the client got no byte of an answer and no pod saw it."""
        if fail["c"] == "new" or not (fail.get("caddy") and fail.get("nobyte") and fail.get("id")):
            return False
        began, ended = fail["t"], fail["t"] + fail["ms"] / 1000
        if not any(began <= died + 1 and ended >= killed - 1 for killed, died in self.stops.get(fail["m"], [])):
            return False
        # The pods' log has to cover that moment, or "not in it" says nothing: a request of the same
        # stream shortly before is in it.
        stream, number = fail["id"].rsplit(".", 1)
        covered = any(f"{stream}.{n}" in self.arrived for n in range(int(number) - 20, int(number)))
        return covered and fail["id"] not in self.arrived

    def lines(self, name):
        path = self.out / name
        if not path.exists():
            return []
        found = []
        for line in path.read_text().splitlines():
            try:
                found.append(json.loads(line))
            except ValueError:
                pass  # a line cut off by a stop
        return found

    def document(self, name):
        path = self.out / name
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            return None

    def have(self, *marks):
        return all(m in self.marks for m in marks)

    def window(self, begin, end, machines=INGRESS):
        """Requests by the second they started in: (ok, failed, failed by stream)."""
        ok, failed, by = 0, 0, collections.Counter()
        for s in self.secs:
            if s["m"] in machines and begin <= s["t"] + 0.5 <= end:
                ok += s["ok"]
                failed += s["fail"]
                if s["fail"]:
                    by[s["m"], s["c"]] += s["fail"]
        return ok, failed, by

    def clean(self, begin, end, excuse=False):
        """Why the load was not clean and complete from begin to end, or None; and the number of requests.
        With `excuse`, the cases of reading VING-003 (3) are counted and printed, and are no failures."""
        count = collections.Counter()
        failed = 0
        seen = collections.defaultdict(set)
        for s in self.secs:
            if begin <= s["t"] <= end - 1:
                key = s["m"], s["d"], s["c"]
                count[key] += s["ok"] + s["fail"]
                failed += s["fail"]
                seen[key].add(s["t"])
        whole = int(end - 1) - int(begin)
        short = []
        for key in self.streams:
            want = self.rates.get(key[2], 0) * whole
            got = count[key]
            if not want or got < 0.99 * want or len(seen[key]) < whole - 1:
                short.append(f"{' '.join(key)} {got}/{want:.0f} in {len(seen[key])}/{whole} s")
        excused = []
        if excuse:
            excused = [f for f in self.fails if begin <= int(f["t"]) <= end - 1 and self.excused(f)]
            failed -= len(excused)
            for f in excused:
                print(f"    excused by reading (3): {f['m']} {f['d']} {f['c']} at {f['t']:.3f}, {f['ms']} ms, id {f['id']}: {f['err'][:100]}")
        total = sum(count.values())
        why = []
        if failed:
            examples = [f"{f['m']} {f['d']} {f['c']} at {f['t']:.1f} (from Caddy {f.get('caddy')}, no byte {f.get('nobyte')}, "
                        f"seen by a pod {f.get('id') in self.arrived if f.get('id') else None}): {f['err'][:120]}"
                        for f in self.fails if begin <= f["t"] <= end and f not in excused][:5]
            why.append(f"{failed} of {total} failed, e.g. {examples}")
        if short:
            why.append(f"{len(short)} streams below their rate: {short[:3]}")
        if self.reused:
            why.append(f"{self.reused} new-connection requests went over a used one")
        if not self.stopped:
            why.append("the load did not end by itself")
        if excuse:
            print(f"    {len(excused)} failed requests excused by reading (3); Caddy was stopped "
                  f"{ {m: len(v) for m, v in self.stops.items()} } times")
        return "; ".join(why) or None, total

    def presented(self, machine, domain, after):
        """What new connections were shown after a time. A kept connection to Caddy still carries the
        certificate of its own handshake, which may be long before."""
        return [s for s in self.seen(machine, domain, after=after) if s["c"] == "new"]

    def seen(self, machine, domain, after=0, before=1e12):
        """The sights of a machine and domain that were current some time between after and before."""
        return [s for s in self.sights if s["m"] == machine and s["d"] == domain and s["last"] >= after and s["first"] <= before]


results = []


def say(name, held, text):
    word = "NOT OBSERVED" if held is None else "PASS" if held else "FAIL"
    results.append(word)
    print(f"{word:12} {name}: {text}")


def running_caddy(machine):
    return any(c.startswith("nca-caddy ") and c.endswith("running") for c in machine.get("containers", []))


def phase(machine):
    try:
        return json.loads(machine.get("ingress_file") or "")["phase"]
    except (ValueError, KeyError, TypeError):
        return None


def start(run):
    """The starting point and the two faults the judge has to see."""
    before = run.document("observe-before.json")
    if before:
        m = before["machines"]
        versions = {n: (m[n].get("version") or "?") for n in m}
        held = (len(m) == 3 and all("1.2.5" in v for v in versions.values())
                and all(running_caddy(m[n]) for n in INGRESS) and not running_caddy(m["m3"]))
        say("start.cluster", held, f"{len(m)} machines, versions {versions}, Caddy running on "
            f"{[n for n in m if running_caddy(m[n])]}")
    else:
        say("start.cluster", None, "no observation before the run")
    if not run.have("steady-start", "steady-end"):
        say("start.certificates", None, "no steady window")
        say("start.clean", None, "no steady window")
        return
    begin, end = run.marks["steady-start"], run.marks["steady-end"]
    roots = {A: {"m1": "pebble", "m2": "pebble"}, B: {"m1": "pebble", "m2": "pebble"},
             U: {"m1": "upload", "m2": "upload"}, I: {"m1": "m1local", "m2": "m2local"}}
    wrong, shown = [], []
    for d in DOMAINS:
        for n in INGRESS:
            s = run.seen(n, d, begin, end)
            serials = {x["serial"] for x in s}
            answered = {x["by"] for x in s}
            shown.append(f"{n} {d.split('.')[0]} {sorted(serials)[0][:8] if serials else '-'} {sorted({x['root'] for x in s})}")
            if len(serials) != 1 or {x["root"] for x in s} != {roots[d][n]} or answered != {"caddy"}:
                wrong.append(f"{n} {d}: serials {len(serials)}, roots {sorted({x['root'] for x in s})}, answered by {sorted(answered)}")
    say("start.certificates", not wrong, f"wrong {wrong}" if wrong else "; ".join(shown))
    why, total = run.clean(begin, end)
    ended = sum(1 for c in run.conns if begin <= c["t"] <= end)
    say("start.clean", why is None and end - begin >= 600,
        f"{end - begin:.0f} s, {total} requests, {why or '0 failed, every stream at its rate'}; "
        f"{ended} kept connections ended between requests")
    for fault, what in (("restart", "docker restart of Caddy on m2"), ("kill", "SIGKILL of Caddy on m2")):
        if not run.have(f"{fault}-start", f"{fault}-end"):
            say(f"judge.{fault}", None, f"{what} was not done")
            continue
        window = run.marks[f"{fault}-start"] - SLACK, run.marks[f"{fault}-end"] + 5
        _, on2, by = run.window(*window, machines=("m2",))
        _, on1, _ = run.window(*window, machines=("m1",))
        cut = sum(1 for f in run.fails if window[0] <= f["t"] <= window[1] and f["m"] == "m2" and f["c"] != "new")
        new = by["m2", "new"]
        held = new > 0 and on1 == 0 and (fault == "restart" or cut > 0)
        say(f"judge.{fault}", held, f"{what}: the judge saw {new} failed requests on new and {cut} on kept connections "
            f"of m2 ({on2} in all), {on1} on m1")


def moved(run, control):
    """Sentences (1) to (5) on the product."""
    one = run.document("observe-one-off.json")
    if one and run.have("update-start", "two-updated", "after-5min"):
        t0, t1, t2 = (run.marks[x] for x in ("update-start", "two-updated", "after-5min"))
        m = one["machines"]
        other = [s for s in run.sights if s["c"] == "new" and s["by"] != "caddy" and s["last"] >= t0 and s["first"] <= t2]
        answered = sum(s["n"] for s in run.sights if s["c"] == "new" and s["by"] == "caddy" and s["last"] >= t1 and s["first"] <= t2)
        held = (not m["m3"]["running"] and all("1.2.6" in (m[n].get("version") or "") and running_caddy(m[n]) for n in INGRESS)
                and not other and answered > 0 and t2 - t1 >= 300)
        say("(1)", held, f"m3 running {m['m3']['running']}, versions {[m[n].get('version') for n in INGRESS]}, "
            f"Caddy running {[running_caddy(m[n]) for n in INGRESS]} {t2 - t1:.0f} s after both were updated, "
            f"{len(other)} kinds of answer not from Caddy")
    else:
        say("(1)", None, "m3 off and the other two on 1.2.6 for 5 minutes: not done")
    after = run.document("observe-moved.json")
    if after and run.have("m3-updated", "both-ours"):
        t3, t4 = run.marks["m3-updated"], run.marks["both-ours"]
        took, ours = {}, {}
        for n in INGRESS:
            last = max((s["last"] for s in run.sights if s["m"] == n and s["c"] == "new" and s["by"] == "caddy"), default=None)
            took[n] = None if last is None else round(last - t3)
            ours[n] = sum(s["n"] for s in run.sights if s["m"] == n and s["c"] == "new" and s["by"] != "caddy" and s["last"] >= t4)
        files = {n: phase(after["machines"][n]) for n in INGRESS}
        held = all(took[n] is not None and took[n] <= 600 and ours[n] > 0 and files[n] == "ours" for n in INGRESS)
        say("(2)", held, f"last answer from Caddy on a new connection, s after m3 was updated: {took}; "
            f"answers from ours after that: {ours}; phase in ingress.json {files}")
    else:
        say("(2)", None, "m3 back, updated and both ingress machines on ours: not done")
    if run.have("move-start", "end"):
        why, total = run.clean(run.marks["move-start"], run.marks["end"], excuse=True)
        ended = sum(1 for c in run.conns if run.marks["move-start"] <= c["t"] <= run.marks["end"])
        say("(3)", why is None and run.have("update-start", "both-ours"),
            f"{total} requests from start to end, {why or '0 failed'}; {ended} kept connections ended between requests")
    else:
        say("(3)", None, "no window from start to end")
    four(run)
    cleaned, before = run.document("observe-cleaned.json"), run.document("observe-before.json")
    if cleaned and before and run.have("cleaned"):
        def left(m):
            found = [c for c in m.get("containers", []) if "caddy" in c or "coredns" in c]
            found += [i for i in m.get("images", []) if "caddy" in i or "coredns" in i]
            return found + (["/var/lib/nca/caddy"] if m.get("caddy_dir") != "no" else [])
        had = {n: len(left(before["machines"][n])) for n in INGRESS}
        now = {n: left(m) if m.get("running") else ["not running"] for n, m in cleaned["machines"].items()}
        say("(5)", all(had[n] >= 3 for n in INGRESS) and len(now) == 3 and not any(now.values()),
            f"before the move {had} things on the ingress machines; left after the clean-up {now}")
    else:
        say("(5)", None, "the clean-up time was not shortened and waited for")


def four(run):
    acme = run.document("acme.json")
    if not (acme and run.have("update-start", "both-ours", "end")):
        say("(4)", None, "no authority log or no move")
        return
    t0, t4, t5 = (run.marks[x] for x in ("update-start", "both-ours", "end"))
    orders = {d: sum(1 for o in v["orders"] if t0 <= o["t"] <= t5) for d, v in acme["domains"].items()}
    orders = {d: n for d, n in orders.items() if n}
    order_start = max(t5, run.marks.get("positive-order-start", t5))
    fresh_orders = [o["t"] for o in acme["domains"].get("c.nca.test", {}).get("orders", [])
                    if o["t"] > order_start]
    wrong, serials = [], {}
    for d in (A, B):
        old = [s for n in INGRESS for s in run.seen(n, d, before=t0)]
        new = [s for n in INGRESS for s in run.presented(n, d, t4)]
        if not old or not new:
            wrong.append(f"{d}: not seen before and after")
            continue
        # "the one that lasts longest wins" (plan 6): both present it, and it is one of the two from before.
        longest = max(old, key=lambda s: s["not_after"])["serial"]
        now = {s["serial"] for s in new}
        serials[d.split(".")[0]] = (sorted({s["serial"][:8] for s in old}), sorted(x[:8] for x in now))
        if now != {longest}:
            wrong.append(f"{d}: presents {len(now)} serials, expected the longest-lasting of before")
    for n in INGRESS:
        new = run.presented(n, I, t4)
        roots = {s["root"] for s in new}
        if roots != {"m1local"}:
            wrong.append(f"{n} {I}: signed by {sorted(roots)}, not by m1's root")
    up = {s["serial"] for n in INGRESS for s in run.seen(n, U)}
    if len(up) != 1:
        wrong.append(f"{U}: {len(up)} serials over the run")
    path = run.out / "caddy-reaches.txt"
    caddy = path.read_text().split() if path.exists() else []
    caddy_reached = caddy == ["m1", "yes", "m2", "yes"]
    held = False if orders or wrong else (True if fresh_orders and caddy_reached else None)
    say("(4)", held, f"orders during the update {orders or 0}; fresh c.nca.test orders after the move "
        f"{len(fresh_orders)}; Caddy reachability when the move began: {' '.join(caddy) or 'missing'}; "
        f"serials before and after {serials}; {wrong or 'both present the internal root of m1'}")


def six(run, label="(6)"):
    """The second cluster. Gives whether it held, for the control."""
    after = run.document("observe-moved.json") if run else None
    if not (after and run.have("move-start", "spoiled", "end")):
        say(label, None, "the second cluster was not run")
        return None
    t = run.marks["spoiled"]
    m1, m2 = (after["machines"][n] for n in INGRESS)
    note = (m2.get("shown") or {}).get("ingress_note")
    other = sum(s["n"] for s in run.sights if s["m"] == "m2" and s["by"] != "caddy" and s["c"] == "new" and s["last"] >= t)
    ours = sum(s["n"] for s in run.sights if s["m"] == "m1" and s["by"] != "caddy" and s["c"] == "new" and s["last"] >= t)
    why, total = run.clean(run.marks["move-start"], run.marks["end"], excuse=True)
    named = bool(note) and "b.nca.test" in note
    held = bool(running_caddy(m2) and phase(m2) == "caddy" and named and not other and why is None
                and ours and phase(m1) == "ours")
    say(label, held, f"m2 Caddy running {running_caddy(m2)}, phase {phase(m2)}, {other} answers of ours, reason {note!r}; "
        f"m1 phase {phase(m1)}, {ours} answers of ours; {total} requests, {why or '0 failed'}")
    return held


def main():
    args = sys.argv[1:]
    control = None
    if "--control" in args:
        i = args.index("--control")
        control = Run(args[i + 1])
        del args[i:i + 2]
    run = Run(args[0])
    start(run)
    moved(run, control)
    six(Run(args[1]) if len(args) > 1 else None)
    bad = sum(r != "PASS" for r in results)
    if control:
        held = six(control, "control (6)")
        word = results.pop()
        if held is False:
            print("the control failed (6), as it has to")
        else:
            bad += 1
            print(f"the control did not fail (6): {word}")
    else:
        bad += 1
        print("NOT OBSERVED control: no build that skips the check was run")
    print(f"SUMMARY {sum(r == 'PASS' for r in results)} PASS, {sum(r == 'FAIL' for r in results)} FAIL, "
          f"{sum(r == 'NOT OBSERVED' for r in results)} NOT OBSERVED")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
