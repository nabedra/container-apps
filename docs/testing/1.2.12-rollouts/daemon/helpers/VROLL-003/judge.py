"""The sentences of VROLL-003, from what the clients, the pods and Docker wrote down. All of them read the same clock.

    judge.py OUT [--control]

Each sentence is PASS, FAIL or NOT OBSERVED, over all runs. Exit 0 when all five are PASS. With --control, exit 0 when (1) is
FAIL because old containers got SIGKILL as soon as their replacements started, while the ingress sent them requests."""
import collections
import json
import sys
from pathlib import Path

OUT, CONTROL = Path(sys.argv[1]), "--control" in sys.argv[2:]
PODS, REQUESTS, LAST, SETTLED = 3, 6000, 25, 5
KILLED_WITHIN, SENT_WITHIN = 1.0, 0.5  # seconds: of a control's kill after a replacement's start, of the last request before it
Request = collections.namedtuple("Request", "name due sent end status version pod reason")


def clients(run):
    found = []
    for path in sorted(OUT.glob(f"requests-{run}-*.tsv")):
        for line in path.read_text().splitlines():
            name, due, sent, end, status, version, pod, reason = line.split("\t")
            found.append(Request(name, float(due), float(sent), float(end), int(status), version, pod, reason))
    return found


def pods():
    """What each container wrote: container id to its lines, by kind."""
    found = {}
    for path in OUT.glob("pods-m*.log"):
        for line in path.read_text().splitlines():
            container, what, *rest = line.split()
            pod = found.setdefault(container, {"requests": [], "late": []})
            if what == "start":
                pod.update(start=float(rest[0]), id=rest[1], version=rest[2])
            elif what in ("ready", "SIGTERM", "end"):
                pod[what] = float(rest[0])
            elif what == "request":
                pod["requests"].append((float(rest[0]), rest[1]))
            elif what == "late":
                pod["late"].append((float(rest[0]), rest[1]))
    return found


def docker():
    """What Docker did with each container: its start, its signals and its end."""
    found = {}
    for path in OUT.glob("events-m*.jsonl"):
        for line in path.read_text().splitlines():
            event = json.loads(line)
            said, when = event["Actor"]["Attributes"], event["timeNano"] / 1e9
            if not said.get("nca.alloc", "").startswith("web/"):
                continue
            c = found.setdefault(event["Actor"]["ID"], {"machine": path.stem.split("-")[1], "signals": []})
            if event["Action"] == "start":
                c.setdefault("start", when)
            elif event["Action"] == "kill":
                c["signals"].append((when, said["signal"]))
            elif event["Action"] == "die":
                c.setdefault("die", (when, said["exitCode"]))
    return found


def verdict(good, seen=True):
    return "FAIL" if not good else "PASS" if seen else "NOT OBSERVED"


