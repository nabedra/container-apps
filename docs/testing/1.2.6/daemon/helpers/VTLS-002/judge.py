#!/usr/bin/env python3
"""Judge one run of VTLS-002.  judge.py RUN [KEYS]

Reads RUN/handshakes.jsonl (client.py), authority.jsonl (tap.py), actions.jsonl and leader.jsonl
(scenario.py), and every file below RUN/logs for private keys: for anything shaped like one, and for the
very bytes of each key found below KEYS (the ingress's own files, which never leave the machine). Prints one line for each sentence,
PASS, FAIL or NOT OBSERVED with its numbers, and exits 0 only when all six are PASS.
"""
import gzip, json, os, sys

import keys

RUN = sys.argv[1]
KEYS = sys.argv[2] if len(sys.argv) > 2 else None
SLACK = 2.0  # seconds: certificate and window times are whole seconds, and an order takes a moment to arrive


def lines(name):
    path = os.path.join(RUN, name)
    try:
        with open(path) if os.path.exists(path) else gzip.open(path + ".gz", "rt") as f:
            return [json.loads(x) for x in f if x.endswith("\n")]
    except OSError:
        return []


hs = sorted(lines("handshakes.jsonl"), key=lambda h: h["t"])
auth = lines("authority.jsonl")
acts = lines("actions.jsonl")
leaders = lines("leader.jsonl")
start = next((x for x in acts if x["action"] == "start"), None)
# What happened after the scenario ended, while the logs were collected, is not part of the run.
ended = next((x["t"] for x in acts if x["action"] == "end"), float("inf"))
auth = [x for x in auth if x["t"] <= ended]
results = []


def verdict(n, state, text):
    results.append(state)
    print(f"({n}) {state}: {text}")


if not start or not hs:
    for n in range(1, 7):
        verdict(n, "NOT OBSERVED", "no run")
    sys.exit(1)
machines, domains = start["machines"], start["domains"]
cert_lines = [x for x in auth if x["op"] == "cert"]
orders = [x for x in auth if x["op"] == "order"]
by_serial = {c["serial"]: c for c in cert_lines}


def first(action, **match):
    return next((x for x in acts if x["action"] == action and all(x.get(k) == v for k, v in match.items())), None)


# The time a machine counts as switched off: from the moment the check begins to stop it until its daemon
# is active again. From then on each connection that is refused, silent or fails counts: each one begun from
# then on, whatever happens to it, and each one begun earlier that is refused or fails from then on. One that
# was begun while the machine was off and never got an answer belongs to the time it was off. The 10 s of
# sentence (4) are for the newest certificate, not for connections. (docs/testing/1.2.6/READINGS.md, VTLS-002.)
off_windows = []
for x in acts:
    if x["action"] == "off_begin":
        back = next((y["t"] for y in acts if y["action"] == "daemon_back" and y["machine"] == x["machine"]
                     and y["t"] > x["t"]), float("inf"))
        off_windows.append((x["machine"], x["t"], back))


def no_connection(h):
    """Nothing answered: refused, unreachable or silent. Not a handshake that went wrong."""
    return not h["ok"] and h.get("error", "").split(":")[0] in ("ConnectionRefusedError", "TimeoutError", "OSError")


def never_answered(h):
    """The client gave up on a connection that nothing had taken. One that was taken and then got nothing
    ("The handshake operation timed out") is not this: it failed."""
    return h.get("error") == "TimeoutError: timed out"


def off_time(h):
    """Why the time a machine was off answers for this connection: it "ended" in it, or it was begun in it
    and is one that never got an answer, still "waiting" when the daemon was back. None: it counts."""
    done = h.get("done", h["t"])
    for machine, off, back in off_windows:
        if h["machine"] == machine:
            if off <= done <= back:
                return "ended"
            if off <= h["t"] < back and never_answered(h):
                return "waiting"
    return None


# (1) Replaced at least 3 times, each before its end.
def sightings(domain):
    seen = {}
    for h in hs:
        if h["domain"] == domain and "serial" in h and h["serial"] not in seen:
            seen[h["serial"]] = h
    return list(seen.values())


replaced, late = {}, []
for d in domains:
    s = sightings(d)
    replaced[d] = len(s) - 1
    for old, new in zip(s, s[1:]):
        if new["t"] >= old["not_after"]:
            late.append(f"{d}: the successor of {old['serial']:x} was seen {new['t'] - old['not_after']:.0f} s after its end")
    # The last one seen must not have run out either: that is a replacement that never came.
    if s and hs[-1]["t"] >= max(c["not_after"] for c in s):
        late.append(f"{d}: the newest certificate ended {hs[-1]['t'] - max(c['not_after'] for c in s):.0f} s before the end of the run")
count = ", ".join(f"{d} {replaced[d]}" for d in domains)
if late:
    verdict(1, "FAIL", f"replacements: {count}; " + "; ".join(late[:3]))
elif any(v < 3 for v in replaced.values()):
    verdict(1, "FAIL", f"replacements: {count}; 3 are asked for")
