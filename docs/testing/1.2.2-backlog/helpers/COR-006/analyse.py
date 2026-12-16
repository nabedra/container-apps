#!/usr/bin/env python3
"""COR-006: read what a run left (sink.jsonl, drop-log.tsv, timeline.tsv, recv.jsonl) and report against the criteria.

    analyse.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src for the signature check; the secret is read from the WORK dir)

Prints, and writes to OUT_DIR/analysis.txt:
  - the sink log request by request, each with: the machine (from the source address), seconds after the start or join
    event of that machine that precedes it, the class (token request, GET under /latest/meta-data/ or /latest/dynamic/,
    other), and whether an Authorization header was carried;
  - the verdict lines of the sink check: the requests of each class that the criteria allow, the ones they do not name,
    the ones outside every 60 s window, and the ones with an Authorization header;
  - the drop log by source cgroup and destination, the packets of the positive tests set apart;
  - the webhook deliveries that the receiver got and whether each signature verifies.
It reports; the reading of the requests the criteria do not name is for the reader.
"""
import collections
import datetime
import json
import os
import sys

OUT = os.path.abspath(sys.argv[1])
WORK = os.environ.get("LIVE_WORK") or os.path.expanduser("~/nca123/live-" + os.environ.get("LIVE_PREFIX", "nca-bl-cor006"))
SUB = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.254")
WINDOW = 60.0
TEST_DST = "203.0.113.7:9999"
lines = []


def say(s=""):
    print(s)
    lines.append(s)


def ts(s):
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=datetime.timezone.utc).timestamp()


def machine_of(ip):
    return "m" + ip.rsplit(".", 1)[1][1:] if ip.startswith(SUB + ".1") and len(ip.rsplit(".", 1)[1]) == 2 else ip


# ---- timeline: the events after which a metadata read is expected, per machine
events = collections.defaultdict(list)  # machine -> [(begin, end, kind)]
marks = {}
begins = {}
for line in open(os.path.join(OUT, "timeline.tsv")):
    t, who, what = line.rstrip("\n").split("\t")
    if who == "-":
        marks[what] = ts(t)
        continue
    kind, _, phase = what.rpartition("-")
    if phase == "begin":
        begins[(who, kind)] = ts(t)
    elif (who, kind) in begins:
        events[who].append((begins.pop((who, kind)), ts(t), kind))
    elif events[who] and events[who][-1][2] == kind:
        b, _, k = events[who][-1]
        events[who][-1] = (b, ts(t), k)
for m in events:
    events[m].sort()

say("# Start, join and restart events per machine (UTC seconds since the first daemon start)")
t_first = min(b for v in events.values() for b, _, _ in v)
for m in sorted(events):
    for b, e, kind in events[m]:
        say(f"{m}\t{kind}\tbegin +{b - t_first:7.1f}\tend +{e - t_first:7.1f}\t({e - b:.1f} s)")
t_end = marks.get("run-end", t_first)
say(f"run: {t_end - t_first:.1f} s from the first daemon start to the end")

# ---- the sink
say()
say("# Sink log (404 sink behind 169.254.169.254:80), request by request")
own = []
rows = []
for line in open(os.path.join(OUT, "sink.jsonl")):
    r = json.loads(line)
    hdr = {k.lower(): v for k, v in r["headers"]}
    if "x-cor006-own-check" in hdr:
        own.append(r)
        continue
    rows.append((ts(r["t"]), r, hdr))
rows.sort(key=lambda x: x[0])


def classify(r):
    m, p = r["method"], r["target"]
    if m == "PUT" and p == "/latest/api/token":
        return "token"
    if m == "GET" and (p.startswith("/latest/meta-data/") or p.startswith("/latest/dynamic/")):
        return "meta-data"
    return "other"


per = collections.defaultdict(lambda: collections.Counter())
outside = []
auth = []
other = []
for t, r, hdr in rows:
    m = machine_of(r["src"])
    cls = classify(r)
    # the latest begin of a start or join event of this machine at or before the request
    prior = [(b, e, k) for b, e, k in events.get(m, []) if b <= t + 0.05 and k in ("install", "join", "restart", "init")]
    if prior:
        b, e, k = prior[-1]
        after_begin = t - b
        inside = t <= e + WINDOW
        tag = f"{k} +{after_begin:6.1f}s"
    else:
        inside, tag = False, "no event before"
    per[m][cls] += 1
    if not inside:
        outside.append((m, r["method"], r["target"], tag, round(t - t_first, 1)))
    if "authorization" in hdr:
        auth.append((m, r["method"], r["target"]))
    if cls == "other":
        other.append((m, r["method"], r["target"]))
    extra = [k for k in hdr if k in ("authorization", "metadata", "metadata-flavor", "x-aws-ec2-metadata-token", "x-aws-ec2-metadata-token-ttl-seconds")]
    say(f"{r['t']}\t{m}\t{r['method']}\t{r['target']}\t{cls}\t{tag}\t{'IN' if inside else 'OUT'}\theaders: {sorted(hdr)}")
