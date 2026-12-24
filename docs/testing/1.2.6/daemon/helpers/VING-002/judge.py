"""Reads what a run of VING-002 wrote and prints one line per sentence of the pass criteria.

    judge.py OUT product|control "PHASES"

Exit 0: in `product` every sentence passed; in `control` the quiet cluster lost nothing and at least one of
(1), (3) and (5) failed.
"""
import collections
import gzip
import json
import os
import sys

out, mode, wanted = sys.argv[1], sys.argv[2], sys.argv[3].split()
RATE = 1000  # requests a second: 500 on new and 500 on kept connections
SOCKETS = 20

with gzip.open(f"{out}/load.jsonl.gz", "rt") as file:
    events = [json.loads(line) for line in file if line.endswith("\n")]
marks = [json.loads(line) for line in open(f"{out}/phases.jsonl")]
actions = []
for line in open(f"{out}/actions.jsonl"):
    if line.startswith("{"):
        actions.append(json.loads(line))
windows = {a["phase"]: (a["t"], b["t"]) for a, b in zip(marks, marks[1:])}


def within(name, t):
    return name in windows and windows[name][0] <= t < windows[name][1]


class Phase:
    def __init__(self, name):
        start, end = windows[name]
        self.seconds = (end - start) / 1000
        mine = [e for e in events if within(name, e["t"])]
        ticks = [e for e in mine if e["k"] == "tick"]
        self.n = collections.Counter()
        for tick in ticks:
            self.n.update(tick["n"])
        self.sent = sum(v for k, v in self.n.items() if k.startswith("sent_"))
        self.rate = self.sent / self.seconds if self.seconds else 0
        self.stamps = set().union(*(tick["stamps"] for tick in ticks)) if ticks else set()
        self.ws_open = min((tick["ws_open"] for tick in ticks), default=0)
        self.max_new = max((tick["max_new_ms"] for tick in ticks), default=0)
        self.fails = [e for e in mine if e["k"] == "fail"]
        self.cuts = [e for e in mine if e["k"] == "cut"]
        self.sockets = [e for e in mine if e["k"] == "ws"]
        self.slow = [e for e in mine if e["k"] == "slow"]
        self.resent = self.n["resent"]
        self.goaway_errors = [e for e in mine if e["k"] == "goaway_error"]

    def refused_or_reset(self):
        """Connections refused or reset, or ended without the notice the protocol has for it."""
        return [e for e in self.fails if e["cause"] in ("refused", "reset", "dial") or e["cause"].startswith("tls")] + self.cuts

    def lost(self):
        return len(self.fails) + len(self.cuts) + len(self.sockets)

    def figures(self):
        causes = collections.Counter(f"{e['proto']}/{e['conn']}/{e['cause']}" for e in self.fails)
        text = (f"{self.sent} requests in {self.seconds:.0f} s ({self.rate:.0f}/s), failed {len(self.fails)}"
                f", cut without notice {len(self.cuts)}, WebSocket events {len(self.sockets)} (echoed {self.n['ws_echo']}/{self.n['ws_sent']}, open min {self.ws_open})"
                f", resent after GOAWAY {self.resent}, announced closes {self.n['notice_close']}+{self.n['notice_goaway']}")
        if causes:
            text += " [" + ", ".join(f"{k} {v}" for k, v in causes.most_common(8)) + "]"
        return text


def line(verdict, what, text):
    print(f"{verdict:12} {what}: {text}")
    results[what] = verdict


def done(what):
    rows = [a for a in actions if a["what"] == what]
    return len(rows), sum(a["ok"] for a in rows)


results = {}
phases = {name: Phase(name) for name in windows}
if os.environ.get("SMOKE"):
    # Shows that the fixture and every observation work. It judges nothing: the counts are not the row's.
    kinds = {"1": ("route-add", "route-remove"), "2": ("rollout",), "3": ("certificate-served",),
             "4": ("restart", "stopped"), "5": ("replaced",), "6": ("killed",)}
    broken = [f"an action failed: {a}" for a in actions if not a["ok"]]
    for name, p in phases.items():
        print(f"smoke        phase {name}: {p.figures()}")
        for e in (p.fails + p.cuts + p.sockets)[:5]:
            print(f"smoke        phase {name}: {json.dumps(e)[:260]}")
        if not p.sent or not p.n["ws_echo"]:
            broken.append(f"phase {name}: no load seen")
    broken += [f"phase {n}: no {kind} seen" for n in wanted for kind in kinds[n] if not done(kind)[1]]
    for text in broken:
        print(f"smoke        BROKEN {text[:300]}")
    print(f"smoke        {mode}: {'broken' if broken else 'every observation found its field'}")
    sys.exit(1 if broken else 0)
quiet = phases.get("quiet")
if quiet:
    good = quiet.seconds >= 200 and not quiet.lost() and quiet.rate >= 0.95 * RATE and quiet.ws_open == SOCKETS
    line("PASS" if good else "NOT OBSERVED", "quiet", "nothing changed, the harness loses nothing. " + quiet.figures())