else:
    verdict(1, "PASS", f"replacements: {count}, each before the end of the one before")

# (2) No handshake fails and none presents an expired certificate, except on a machine switched off.
bad = [h for h in hs if not off_time(h) and (not h["ok"] or h["not_after"] < h["t"])]
skipped = sum(1 for h in hs if off_time(h) == "ended" and not h["ok"])
waiting = [h for h in hs if off_time(h) == "waiting"]
serving_from = (first("all_serving") or {}).get("t")
gaps = []
if serving_from:
    bad = [h for h in bad if h["t"] >= serving_from]
    end = hs[-1]["t"]
    for m in machines:
        for d in domains:
            ts = [h["t"] for h in hs if h["machine"] == m and h["domain"] == d and h["t"] >= serving_from]
            rate = len(ts) / max(1.0, end - serving_from)
            gap = max((y - x for x, y in zip(ts, ts[1:])), default=end - serving_from)
            if rate < 4.5 or gap > 3:
                gaps.append(f"{m} {d}: {rate:.1f}/s, longest gap {gap:.1f} s")
total = sum(1 for h in hs if serving_from and h["t"] >= serving_from)
expired = sum(1 for h in bad if "not_after" in h and h["not_after"] < h["t"])
if bad:
    worst = bad[0]
    # What kind of failure it was: nothing answered, or a handshake that went wrong.
    silent = sum(1 for h in bad if no_connection(h))
    returned = []  # for each failure on a machine that had been off: was it begun after the daemon was back?
    for h in bad:
        backs = [back for m, off, back in off_windows if h["machine"] == m and off <= h.get("done", h["t"])]
        if backs and h.get("done", h["t"]) > backs[-1]:
            returned.append(h["t"] >= backs[-1])
    after = sum(returned)
    verdict(2, "FAIL", f"{len(bad)} of {total} handshakes failed or presented an expired certificate ({expired} expired, {silent} connections refused or silent; "
                       f"on the machine that was off, {after} begun after its daemon was back and {len(returned) - after} begun earlier); first: "
                       f"{worst['machine']} {worst['domain']} at {worst['t']:.1f}: {worst.get('error', 'expired')}")
elif not serving_from or gaps:
    verdict(2, "NOT OBSERVED", "; ".join(gaps[:4]) or "the machines never all served both domains")
else:
    verdict(2, "PASS", f"0 of {total} handshakes failed or presented an expired certificate "
                       f"({skipped} failures on the machine switched off are excused and {len(waiting)} more, listed below; 0 connections refused or silent otherwise)")
# Those excused although they ended after the daemon was back, apart, with when they were begun.
for machine, off, back in off_windows:
    mine = [h for h in waiting if h["machine"] == machine and off <= h["t"] < back]
    on = next((x["t"] for x in acts if x["action"] == "on_begin" and x["machine"] == machine and x["t"] > off), None)
    text = f"    excused apart: {len(mine)} connections to {machine}, begun while it was off and never answered, given up after its daemon was back"
    if mine:
        begun = ", ".join("%.2f" % (back - h["t"]) for h in mine)
        given_up = [h["done"] - back for h in mine]
        text += f" (given up {min(given_up):.2f} to {max(given_up):.2f} s after); begun, in seconds before the daemon was back: {begun}"
        if on:
            text += f"; the machine was started {back - on:.2f} s before it"
    print(text)

# (3) The leader killed between order and finalize.
k = first("leader_killed")
if not k:
    verdict(3, "NOT OBSERVED", "no leader was killed between an order and its finalize")
else:
    domain = k["domains"][0]
    finalized_before = [x for x in auth if x["op"] == "finalize" and x["order"] == k["order"] and x["t"] <= k["t"]]
    old = [c for c in cert_lines if domain in c["domains"] and c["t"] < k["t"]]
    new = [c for c in cert_lines if domain in c["domains"] and c["t"] > k["t"]]
    if finalized_before or k["ordered"] >= k["t"] or not old:
        verdict(3, "NOT OBSERVED", "the kill did not fall between order and finalize")
    elif not new:
        verdict(3, "FAIL", f"{domain}: no certificate after the leader on {k['machine']} was killed")
    else:
        fin = next((x for x in auth if x["op"] == "finalize" and x["t"] > k["t"] and x["status"] < 300 and
                    any(o["order"] == x["order"] and domain in o["domains"] for o in orders)), None)
        then = [x["leader"] for x in leaders if x["leader"] and fin and k["t"] < x["t"] <= fin["t"] + 1]
        served = next((h for h in hs if h["domain"] == domain and h.get("serial") == new[0]["serial"] and h["ok"]), None)
        end = old[-1]["not_after"]
        under = (first("leader_now") or {}).get("machine")
        if not served or served["t"] >= end:
            verdict(3, "FAIL", f"{domain}: the new certificate was not served before the old one ended")
        elif not under or (then and then[-1] == k["machine"]):
            verdict(3, "NOT OBSERVED", f"no other leader than {k['machine']} was seen before the finalize")
        else:
            verdict(3, "PASS", f"{domain}: leader {k['machine']} killed {k['t'] - k['ordered']:.1f} s after the order, before its "
                               f"finalize; leader {under} finished it, served {end - served['t']:.0f} s before the old end")