say()
say(f"requests of our own to the sink (excluded above): {len(own)}: " + "; ".join(f"{r['t']} {machine_of(r['src'])} {r['method']} {r['target']}" for r in own))
say()
say("# Sink summary per machine (count by class)")
for m in sorted(per):
    say(f"{m}: " + ", ".join(f"{k} {v}" for k, v in sorted(per[m].items())))
say(f"requests that carry an Authorization header: {len(auth)} {auth}")
say(f"requests outside every {WINDOW:.0f} s window after a start, init, join or restart of their machine: {len(outside)} {outside}")
say(f"requests that are neither the token request nor a GET under /latest/meta-data/ or /latest/dynamic/: {len(other)}")
for k, v in collections.Counter((m, mt, p) for m, mt, p in other).items():
    say(f"  {k}: {v}")

# ---- the drop log
say()
say("# Drop log (per machine's own network namespace; prefix = the rule that logged, cg = source cgroup)")
drops = [l.rstrip("\n").split("\t") for l in open(os.path.join(OUT, "drop-log.tsv"))]
by = collections.Counter()
tests = []
for when, m, prefix, uid, proto, src, dst, flags in drops:
    key = prefix.replace("COR006 DROP ", "").strip()
    if dst == TEST_DST:
        tests.append((when, m, key, src, dst, flags))
        continue
    by[(m, key, dst.rsplit(":", 1)[0] if proto in ("tcp", "udp") else dst)] += 1
say(f"packets logged and dropped, not counting the positive tests to {TEST_DST}: {sum(by.values())}")
for k, v in sorted(by.items()):
    say(f"  {k}: {v}")
nca_drops = sum(v for (m, key, d), v in by.items() if "nca.service" in key)
say(f"packets from the nca.service cgroup in the drop log, outside the positive tests: {nca_drops}")
say(f"positive tests (packets to {TEST_DST}): {len(tests)}")
for t in tests:
    say("  " + "\t".join(t))

# ---- the webhook receiver
say()
say("# Webhook receiver (a container on the subnet)")
try:
    from nabedra_container_apps import webhook as wh
    secret = open(os.path.join(WORK, "signals", "hook_secret")).read().strip()
except Exception as e:  # noqa: BLE001
    wh = None
    say(f"signature check unavailable: {e}")
good = bad = 0
types = collections.Counter()
for line in open(os.path.join(OUT, "recv.jsonl")):
    r = json.loads(line)
    if r["target"] == "/own-check":
        continue
    hdr = {k: v for k, v in r["headers"]}
    if wh:
        try:
            ev = wh.verify(r["body"].encode(), hdr, secret=secret, max_skew="1h")
            good += 1
            types[ev.type] += 1
        except Exception as e:  # noqa: BLE001
            bad += 1
            say(f"  signature did not verify: {type(e).__name__}: {e} ({r['target']})")
say(f"deliveries received with a valid X-NCA-Signature: {good}; invalid: {bad}; by event type: {dict(types)}")

say()
say("# Checks, as numbers")
say(f"sink, windows and headers: requests outside the 60 s windows {len(outside)} (must be 0); with an Authorization header {len(auth)} (must be 0): "
    + ("holds" if not outside and not auth else "FAILS"))
say(f"sink, literal list (only the token request and GETs under /latest/meta-data/ or /latest/dynamic/): requests of another kind {len(other)} (must be 0): "
    + ("holds" if not other else "does not hold; the other kinds are the GCP, Azure and Hetzner reads listed above"))
say(f"drop log: packets from the nca.service cgroup {nca_drops} (must be 0): " + ("holds" if nca_drops == 0 else "FAILS"))
say(f"webhook signatures: valid {good}, invalid {bad}")

open(os.path.join(OUT, "analysis.txt"), "w").write("\n".join(lines) + "\n")
