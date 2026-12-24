"""RES-302: the kill proof of check.py (led_when_killed) over the journals and kills of the run of seeds 0 to 19
kept in evidence/assets/RES-302. That run recorded no term, so the term is the newest one of the killed machine's
journal at the kill, and the kill is taken as done 0.5 s after it was sent. Also counts the kills after which another
controller started a higher term within 60 s. Run from the root of the clone: python3 -B replay_led.py"""
import datetime, gzip, json, re, sys
src = open("docs/testing/1.2.2-backlog/helpers/RES-302/check.py").read()
part = src[src.index('BECAME = "became'):src.index('def leading(seconds')] + src[src.index('def led_when_killed'):src.index('def machines():')]
ns = {"re": re, "datetime": datetime, "CONTROLLERS": ["m1", "m2", "m4"]}
A = "docs/testing/1.2.2-backlog/evidence/assets/RES-302"
lines = gzip.open(f"{A}/leader-lines.txt.gz", "rt").read().splitlines()
class R:
    def __init__(self, out): self.stdout = out
class S:
    def run(self, argv, **kw):
        m = argv[2].rsplit("-", 1)[1]
        return R("\n".join(x for x in lines if x.split()[1] == m))
class L:
    def container(self, m): return "x-" + m
ns.update(subprocess=S(), live=L())
exec(part, ns)
seeds = {}
for f in (f"{A}/counted/seeds.jsonl.gz", f"{A}/rerun/seeds.jsonl.gz"):
    for x in gzip.open(f, "rt"):
        r = json.loads(x); seeds[r["plan"]["seed"]] = r
n = 0; bad = []; later = {}; rows = lambda m: ns["leader_lines"](m)
for s, r in sorted(seeds.items()):
    for f in r["faults"]:
        if f["kind"] != "kill": continue
        f = dict(f, term=ns["term_of"](ns["leader_lines"](f["machine"]), until=f["t"]), killed_by=f["t"] + 0.5)
        ok, why = ns["led_when_killed"](f)
        n += 1
        if not ok: bad.append((s, f["machine"], why))
        later[s, f["machine"]] = any(ns["term_of"](rows(m), after=f["t"], until=f["t"] + 60) > f["term"]
                                     for m in ("m1", "m2", "m4") if m != f["machine"])
        print(f"seed {s:2d} killed {f['machine']} term {f['term']}: led {ok}, another controller then led a higher term {later[s, f['machine']]}")
rest = [k for k in later if k[0] not in (7, 14)]
print(f"{n} kills, {n - len(bad)} led; not: {bad}")
print(f"seeds other than 7 and 14: {len(rest)} kills, {sum(k[0] not in [b[0] for b in bad] for k in rest)} led, "
      f"{sum(later[k] for k in rest)} followed by a higher term on another controller")
