#!/usr/bin/env python3
"""Compares what the run scripts of VUPD-002 recorded with EXPECTED.md.

  analyze.py pair PART1DIR PREFIX PREFIX   exit 0 when the pair already shows E2
  analyze.py all RESULTSDIR                prints every expectation with its numbers
"""
import datetime
import json
import pathlib
import re
import sys

DEFAULT_SOURCE = "https://github.com/nabedra/container-apps/releases/latest/download"
DAY = 86400


def lines(path):
    out = []
    for line in path.read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def clock(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z"


def say(identifier, ok, text):
    print(f"{identifier}: {'observed true' if ok else 'observed FALSE' if ok is not None else 'not observed'}: {text}")


# ── part 1 ──────────────────────────────────────────────────────────────────────────────────────

def one_cluster(directory, prefix):
    status = json.loads((directory / f"{prefix}.status.json").read_text())
    created = None
    for line in (directory / f"{prefix}.m1.nca.log").read_text(errors="replace").splitlines():
        if re.search(r'audit.*action="cluster\.initialised"', line):
            created = datetime.datetime.fromisoformat(line.split(" ", 1)[0]).timestamp()
            break
    machines = json.loads((directory / f"{prefix}.machines.json").read_text())["items"]
    read_at = float((directory / f"{prefix}.read-at").read_text())
    return {"prefix": prefix, "status": status, "created": created, "read_at": read_at,
            "next": status["next_check"] / 1000 if status["next_check"] else None,
            "machines": [(m["state"], m["daemon_version"]) for m in machines]}


def pair_of(directory, a, b):
    x, y = one_cluster(directory, a), one_cluster(directory, b)
    born = abs(x["created"] - y["created"])
    plain = abs(x["next"] - y["next"])
    around = min(plain % DAY, DAY - plain % DAY)
    return x, y, born, around


def part1(directory):
    first = one_cluster(directory, "nca-u2")
    s = first["status"]
    after = first["next"] - first["created"]
    ok = (len(first["machines"]) == 3 and all(m == ("active", "1.2.5") for m in first["machines"])
          and s["automatic"] is True and s["source"] == DEFAULT_SOURCE and first["next"] is not None
          and first["next"] > first["read_at"] and after <= DAY)
    say("E1", ok, f"machines {first['machines']}; automatic {s['automatic']}; source {s['source']}; "
        f"created {clock(first['created'])}, next_check {clock(first['next'])}, "
        f"{after:.1f} s ({after / 3600:.3f} h) after creation; state {s['state']}; last_check {s['last_check']}")
    found, texts = False, []
    for a, b in (("nca-u2", "nca-u2b"), ("nca-u2c", "nca-u2d"), ("nca-u2e", "nca-u2f")):
        if not (directory / f"{a}.status.json").exists():
            continue
        x, y, born, around = pair_of(directory, a, b)
        found = found or (born < 60 and around > 600)
        texts.append(f"{a}/{b}: created {born:.1f} s apart, next checks {clock(x['next'])} and "
                     f"{clock(y['next'])}, {around:.0f} s ({around / 60:.1f} min) apart")
    say("E2", found, "; ".join(texts))


# ── part 2 ──────────────────────────────────────────────────────────────────────────────────────

class Run:
    def __init__(self, directory):
        self.dir = directory
        self.marks = {m["mark"]: m["t"] for m in lines(directory / "marks.jsonl")}
        self.log = lines(directory / "access.log")
        self.facts = lines(directory / "facts.jsonl")
        path = directory / "timeline.jsonl"
        timeline = lines(path) if path.exists() else []
        self.reads = [e for e in timeline if e.get("kind") == "status" and e.get("ok")]
        self.read_errors = sum(1 for e in timeline if e.get("kind") == "status" and not e.get("ok"))
        self.events = [e for e in timeline if e.get("kind") == "event"]

    def starts(self, path="/release.json"):
        return [e for e in self.log if e.get("phase") == "start" and (path is None or e.get("path") == path)]

    def published(self, name):
        return next(e["t"] for e in self.log
                    if e.get("phase") == "published" and e["from"].endswith("/" + name))

    def named(self, t):
        """next_check of the last status read that had returned before t."""
        before = [r for r in self.reads if r["wall"] + r["ms"] / 1000 < t]
        return before[-1]["update"]["next_check"] if before else None

    def facts_of(self, label):
        rows = [f for f in self.facts if f["label"] == label]
        return {r["m"]: (r["installed"], r["running"], r["pid"]) for r in rows[-3:]}

    def event(self, kind, version):
        return [e["event_time"] for e in self.events
                if e["type"] == kind and e["data"].get("version") == version]

    def download_times(self, since):
        return [(e["client"], round(e["t"] - since, 1)) for e in self.starts("/nca-linux-amd64") if e["t"] > since]


def request_table(run, label):
    previous = None
    for e in run.starts():
        named = run.named(e["t"])
        diff = "" if named is None else f"; named {clock(named)}, off {e['t'] - named:+.3f} s"
        gap = "" if previous is None else f"; {e['t'] - previous:.3f} s after the one before"
        print(f"    {label} release.json {clock(e['t'])} from {e['client']} served {e['served']}{gap}{diff}")
        previous = e["t"]


def installed(run, mark, name):
    at, since = run.marks.get(f"{mark}-installed"), run.published(name)
    return (at - since) if at else None, since


def main_part(directory):
    run = Run(directory)
    for identifier, mark, name, version in (("E3", "B", "release-B60", "1.2.6"), ("E4", "C", "release-C60", "1.2.7")):
        took, since = installed(run, mark, name)
        started, finished = run.event("update.started", version), run.event("update.finished", version)
        ok = took is not None and took <= 600 and len(started) >= 1 and len(finished) >= 1
        extra = ""
        if started:
            extra += f"; update.started {started[0] - since:.1f} s after the publish (x{len(started)})"
        if finished:
            extra += f"; update.finished {finished[0] - since:.1f} s after it (x{len(finished)})"
        if identifier == "E4":
            last = run.reads[-1]["update"]
            versions = [m["version"] for m in last["machines"]]
            ok = ok and versions == [version] * 3 and last["state"] == "idle" and last["target"] is None
            extra += f"; status afterwards: machines {versions}, state {last['state']}, target {last['target']}"
        say(identifier, ok, f"all 3 machines seen running {version} "
            f"{'%.1f s' % took if took is not None else 'never'} after the publish (polled every 5 s){extra}; "
            f"downloads (machine, s after publish) {run.download_times(since)[:3]}")

    begin, end = run.marks["idle-start"], run.marks["idle-end"]
    first_read = run.reads[0]["wall"] + run.reads[0]["ms"] / 1000
    slots = sorted({r["update"]["next_check"] for r in run.reads})
    slots = [s for s in slots if s > first_read and s + 10 < end]
    requests = [e for e in run.starts() if first_read < e["t"] < end]
    per_slot = [[e["t"] - s for e in requests if abs(e["t"] - s) <= 10] for s in slots]
    unmatched = [e["t"] for e in requests if not any(abs(e["t"] - s) <= 10 for s in slots)]
    offs = [round(e["t"] - run.named(e["t"]), 3) for e in requests]
    nothing_new = {r["update"]["last_check"]["result"] for r in run.reads}
    ok = (len(slots) >= 6 and all(len(p) == 1 for p in per_slot) and not unmatched
          and all(abs(o) <= 10 for o in offs) and nothing_new == {"up_to_date"})
    say("E5", ok, f"{len(slots)} named times ({len(slots) - 1} intervals), requests per named time "
        f"{[len(p) for p in per_slot]}, unmatched requests {len(unmatched)}, request minus named time (s) "
        f"{offs}, steps between named times (s) {[round(b - a, 3) for a, b in zip(slots, slots[1:])]}, "
        f"last_check results {sorted(nothing_new)}, status reads {len(run.reads)} ok {run.read_errors} failed, "
        f"window {end - begin:.0f} s")
    request_table(run, "main")


def outage_part(directory):
    run = Run(directory)
    stop, resume = run.marks["source-stopped"], run.marks["source-resuming"]
    listening = next(e["t"] for e in run.log if e.get("phase") == "listening" and e["t"] > stop)
    window = [r for r in run.reads if stop < r["wall"] < resume]
    checks = {}
    for r in window:
        c = r["update"]["last_check"]
        if c and c["at"] > stop:
            checks.setdefault(c["at"], r)
    good, texts = [], []
    for at, r in sorted(checks.items()):
        u, c = r["update"], r["update"]["last_check"]
        ahead = None if u["next_check"] is None else u["next_check"] - at
        good.append(c["result"] == "unreachable" and bool(c["message"]) and ahead is not None
                    and u["next_check"] > r["wall"] and 0 < ahead <= 60)
        texts.append(f"{clock(at)} {c['result']} '{c['message']}' next {ahead and round(ahead, 1)} s later")
    states = sorted({(r["update"]["state"], r["update"]["target"]) for r in window}, key=str)
    unchanged = run.facts_of("stop-begin") == run.facts_of("stop-end")
    ok = (resume - stop >= 180 and len(good) >= 3 and all(good) and states == [("idle", None)] and unchanged)
    say("E6", ok, f"stopped {resume - stop:.0f} s; {len(good)} checks while stopped, all as expected: {all(good)}; "
        f"(state, target) seen {states}; installed/running/pid unchanged: {unchanged}")
    for t in texts:
        print(f"    {t}")

    after = [e for e in run.starts() if e["t"] > listening]
    first = after[0]["t"] if after else None
    named = run.named(first) if first else None
    started = run.event("update.started", "1.2.6")
    took = run.marks.get("B-installed")
    ok = bool(first and named and abs(first - named) <= 10 and started and 0 <= started[0] - first <= 30
              and took and took - listening <= 600)
    say("E7", ok, f"source listening again {clock(listening)}; first release.json request "
        f"{first and round(first - listening, 1)} s later, named time off {first and named and round(first - named, 3)} s; "
        f"update.started(1.2.6) {started and round(started[0] - first, 2)} s after that request (x{len(started)}); "
        f"all 3 machines seen on 1.2.6 {took and round(took - listening, 1)} s after the return")

    declared, published, closed = run.marks["declared-manual"], run.published("release-C60"), run.marks["manual-window-end"]
    asked = [e for e in run.starts(None) if declared < e["t"] <= closed]
    unchanged = run.facts_of("manual-begin") == run.facts_of("manual-end")
    in_window = [r for r in run.reads if declared < r["wall"] <= closed]
    flags = sorted({(r["update"]["automatic"], r["update"]["next_check"], r["update"]["version"]) for r in in_window}, key=str)
    status = json.loads((directory / "status-manual.json").read_text())["update"]
    ok = (closed - published >= 300 and not asked and unchanged and status["automatic"] is False
          and status["next_check"] is None)
    say("E8", ok, f"{closed - published:.0f} s from the publish of 1.2.7 to the end of the window; requests at the "
        f"source since the declaration returned: {len(asked)}; installed/running/pid unchanged: {unchanged}; "
        f"status automatic {status['automatic']}, next_check {status['next_check']}, version {status['version']}, "
        f"state {status['state']}; (automatic, next_check, version) over {len(in_window)} reads {flags}")

    called = run.marks["start-call"]
    took = run.marks.get("C-installed")
    answer = json.loads((directory / "start.json").read_text())["update"]
    ok = bool(took and took - called <= 600)
    say("E9", ok, f"start answered state {answer['state']}, target {answer['target']}, "
        f"result {answer['last_check']['result']}; all 3 machines seen on 1.2.7 "
        f"{took and round(took - called, 1)} s after the call; requests since the call "
        f"{[(e['path'], e['client'], round(e['t'] - called, 1)) for e in run.starts(None) if e['t'] > called][:8]}")
    print(f"    status reads {len(run.reads)} ok, {run.read_errors} failed")
    request_table(run, "outage")


def control_part(directory):
    run = Run(directory)
    published, end = run.published("release-B60"), run.marks["control-window-end"]
    rows = [f for f in run.facts if f["label"] == "B" and f["t"] <= end + 1]
    seen = sorted({(r["installed"][:12], r["running"][:12]) for r in rows})
    asked = [e for e in run.starts() if e["t"] <= end]
    ok = "B-not-installed" in run.marks and end - published >= 600 and len(seen) == 1 and not asked
    say("E10", ok, f"{end - published:.0f} s after the publish: B installed: {'B-installed' in run.marks}; "
        f"(installed, running) SHA-256 prefixes seen on the 3 machines {seen} in {len(rows)} polls; "
        f"release.json requests in the window {len(asked)}")
    after = run.marks.get("after-start-installed")
    status = json.loads((directory / "status-after-window.json").read_text())["update"]
    print(f"    status after the window: automatic {status['automatic']}, next_check {status['next_check']}, "
          f"last_check {status['last_check']}, version {status['version']}")
    print(f"    after one start: B installed: {after is not None}"
          + (f", {after - run.marks['start-call']:.1f} s after the call" if after else ""))


def main():
    if sys.argv[1] == "pair":
        _, _, born, around = pair_of(pathlib.Path(sys.argv[2]), sys.argv[3], sys.argv[4])
        print(f"pair {sys.argv[3]}/{sys.argv[4]}: created {born:.1f} s apart, next checks {around:.0f} s apart")
        sys.exit(0 if born < 60 and around > 600 else 1)
    root = pathlib.Path(sys.argv[2])
    for name, part in (("part1", part1), ("main", main_part), ("outage", outage_part), ("control", control_part)):
        print(f"== {name}")
        if not (root / name).exists():
            print("    not run")
            continue
        try:
            part(root / name)
        except Exception as error:  # a part that did not finish is reported, not hidden
            print(f"    could not be analysed: {type(error).__name__}: {error}")


main()
