#!/usr/bin/env python3
"""VING-004. judge.py OUT [--system ours]: one line per sentence, exit 0 only if every sentence held."""
import json
import statistics
import sys
from pathlib import Path

out = Path(sys.argv[1])
ours = sys.argv[sys.argv.index("--system") + 1] if "--system" in sys.argv else "ours"
rows = [json.loads(line) for line in (out / "results.jsonl").read_text().splitlines() if line.startswith("{")]
if ours == "slow":
    rows += [json.loads(line) for line in (out / "slow.jsonl").read_text().splitlines()]
verdicts = []


def say(sentence, result, text):
    verdicts.append(result)
    print(f"{result:12} {sentence}: {text}")


def values(system, test, key):
    return [r[key] for r in rows if r["system"] == system and r["test"] == test and key in r]


def describe(v):
    return f"{statistics.median(v):.6g} (of {', '.join(f'{x:.6g}' for x in v)})" if v else "none"


def enough(test, *systems, runs=5):
    return all(len(values(s, test, "p99_ms" if test.endswith("rate") else
                          "new_tls_a_second" if test == "newtls-max" else "rps")) >= runs for s in systems)


def cpu(system, test):
    v = values(system, test, "cpu_ingress_pod_client")
    return [round(statistics.median(x[i] for x in v)) for i in range(3)] if v else [0, 0, 0]


# Every value, for the report.
print("Values (median, then each run); CPU busy is ingress/pod/client in percent of its own CPUs")
for system in ("caddy", ours):
    for test in ("h1-max", "h1tls-max", "h2-max", "h2m10-max", "h1-rate", "h1tls-rate", "h2-rate", "newtls-max"):
        for key in ("rps", "p99_ms", "p50_ms", "p999_ms", "new_tls_a_second", "failed", "generator_late_p99_ms"):
            v = values(system, test, key)
            if v:
                print(f"  {system:5} {test:11} {key:21} {describe(v)}")
        if values(system, test, "cpu_ingress_pod_client"):
            print(f"  {system:5} {test:11} cpu                   {cpu(system, test)}")
direct = values("none", "direct", "rps")
print(f"  the pod without an ingress: {describe(direct)} requests a second")

# Is Caddy's side a fair reference?
top = max([statistics.median(values("caddy", t, "rps")) for t in ("h1-max", "h1tls-max", "h2-max", "h2m10-max")
           if values("caddy", t, "rps")] or [0])
limited = []
for test in ("h1-max", "h1tls-max", "h2-max", "h2m10-max", "newtls-max"):
    ingress, pod, client = cpu("caddy", test)
    broke = sum(values("caddy", test, "failed"))
    if test == "h2m10-max" and broke:  # Caddy's own failure under 640 requests in flight: h2-max is its HTTP/2 value
        print(f"  note: Caddy failed {broke} requests with 10 streams a connection (caddy-errors.txt)")
    elif ingress < 90 or pod > 90 or client > 90 or broke:
        limited.append(f"{test} {ingress}/{pod}/{client}, {broke} failed")
say("reference", "PASS" if not limited and direct and direct[0] > 1.5 * top else "FAIL",
    f"Caddy's own CPUs are what limits it (under 90 % or a busy pod or client: {limited or 'none'}; "
    f"pod alone {direct[0] if direct else 0:.0f}/s, Caddy at most {top:.0f}/s)")

for sentence, tests, key in (("(1)", ("h1-max", "h1tls-max", "h2-max", "h2m10-max"), "rps"),
                             ("(4)", ("newtls-max",), "new_tls_a_second")):
    for test in tests:
        a, b = values("caddy", test, key), values(ours, test, key)
        text = f"{test} ours {describe(b)}, Caddy {describe(a)}"
        if not enough(test, "caddy", ours):
            say(sentence, "NOT OBSERVED", text)
        elif statistics.median(b) >= statistics.median(a):
            say(sentence, "PASS", text)
        elif cpu(ours, test)[0] < 90:  # something else than our ingress was the limit
            say(sentence, "NOT OBSERVED", text + f"; our CPUs were only {cpu(ours, test)[0]} % busy")
        else:
            say(sentence, "FAIL", text)