def sentence(name, what, complete, detail):
    if name not in wanted or name not in phases:
        line("NOT OBSERVED", what, "not run")
        return
    p = phases[name]
    text = f"{detail}; {p.figures()}"
    if p.lost():
        line("FAIL", what, text)
    elif not complete or p.rate < 0.9 * RATE or p.ws_open < SOCKETS:
        line("NOT OBSERVED", what, text)
    else:
        line("PASS", what, text)


added, removed = done("route-add"), done("route-remove")
sentence("1", "(1)", added[1] == 60 and removed[1] == 60, f"routes added {added[1]}/60, removed {removed[1]}/60")
rolled = done("rollout")
seen = len(phases["2"].stamps - {"0"}) if "2" in phases else 0
sentence("2", "(2)", rolled[1] == 10 and seen >= 10, f"rollouts ready {rolled[1]}/10, new versions seen by the load {seen}")
certs = done("certificate-served")
sentence("3", "(3)", certs[1] == 10, f"certificates uploaded and served {certs[1]}/10")
restarted, stopped = done("restart"), done("stopped")
sentence("4", "(4)", restarted[1] == 3 and stopped[1] == 1, f"restarts {restarted[1]}/3, stopped for 60 s {stopped[1]}/1")
replaced = done("replaced")
sentence("5", "(5)", replaced[1] >= 3 and replaced[1] == replaced[0], f"ingress replaced by another version {replaced[1]}/{replaced[0]}")

ran = [phases[n] for n in "12345" if n in wanted and n in phases]
if ran:
    everything = len(ran) == 5
    failed = sum(len(p.fails) for p in ran)
    crossed = sum(e["cause"] == "crossed" for p in ran for e in p.fails)
    broken = sum(len(p.refused_or_reset()) for p in ran)
    ws = sum(len(p.sockets) for p in ran)
    echo, sent = sum(p.n["ws_echo"] for p in ran), sum(p.n["ws_sent"] for p in ran)
    for what, bad, text in (
            ("(1)-(5) requests", failed, f"{failed} failed of {sum(p.sent for p in ran)}; {crossed} of them were sent into a kept connection as it closed"),
            ("(1)-(5) connections", broken, f"{broken} refused, reset or cut without notice"),
            ("(1)-(5) WebSockets", ws, f"{ws} cut or silent; {echo} of {sent} messages echoed")):
        line("FAIL" if bad else "PASS" if everything else "NOT OBSERVED", what, text)

if "6" in wanted and "6" in phases:
    p = phases["6"]
    kills = [a for a in actions if a["what"] == "killed"]
    # What had a connection to the process may die with it, if a kill fell between its opening and its end.
    # What never got a connection had nothing to lose with it.
    def survived_no_kill(e):
        if e["detail"].startswith("dial:"):
            return True
        opened, ended = e.get("connected", e["t"]), e["t"] + e["ms"]
        return not any(opened < k["t1"] + 100 and ended >= k["t0"] - 100 for k in kills)

    # A request that had to open a connection is on a new one, whichever kind of client sent it.
    def on_new(e):
        return e["conn"] == "new" or "connected" in e

    refused = [e for e in p.fails if e["cause"] in ("refused", "dial")]
    refused += [e for e in p.sockets if e["what"] == "connect" and "refused" in e["detail"]]
    late = [e for e in p.slow if on_new(e) and e["ms"] > 2000]
    new = [e for e in p.fails if on_new(e) and e not in refused and survived_no_kill(e)]
    hit = [e for e in p.fails if e not in refused and e not in new]
    text = (f"kills verified {sum(k['ok'] for k in kills)}/3, new connections refused {len(refused)}, answered after more than 2 s {len(late)}, "
            f"new ones that failed with no kill to blame {len(new)}, slowest answer on a new connection {p.max_new:.0f} ms; "
            f"lost with the killed process: {len(hit)} requests, {len(p.cuts)} kept connections, {len(p.sockets)} WebSocket events")
    if refused or late or new:
        line("FAIL", "(6)", text)
    elif sum(k["ok"] for k in kills) != 3 or p.rate < 0.8 * RATE:
        line("NOT OBSERVED", "(6)", text)
    else:
        line("PASS", "(6)", text)
else:
    line("NOT OBSERVED", "(6)", "not run")

for p in phases.values():
    for e in p.goaway_errors[:3]:
        print(f"note         GOAWAY with an error: {e['code']} {e['debug'][:100]}")
for name, p in phases.items():
    for e in (p.fails + p.cuts + p.sockets)[:6]:
        print(f"note         phase {name}: {json.dumps(e)[:300]}")

if mode == "control":
    failed = [s for s in ("(1)", "(3)", "(5)") if results.get(s) == "FAIL"]
    line("PASS" if failed else "FAIL", "negative control", f"1.2.5 failed {', '.join(failed) or 'none'} of (1), (3), (5)")
    sys.exit(0 if failed and results.get("quiet") == "PASS" else 1)
sys.exit(0 if results and all(v == "PASS" for v in results.values()) else 1)