# (4) A machine off during a whole renewal presents the newest at most 10 s after its daemon is back.
off, back = first("off_done"), first("daemon_back")
if not off or not back:
    verdict(4, "NOT OBSERVED", "no machine was switched off and on")
else:
    m = off["machine"]
    on = first("on_begin")["t"]
    whole = [d for d in domains
             if any(o["t"] > off["t"] and d in o["domains"] and any(
                 d in c["domains"] and o["t"] < c["t"] < on for c in cert_lines) for o in orders)]
    wrong, took = [], []
    for d in domains:
        newest = max((c for c in cert_lines if d in c["domains"] and c["t"] < back["t"]), key=lambda c: c["t"], default=None)
        if not newest:
            continue
        issued_by = {c["serial"]: c["t"] for c in cert_lines if d in c["domains"]}
        after = [h for h in hs if h["machine"] == m and h["domain"] == d and h["t"] >= back["t"]]
        good = lambda h: h["ok"] and issued_by.get(h["serial"], 0) >= newest["t"]
        hit = next((h for h in after if good(h)), None)
        late_ones = [h for h in after if h["t"] > back["t"] + 10 and not good(h)]
        if not hit or hit["t"] - back["t"] > 10 or late_ones:
            wrong.append(f"{d}: " + (f"newest after {hit['t'] - back['t']:.1f} s" if hit else "newest never seen")
                         + (f", {len(late_ones)} handshakes after 10 s without it" if late_ones else ""))
        else:
            took.append(f"{d} {hit['t'] - back['t']:.1f} s")
    if not whole:
        verdict(4, "NOT OBSERVED", f"no whole renewal while {m} was off")
    elif wrong:
        verdict(4, "FAIL", f"{m}: " + "; ".join(wrong))
    elif not took:
        verdict(4, "NOT OBSERVED", "nothing seen on the returned machine")
    else:
        verdict(4, "PASS", f"{m} off for a whole renewal of {', '.join(whole)}; newest after its daemon was back: {', '.join(took)}")

# (5) Renewal orders: what they name and when they start.
wrong, inside, without = [], 0, 0
ari_off_at = (first("ari_off") or {}).get("t", float("inf"))
for o in orders:
    d = o["domains"][0]
    before = [c for c in cert_lines if d in c["domains"] and c["t"] < o["t"]]
    if not before:
        continue
    c = before[-1]
    window = [x for x in auth if x["op"] == "ari" and x["certid"] == c["certid"] and x["t"] < o["t"]]
    at = (o["t"] - c["not_before"]) / (c["not_after"] - c["not_before"])
    where = f"{d} at {at:.0%} of the lifetime"
    if window:
        w = window[-1]
        if o["replaces"] != c["certid"]:
            wrong.append(f"{where}: replaces {o['replaces'] or 'nothing'}, not {c['certid']}")
        if not w["start"] - SLACK <= o["t"] <= w["end"] + SLACK:
            wrong.append(f"{where}: outside the window ({w['start'] - c['not_before']}..{w['end'] - c['not_before']} s, "
                         f"started at {o['t'] - c['not_before']:.0f} s)")
        inside += 1
    elif c["ari"] and o["t"] < ari_off_at:
        wrong.append(f"{where}: ARI was on and the window was never asked for")
    else:
        left = 1 - at
        if not 0.20 <= left <= 0.50:
            wrong.append(f"{where}: {left:.0%} of the lifetime left, 20 to 50% asked for")
        if o["replaces"] and o["replaces"] != c["certid"]:
            wrong.append(f"{where}: replaces another certificate")
        without += 1
text = f"{inside} renewal orders with ARI, {without} without"
if wrong:
    verdict(5, "FAIL", f"{text}; {len(wrong)} wrong: " + "; ".join(wrong[:3]))
elif inside < len(domains) or without < len(domains):
    verdict(5, "NOT OBSERVED", text)
else:
    verdict(5, "PASS", text + ": each with ARI named its certificate and started in the window, "
                              "each without started with 20 to 50% left")

# (6) No private key in a log, event, error or API answer.
files, leaks, stored = keys.scan(os.path.join(RUN, "logs"), KEYS)
needed = ("journal", "events", "api")  # each of the sentence's places must have been collected
missing = [w for w in needed if not any(w in os.path.basename(p) and size for p, size in files)]
if leaks:
    verdict(6, "FAIL", f"{len(leaks)} finds: " + "; ".join(sorted(set(leaks))[:4]))
elif missing:
    verdict(6, "NOT OBSERVED", "not collected: " + ", ".join(missing))
else:
    verdict(6, "PASS", f"0 keys in {len(files)} files, {sum(s for _, s in files)} bytes of journals, events and API answers "
                       f"({stored} stored keys also looked for by their bytes)")

sys.exit(0 if results == ["PASS"] * 6 else 1)