for test in ("h1-rate", "h1tls-rate", "h2-rate"):
    a, b = values("caddy", test, "p99_ms"), values(ours, test, "p99_ms")
    text = f"{test} p99 ms ours {describe(b)}, Caddy {describe(a)}"
    runs = 1 if ours == "slow" else 5
    late = values("caddy", test, "generator_late_p99_ms") + values(ours, test, "generator_late_p99_ms")
    if sum(values("caddy", test, "failed")):
        say("(2)", "NOT OBSERVED", text + "; Caddy failed requests, its p99 is no reference")
        continue
    if not enough(test, "caddy", ours, runs=runs) or min(values("caddy", test, "rps") + values(ours, test, "rps")) < 1980 \
            or statistics.median(late) > 5:
        say("(2)", "NOT OBSERVED", text + "; a value is missing, or not every run held 2,000 a second on time")
        continue
    x, y = statistics.median(a), statistics.median(b)
    say("(2)", "PASS" if y <= x or (x < 2 and y < 2 and y <= x + 0.2) else "FAIL", text)

tests = ("h1-max", "h1tls-max", "h2-max", "h2m10-max", "h1-rate", "h1tls-rate", "h2-rate", "newtls-max")
failed = sum(sum(values(ours, t, "failed")) for t in tests)
seen = sum(len(values(ours, t, "failed")) for t in tests)
say("(3)", "NOT OBSERVED" if seen < 40 else "PASS" if failed == 0 else "FAIL",
    f"ours {failed} failed requests in {seen} measurements (Caddy {sum(sum(values('caddy', t, 'failed')) for t in tests)})")


def peak(system, when):
    return [(r["process"], r["peak_rss_kb"]) for r in rows
            if r["system"] == system and r["test"] == "memory" and r["when"] == when]


a, b = peak("caddy", "after-1-to-4"), peak(ours, "after-1-to-4")
text = f"highest resident memory, KiB: ours {b}, Caddy and CoreDNS {a}"
say("(5)", "NOT OBSERVED" if len(a) != 2 or not b else "PASS" if sum(k for _, k in b) < sum(k for _, k in a) else "FAIL", text)

for system in ("caddy", ours):
    for r in rows:
        if r["system"] == system and r["test"].startswith("scale") or (r["system"] == system and r["test"] == "memory" and r["when"] == "after-6"):
            print("  (6) value", json.dumps(r))


def first(test):
    found = [r for r in rows if r["system"] == ours and r["test"] == test]
    return found[-1] if found else None


sweep, more, spread, mem = first("scale-sweep"), first("scale-one-more"), first("scale-spread"), peak(ours, "after-6")
whole = sweep and sweep["served"] == 10000 and sweep["distinct_certificates"] == 10000 and sweep["not_their_own"] == 0
say("(6) 10,000 domains", "PASS" if whole else "FAIL" if sweep else "NOT OBSERVED",
    f"served {sweep['served']}, own certificates {sweep['distinct_certificates'] - sweep['not_their_own']}" if sweep else "no sweep")
if more and whole:
    ms = more["served_ms_after_deploy_began"]
    say("(6) one more within 1 s", "PASS" if 0 <= ms <= 1000 else "FAIL",
        f"{ms} ms after the deploy began, {more['served_ms_after_deploy_returned']} ms after it returned")
else:
    say("(6) one more within 1 s", "NOT OBSERVED", str(more))
if spread and whole and spread["rps"] >= 1980 and spread["domains_visited"] >= 10000 and spread["generator_late_p99_ms"] <= 5:
    say("(6) no failure", "PASS" if spread["failed"] == 0 else "FAIL", f"{spread['failed']} of {spread['requests']}")
    say("(6) p99 under 5 ms", "PASS" if spread["p99_ms"] < 5 else "FAIL", f"{spread['p99_ms']} ms")
else:
    say("(6) no failure", "NOT OBSERVED", str(spread))
    say("(6) p99 under 5 ms", "NOT OBSERVED", str(spread))
worst = max([k for _, k in mem], default=0) * 1024
say("(6) memory under 400 MB", "NOT OBSERVED" if not mem or not whole else "PASS" if sum(k for _, k in mem) * 1024 < 400e6 else "FAIL",
    f"highest {sum(k for _, k in mem) * 1024 / 1e6:.0f} MB")

sys.exit(0 if all(v == "PASS" for v in verdicts) else 1)