def judge(run, logs, events):
    """The verdict and the numbers of each sentence for one update."""
    sent, update = sorted(clients(run["run"]), key=lambda r: r.sent), run["update"]
    old = {c["id"]: c["machine"] for c in run["old"]}
    new = {i: c for i, c in events.items() if update <= c.get("start", 0) <= run["ended_at"]}
    app = {logs[i]["id"]: logs[i]["version"] for i in [*old, *new] if "id" in logs.get(i, {})}
    # Every answer has to be of a pod that Docker ran, with the version that this pod has.
    failed = [r for r in sent if r.reason != "-" or app.get(r.pod) != r.version]
    ended = run["not_ended_at"]
    during = collections.Counter(r.version for r in sent if update <= r.sent <= ended and r.reason == "-")
    last = [r for r in sent if r.sent >= sent[-1].sent - LAST]
    settled = [r for r in sent if r.sent >= ended + SETTLED]
    other = [r for r in {*last, *settled} if r.reason != "-" or r.version != "v2"]
    # What the clients got must be in the logs of the pods, or these say nothing about (4) and (5).
    logged = {name for i in [*old, *new] for _, name in logs.get(i, {}).get("requests", [])}
    missing = sum(r.reason == "-" and r.name not in logged for r in sent)

    early, first = 0, []
    for i in new:
        pod = logs.get(i, {})
        came = [when for when, _ in pod.get("requests", [])]
        if came and "ready" in pod:
            first.append((min(came) - pod["ready"], pod["ready"] - pod["start"]))
        early += sum(when < pod.get("ready", float("inf")) for when in came)
    after, gaps, whole = 0, [], 0
    for i in old:
        pod, signals = logs.get(i, {}), events.get(i, {}).get("signals", [])
        term = min((when for when, signal in signals if signal == "15"), default=None)
        whole += term is not None and "end" in pod
        if term is None or not pod.get("requests"):
            continue
        came = pod["requests"] + pod["late"]
        after += sum(when >= term for when, _ in came)
        gaps.append(term - max(when for when, _ in came))

    reasons = collections.Counter(r.reason if r.reason != "-" else "of_no_pod_that_ran" for r in failed)
    late = max(r.sent - r.due for r in sent)
    per = collections.Counter(r.name.split("-")[1] for r in sent)
    lost = sum(max(int(r.name.split("-")[2]) for r in sent if r.name.split("-")[1] == k) + 1 - n for k, n in per.items())
    result = {
        1: (verdict(not failed, len(sent) >= REQUESTS and not lost),
            f"{len(failed)} of {len(sent)} requests failed ({', '.join(f'{k} {n}' for k, n in sorted(per.items()))}; sent at most {late * 1000:.0f} ms late;"
            f" slowest answer {max(r.end - r.sent for r in sent) * 1000:.0f} ms){': ' if reasons else ''}{', '.join(f'{n} {k}' for k, n in reasons.most_common())}"),
        2: (verdict(during["v1"] and during["v2"]), f"{during['v1']} answers of v1 and {during['v2']} of v2 in the {ended - update:.1f} s of the rollout"),
        3: (verdict(run["state"] == "ready" and not other, bool(last and settled)),
            f"{len(other)} of {len({*last, *settled})} not v2 ({len(last)} in the last {LAST} s, {len(settled)} from {SETTLED} s after the end; the rollout: {run['state']})"),
        4: (verdict(not early, len(new) == len(first) == PODS and not missing),
            f"{early} requests before the ready check of {len(new)} new pods; the first came "
            + (", ".join(f"{a * 1000:.0f}" for a, _ in sorted(first)) or "never") + " ms after it, and the pods had listened for "
            + (", ".join(f"{b:.1f}" for _, b in sorted(first)) or "-") + " s before it"),
        5: (verdict(not after, whole == len(gaps) == PODS and not missing),
            f"{after} requests after the SIGTERM of {len(gaps)} old pods; the last came " + ", ".join(f"{g:.2f}" for g in sorted(gaps)) + " s before it"
            if gaps else "no old pod got SIGTERM"),
    }
    return result, missing, kills(old, new, logs, events, sent, failed)


def kills(old, new, logs, events, sent, failed):
    """How each old container ended, for the control."""
    found = []
    for i, machine in old.items():
        c, came = events.get(i, {"signals": []}), [when for when, _ in logs.get(i, {}).get("requests", [])]
        when, signal = min(c["signals"], default=(None, None))
        starts = [n["start"] for n in new.values() if n["machine"] == machine]
        found.append({"machine": machine, "signal": signal, "exit": c.get("die", (None, None))[1],
                      "after_start": when - min(starts) if when and starts else None,
                      "last_request": when - max(came) if when and came else None})
    at_once = [k for k in found if k["signal"] == "9" and k["exit"] == "137" and k["after_start"] is not None
               and 0 <= k["after_start"] <= KILLED_WITHIN and k["last_request"] is not None and k["last_request"] <= SENT_WITHIN]
    return found, len(at_once) == len(old) == PODS


def main():
    logs, events = pods(), docker()
    runs = [json.loads(line) for line in (OUT / "runs.jsonl").read_text().splitlines()]
    total, held = collections.defaultdict(list), False
    for run in runs:
        result, missing, (found, at_once) = judge(run, logs, events)
        print(f"run {run['run']}, load {run['load_at_start']} at the start and {run['load_at_end']} at the end")
        for number, (word, text) in result.items():
            total[number].append(word)
            print(f"  ({number}) {word}: {text}")
        if missing:
            print(f"  {missing} answers are in no pod's log")
        held |= at_once and result[1][0] == "FAIL"
        for k in found if CONTROL else []:
            numbers = [f"{k[n] * 1000:.0f} ms" if k[n] is not None else "never" for n in ("after_start", "last_request")]
            print(f"  old container on {k['machine']}: signal {k['signal']} {numbers[0]} after the start of its replacement and "
                  f"{numbers[1]} after its last request, exit code {k['exit']}")
    print("all runs")
    for number, words in sorted(total.items()):
        word = "FAIL" if "FAIL" in words else "PASS" if set(words) == {"PASS"} else "NOT OBSERVED"
        total[number] = word
        print(f"  ({number}) {word}")
    if CONTROL:
        print("control: " + ("it failed (1), after SIGKILL to every old container under load" if held else "NOT HELD, it did not fail (1) for the reason that it has to"))
        return not held
    good = len(runs) == 3 and set(total.values()) == {"PASS"}
    print(f"VROLL-003: {'PASS' if good else 'not a PASS'} on {len(runs)} of 3 runs")
    return not good


sys.exit(main())
