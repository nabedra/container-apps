#!/usr/bin/env python3
"""The numbers of one run of VTLS-002 that judged.txt does not print.  numbers.py RUN

RUN is the run's folder (out/product of the results): handshakes.jsonl.gz, actions.jsonl, authority.jsonl.
"""
import collections, gzip, json, sys

D = sys.argv[1]
hs = [json.loads(l) for l in gzip.open(D + "/handshakes.jsonl.gz", "rt") if l.endswith("\n")]
acts = [json.loads(l) for l in open(D + "/actions.jsonl")]
auth = [json.loads(l) for l in open(D + "/authority.jsonl")]
A = {a["action"]: a for a in acts}
start, served, end = A["start"]["t"], A["all_serving"]["t"], A["end"]["t"]
off, on, back = A["off_begin"]["t"], A["on_begin"]["t"], A["daemon_back"]["t"]
kind = lambda h: h.get("error", "?").split(", ")[0][:48]
failed = [h for h in hs if not h["ok"]]
print("handshakes: %d, of them not successful: %d" % (len(hs), len(failed)))
for name, chosen in (("before every machine served", [h for h in failed if h["done"] < served]),
                     ("on m3 while it was off", [h for h in failed if off <= h["done"] <= back]),
                     ("at any other time", [h for h in failed if h["done"] >= served and not off <= h["done"] <= back])):
    print("  %s: %d %s" % (name, len(chosen), dict(collections.Counter(map(kind, chosen)))))
print("m3 was off for %.0f s; started %.2f s before nca was active; its last failure ended %.2f s before that" %
      (back - off, back - on, back - max(h["done"] for h in failed if h["machine"] == "m3" and off <= h["done"] < back + 60)))
certs = [x for x in auth if x["op"] == "cert" and x["t"] <= end]
for d in A["start"]["domains"]:
    seen = {}
    for h in hs:
        if h["domain"] == d and "serial" in h:
            seen.setdefault(h["serial"], h)
    s = sorted(seen.values(), key=lambda h: h["t"])
    print("%s: %d certificates of %s s shown; each successor first shown before the old end by: %s s" %
          (d, len(s), "/".join(str(x) for x in sorted({h["not_after"] - h["not_before"] for h in s})),
           ", ".join(str(round(old["not_after"] - new["t"])) for old, new in zip(s, s[1:]))))
    mine = [c for c in certs if d in c["domains"]]
    for o in [x for x in auth if x["op"] == "order" and d in x["domains"] and x["t"] <= end]:
        before = [c for c in mine if c["t"] < o["t"]]
        if not before:
            continue
        c = before[-1]
        life = c["not_after"] - c["not_before"]
        share = lambda t: 100 * (t - c["not_before"]) / life
        w = [x for x in auth if x["op"] == "ari" and x["certid"] == c["certid"] and x["t"] < o["t"]]
        print("  order at +%4.0f s, %2.0f%% of the life, %s, replaces %s, answered %s%s" %
              (o["t"] - start, share(o["t"]),
               "window %.0f-%.0f%%" % (share(w[-1]["start"]), share(w[-1]["end"])) if w else "no window",
               "right" if o["replaces"] == c["certid"] else (o["replaces"] or "nothing"), o["status"],
               " " + o["problem"].rsplit(":", 1)[1] if o.get("problem") else ""))
kill = A["leader_killed"]
print("the killed renewal, in seconds after its order:")
steps = [(x["t"], x["op"] + (" %s" % x["status"] if "status" in x else "")) for x in auth
         if x["op"] != "request" and kill["ordered"] <= x["t"] <= kill["ordered"] + 8 and
         (x.get("order") == kill["order"] or (x["op"] == "cert" and x["domains"] == kill["domains"]))]
steps.append((kill["t"], "kill -9 of the leader, " + kill["machine"]))
for t, what in sorted(steps):
    print("  +%.2f %s" % (t - kill["ordered"], what))
