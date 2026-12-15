#!/usr/bin/env python3
"""RES-007, judging step: reads what collect.py wrote (raw.json, base/before/mid/after/final dumps, poll logs).

Usage: analyze.py OUT_DIR [--short]      exit 1 when a required check fails.

Time zero of each removal is the committed event's timestamp (``app.updated`` of rb for the Connection,
``app.deleted`` of ra for the app), which is the commit itself, not the moment the call returned; both are printed.
The pollers sample every machine once per second on the laptop's clock, so an item's "first second gone" is the time
of the first sample in which it is absent and stays absent in every later sample.
"""
import json
import os
import re
import sys
from collections import defaultdict

OUT = sys.argv[1]
SHORT = "--short" in sys.argv
MACHINES = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
DOMAIN = "res007.test"
BOUND_FAST = 5.0     # DNS, route and firewall items, seconds after the removal's commit
BOUND_OVERLAY = 90.0  # overlay items, seconds after the app's removal
RAW = json.load(open(os.path.join(OUT, "raw.json")))
RESULTS = []  # (required, name, ok, detail)


def check(name, ok, detail="", required=True):
    RESULTS.append((required, name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}{'' if required else ' (info)'}  {name}" + (f"\n        {detail}" if detail else ""))


def say(text=""):
    print(text)


# ── parsing ─────────────────────────────────────────────────────────────────────────────────────
def parse(path):
    """A dump or a poll log -> list of samples; a sample is {name: [(t, head, text)]}, 'seq' and 't' too."""
    samples, cur, sec = [], None, None
    for line in open(path, errors="replace").read().splitlines():
        if line.startswith("@@"):
            parts = line[2:].split(" ")
            name = parts[0]
            if name == "SAMPLE":
                cur = {"seq": int(parts[1]), "t": float(parts[2]), "sec": defaultdict(list)}
                samples.append(cur)
                sec = None
                continue
            if cur is None:  # a dump has no SAMPLE line
                cur = {"seq": 0, "t": 0.0, "sec": defaultdict(list)}
                samples.append(cur)
            if name == "STDERR":
                sec = None
                continue
            try:
                t = float(parts[1]) if len(parts) > 1 else None
            except ValueError:
                t = None
            sec = [t, parts[2:], []]
            cur["sec"][name].append(sec)
        elif sec is not None:
            sec[2].append(line)
    for s in samples:
        s["t"] = s["t"] or min((x[0] for v in s["sec"].values() for x in v if x[0]), default=0.0)
    return samples


def text_of(sample, name, i=0):
    items = sample["sec"].get(name)
    if not items or i >= len(items):
        return None
    return "\n".join(items[i][2]).strip("\n")


def time_of(sample, name, i=0):
    items = sample["sec"].get(name)
    return items[i][0] if items and i < len(items) else None


def skip_name(b, i):
    while True:
        n = b[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += 1 + n


def parse_dns(hexstr):
    """(rcode, [addresses]) of a raw answer, or None when there was none."""
    if not hexstr or hexstr in ("NOANSWER", "NOSOCKET", "ERR"):
        return None
    b = bytes.fromhex(hexstr)
    rcode = b[3] & 15
    qd, an = int.from_bytes(b[4:6], "big"), int.from_bytes(b[6:8], "big")
    i = 12
    for _ in range(qd):
        i = skip_name(b, i) + 4
    addrs = []
    for _ in range(an):
        i = skip_name(b, i)
        typ = int.from_bytes(b[i:i + 2], "big")
        rdlen = int.from_bytes(b[i + 8:i + 10], "big")
        if typ == 1 and rdlen == 4:
            addrs.append(".".join(str(x) for x in b[i + 10:i + 14]))
        i += 10 + rdlen
    return rcode, sorted(addrs)


def dns_of(sample, name):
    for t, head, _ in sample["sec"].get("DNS", []):
        if head and head[0] == name:
            return t, parse_dns(head[1] if len(head) > 1 else "")
    return None, None


def strip_counters(text):
    text = re.sub(r"counter packets \d+ bytes \d+ ?", "", text)
    return re.sub(r" timeout [0-9a-z.]+ expires [0-9a-z.]+", "", text)


def token_re(addr):
    return re.compile(r"(?<![\d.])" + re.escape(addr) + r"(?![\d.]|/)")


# ── facts of the run ────────────────────────────────────────────────────────────────────────────
ev = RAW["events"]
T = RAW["timeline"]


def event(typ, app):
    for e in ev:
        if e.get("type") == typ and e.get("app_id") == app or (e.get("type") == typ and e.get("data", {}).get("app_id") == app):
            yield e


conn_call = RAW["calls"]["connection_removal"]
c1_ev = [e for e in event("app.updated", "rb") if e["recv"] >= conn_call["t_call"] - 0.5][0]
c2_ev = list(event("app.deleted", "ra"))[0]
C1, C2 = c1_ev["timestamp"], c2_ev["timestamp"]
C1_RET, C2_RET = conn_call["t_return"], RAW["calls"]["app_removal"]["t_return"]
pods_before = RAW["pods_before"]
RA_ADDR = sorted(a for p in pods_before["ra"] for a in p["addresses"])
RB_ADDR = sorted(a for p in pods_before["rb"] for a in p["addresses"])
POD_MACHINE = {p["id"]: f"m{int(p['machine_id'])}" for app in pods_before.values() for p in app}
RA_MACHINES = sorted(f"m{int(p['machine_id'])}" for p in pods_before["ra"])
RB_MACHINE = f"m{int(pods_before['rb'][0]['machine_id'])}"

say("RES-007 analysis")
say(f"commit of the Connection's removal: event app.updated(rb) id {c1_ev['id']} revision {c1_ev['data'].get('revision')} at {C1:.3f}; "
    f"the deploy call returned revision {conn_call['revision']} at {C1_RET:.3f} (+{C1_RET - C1:.3f} s). Time zero = the event.")
say(f"commit of the app's removal: event app.deleted(ra) id {c2_ev['id']} revision {c2_ev['data'].get('revision')} at {C2:.3f}; "
    f"the remove call returned (no revision in its answer) at {C2_RET:.3f} (+{C2_RET - C2:.3f} s). Time zero = the event.")
say(f"ra pods: {[(p['id'], POD_MACHINE[p['id']], p['addresses']) for p in pods_before['ra']]}")
say(f"rb pod: {[(p['id'], POD_MACHINE[p['id']], p['addresses']) for p in pods_before['rb']]}")
say(f"loadavg at start / call of the Connection's removal / call of the app's removal / end: "
    f"{RAW['loadavg']['start']} | {RAW['loadavg']['connection_removal_call']} | {RAW['loadavg']['app_removal_call']} | {RAW['loadavg']['end']}")
say()

# ── precondition ────────────────────────────────────────────────────────────────────────────────
say("== Precondition")
ra_ok = [p for p in pods_before["ra"] if p["state"] == "ready" and p["ready"]]
ra_machines = [POD_MACHINE[p["id"]] for p in ra_ok]
check("ra has scale 3, 3 ready pods, one per machine", len(ra_ok) == 3 and len(set(ra_machines)) == 3, f"pods {[(p['id'], POD_MACHINE[p['id']]) for p in ra_ok]}")
check("rb has 1 ready pod, on the one machine ra does not use",
      len(pods_before["rb"]) == 1 and pods_before["rb"][0]["ready"] and RB_MACHINE not in ra_machines,
      f"rb {pods_before['rb'][0]['id']} on {RB_MACHINE}; ra on {sorted(ra_machines)}")
check("ra's source list (apps.sources) holds rb: the Connection is rb connects_to ra",
      any(s.get("app_id") == "rb" or s.get("source") == "rb" or "rb" in json.dumps(s) for s in RAW["sources_of_ra"]), json.dumps(RAW["sources_of_ra"])[:300])
check("rb's declaration held connects_to ['ra'] before and none after the Connection's removal",
      RAW["rb_spec_before"].get("connects_to") == ["ra"] and not RAW["rb_spec_mid"].get("connects_to"),
      f"before {RAW['rb_spec_before'].get('connects_to')}, after {RAW['rb_spec_mid'].get('connects_to')}")
check("the route answers 200 on both ingress machines before the removals",
      all(r["status"] == 200 and r["body"] == "ok" for r in RAW["route_before"]), json.dumps([(r["ingress"], r["status"], r["body"]) for r in RAW["route_before"]]))
tests = {t["label"]: t for t in RAW["connection_tests"]}
check("rb reaches ra by name before the removal (wget ra.internal:8080 -> ok)", tests["before"]["rc"] == 0 and tests["before"]["stdout"] == "ok", json.dumps(tests["before"]))
check("rb's pod after the Connection's removal: same pod, not replaced (requires_rollout false)",
      [p["id"] for p in RAW["pods_before"]["rb"]] == [p["id"] for p in RAW["pods_mid"]["rb"]] and
      [p["id"] for p in RAW["pods_before"]["ra"]] == [p["id"] for p in RAW["pods_mid"]["ra"]] and
      all(c[3] is False for c in conn_call["changes"]),
      f"rb {[p['id'] for p in RAW['pods_before']['rb']]} -> {[p['id'] for p in RAW['pods_mid']['rb']]}; ra {[p['id'] for p in RAW['pods_before']['ra']]} -> {[p['id'] for p in RAW['pods_mid']['ra']]}; changes {conn_call['changes']}")
pod_stop = [e for e in ev if e.get("type") == "pod.stopped" and e.get("app_id") == "ra"]
check("ra's pods exit on SIGTERM: all 3 reported stopped well inside the 30 s stop grace",
      len(pod_stop) == 3 and all(e["timestamp"] - C2 < 10 for e in pod_stop), f"stopped {[round(e['timestamp'] - C2, 2) for e in pod_stop]} s after the commit")

# ── parse every dump and log ───────────────────────────────────────────────────────────────────
PHASES = ["base", "before", "mid", "after", "final"]
DUMP = {ph: {m: parse(os.path.join(OUT, ph, f"{m}.txt"))[0] for m in MACHINES} for ph in PHASES}
NET = {m: parse(os.path.join(OUT, "poll", f"{m}.net.log")) for m in MACHINES}
PS = {m: parse(os.path.join(OUT, "poll", f"{m}.ps.log")) for m in MACHINES}

# pod MACs and veth devices on each machine, from the "before" dump
ra_mac, rb_mac = {}, {}
for m in MACHINES:
    for line in (text_of(DUMP["before"][m], "PODNET") or "").splitlines():
        f = line.split()
        if len(f) >= 4 and f[1].startswith(("ra/", "rb/")):
            (ra_mac if f[1].startswith("ra/") else rb_mac)[m] = f[2]


def veth_of(m, mac):
    for line in (text_of(DUMP["before"][m], "FDB") or "").splitlines():
        if line.startswith(mac) and "master nca0" in line and "permanent" not in line:
            return line.split()[2]
    return None


RA_VETH = {m: veth_of(m, mac) for m, mac in ra_mac.items()}
RB_VETH = {m: veth_of(m, mac) for m, mac in rb_mac.items()}
say(f"ra pod MACs {ra_mac} veth {RA_VETH}; rb pod MAC {rb_mac} veth {RB_VETH}")


# ── the items ───────────────────────────────────────────────────────────────────────────────────
def present_items(sample, m):
    """Every item the record lists, as {item key: bool present} for one poll sample of machine m, plus the
    time of the section it came from. Keys are tuples."""
    items = {}
    for name in ["ra.internal", "0.ra.internal", "1.ra.internal", "2.ra.internal"]:
        t, ans = dns_of(sample, name)
        items[("dns", name)] = (t, None if ans is None else bool(ans[1]))
    cfg = text_of(sample, "PROXY")
    items[("proxy", DOMAIN)] = (time_of(sample, "PROXY"), None if cfg in (None, "NOPROXY") else DOMAIN in cfg)
    nft = strip_counters(text_of(sample, "NFT") or "")
    lines = nft.splitlines()
    t_nft = time_of(sample, "NFT")
    conn = [l for l in lines if any(token_re(b).search(l) for b in RB_ADDR) and any(token_re(a).search(l) for a in RA_ADDR)]
    items[("fw_connection", "rules naming rb and ra")] = (t_nft, bool(conn))
    for a in RA_ADDR:
        items[("fw_address", a)] = (t_nft, any(token_re(a).search(l) for l in lines))
    wg = {l.split("\t")[0] + " " + l.split("\t")[1] for l in (text_of(sample, "WG") or "").splitlines() if "\t" in l}
    for w in sorted(GROUP_A["wg"].get(m, [])):
        items[("overlay_peer", w)] = (time_of(sample, "WG"), w in wg)
    routes = {strip_route(l) for l in (text_of(sample, "ROUTE") or "").splitlines() if l.strip()}
    for r in sorted(GROUP_A["route"].get(m, [])):
        items[("overlay_route", r)] = (time_of(sample, "ROUTE"), r in routes)
    permitted = set(permitted_of(nft))
    for p in sorted(GROUP_A["permitted"].get(m, [])):
        items[("overlay_permitted", p)] = (t_nft, p in permitted)
    neigh = {strip_neigh(l) for l in (text_of(sample, "NEIGH") or "").splitlines() if l.strip()}
    for n in sorted(GROUP_A["neigh"].get(m, [])):
        items[("neighbour", n)] = (time_of(sample, "NEIGH"), n in neigh)
    fdb = {l.strip() for l in (text_of(sample, "FDB") or "").splitlines() if l.strip()}
    for fd in sorted(GROUP_A["fdb"].get(m, [])):
        items[("forwarding", fd)] = (time_of(sample, "FDB"), fd in fdb)
    return items


def strip_route(line):
    return re.sub(r"\s+linkdown", "", line).strip()


def strip_neigh(line):
    f = line.split()
    return " ".join(f[:-1]) if f and f[-1] in ("REACHABLE", "STALE", "DELAY", "PROBE", "FAILED", "INCOMPLETE", "PERMANENT", "NOARP") else line.strip()


def permitted_of(nft_text):
    m = re.search(r"table inet nca_overlay_auth \{.*?elements = \{(.*?)\}", nft_text, re.S)
    return re.findall(r"\d+\.\d+\.\d+\.\d+/\d+", m.group(1)) if m else []


def fdb_set(sample):
    return {l.strip() for l in (text_of(sample, "FDB") or "").splitlines() if l.strip()}


# Overlay entries "only for ra's endpoints": what the "before" dump holds and the "base" dump (before the first deploy)
# did not, minus what is rb's own pod on its own machine. Computed from the dumps, then followed in the poll.
GROUP_A = {k: defaultdict(set) for k in ("wg", "route", "permitted", "neigh", "fdb")}
GROUP_B = {k: defaultdict(set) for k in ("wg", "route", "permitted", "neigh", "fdb")}
RB_ONLY = defaultdict(list)
for m in MACHINES:
    b, a = DUMP["base"][m], DUMP["before"][m]
    wg = lambda s: {l.split("\t")[0] + " " + l.split("\t")[1] for l in (text_of(s, "WG") or "").splitlines() if "\t" in l}
    rt = lambda s: {strip_route(l) for l in (text_of(s, "ROUTE") or "").splitlines() if l.strip()}
    pm = lambda s: set(permitted_of(strip_counters(text_of(s, "NFT") or "")))
    ng = lambda s: {strip_neigh(l) for l in (text_of(s, "NEIGH") or "").splitlines() if l.strip()}
    GROUP_A["wg"][m] = wg(a) - wg(b)
    GROUP_A["route"][m] = rt(a) - rt(b)
    GROUP_A["permitted"][m] = pm(a) - pm(b)
    # neighbours and forwarding entries on the pod bridge belong to a pod
    new_neigh = {n for n in ng(a) - ng(b) if " dev nca0 " in n}
    new_fdb = {f for f in fdb_set(a) - fdb_set(b) if " dev veth" in f}
    GROUP_A["neigh"][m] = {n for n in new_neigh if not any(token_re(x).search(n) for x in RB_ADDR)}
    GROUP_A["fdb"][m] = {f for f in new_fdb if RA_VETH.get(m) and f" dev {RA_VETH[m]} " in f}
    RB_ONLY["neigh"] += [(m, n) for n in new_neigh if any(token_re(x).search(n) for x in RB_ADDR)]
    RB_ONLY["fdb"] += [(m, f) for f in new_fdb if RB_VETH.get(m) and f" dev {RB_VETH[m]} " in f]
    GROUP_B["route"][m] = rt(b) & rt(a)

# ── the snapshot before: every item on every machine that has it ────────────────────────────────
say()
say("== Snapshot before (dump 'before', taken between the pollers' start and the Connection's removal)")
for m in MACHINES:
    d = DUMP["before"][m]
    t_dns = {n: dns_of(d, n)[1] for n in ["ra.internal", "0.ra.internal", "1.ra.internal", "2.ra.internal", "rb.internal"]}
    nft = strip_counters(text_of(d, "NFT") or "")
    rules = [l.strip() for l in nft.splitlines() if any(token_re(a).search(l) for a in RA_ADDR)]
    cfg = text_of(d, "PROXY")
    say(f"-- {m} (pods: {'ra' if m in ra_machines else ''}{'rb' if m == RB_MACHINE else ''})")
    for n, ans in t_dns.items():
        say(f"   DNS {n}: {'no answer' if ans is None else 'rcode %d, addresses %s' % ans}")
    say(f"   proxy: {'no proxy on this machine' if cfg in (None, 'NOPROXY') else 'admin config holds ' + DOMAIN + ': ' + str(DOMAIN in cfg)}; HTTP through it: {(DUMP['before'][m]['sec'].get('HTTP') or [[0, ['?']]])[0][1]}")
    say(f"   nft rules naming ra's addresses: {len(rules)}")
    for r in rules:
        say(f"      {r}")
    for k in ("wg", "route", "permitted", "neigh", "fdb"):
        say(f"   overlay-only-for-ra [{k}] ({len(GROUP_A[k][m])}): " + "; ".join(sorted(GROUP_A[k][m])))
say("-- rb's own pod entries (not ra's, left out of the overlay bound): " + "; ".join(f"{m}: {x}" for k in RB_ONLY for m, x in RB_ONLY[k]))
say("-- belong to the machine (present in base and before, never removed by an app): own pod-block route "
    + "; ".join(f"{m}: {sorted(GROUP_B['route'][m])}" for m in MACHINES))

# ── per-item first second gone ──────────────────────────────────────────────────────────────────
say()
say("== Poll: first sample (1 s cadence) in which each item is gone and stays gone")


def series(m, key):
    """[(t, present)] over the poll samples; present is None when the sample could not tell."""
    out = []
    for s in NET[m]:
        if "END" not in s["sec"]:
            continue
        t, v = present_items(s, m).get(key, (None, None))
        if t is not None:
            out.append((t, v))
    return out


def first_gone(ser):
    """Time of the first sample after which every sample (with an answer) says absent; None if never."""
    gone = None
    for t, v in ser:
        if v is False:
            gone = gone if gone is not None else t
        elif v is True:
            gone = None
    return gone


def last_present(ser):
    return max((t for t, v in ser if v), default=None)


def first_seen(ser):
    return min((t for t, v in ser if v), default=None)


ROWS = []  # (kind, machine, item, present at before, last present t, first gone t)


def measure(kind, m, key, ref):
    ser = series(m, key)
    g = first_gone(ser)
    lp = last_present(ser)
    pre = [v for t, v in ser if t < C1 - 1]
    ROWS.append({"kind": kind, "machine": m, "item": key[1], "present_before_any_removal": bool(pre) and all(v is True for v in pre[-3:]),
                 "last_present_s_after_C1": None if lp is None else round(lp - C1, 2), "last_present_s_after_C2": None if lp is None else round(lp - C2, 2),
                 "gone_s_after_C1": None if g is None else round(g - C1, 2), "gone_s_after_C2": None if g is None else round(g - C2, 2),
                 "samples": len(ser)})
    return ROWS[-1]


# DNS and route: the app's removal
for m in MACHINES:
    for n in ["ra.internal", "0.ra.internal", "1.ra.internal", "2.ra.internal"]:
        measure("dns", m, ("dns", n), C2)
for m in INGRESS:
    measure("proxy", m, ("proxy", DOMAIN), C2)
for m in MACHINES:
    measure("fw_connection", m, ("fw_connection", "rules naming rb and ra"), C1)
    for a in RA_ADDR:
        measure("fw_address", m, ("fw_address", a), C2)
for m in MACHINES:
    for k, kind in (("wg", "overlay_peer"), ("route", "overlay_route"), ("permitted", "overlay_permitted"), ("neigh", "neighbour"), ("fdb", "forwarding")):
        for it in sorted(GROUP_A[k][m]):
            measure(kind, m, (kind, it), C2)

hdr = f"{'kind':18} {'mach':4} {'present before':14} {'last present +C1':>16} {'last present +C2':>16} {'gone +C1':>9} {'gone +C2':>9}  item"
say(hdr)
for r in ROWS:
    say(f"{r['kind']:18} {r['machine']:4} {str(r['present_before_any_removal']):14} {str(r['last_present_s_after_C1']):>16} {str(r['last_present_s_after_C2']):>16} "
        f"{str(r['gone_s_after_C1']):>9} {str(r['gone_s_after_C2']):>9}  {r['item'][:90]}")

# HTTP code through the proxy, per second around the app's removal, ingress machines
say()
say("== The route's answer through each ingress proxy around the app's removal (HTTP status of Host: res007.test, 1 per second)")
HTTP_ROWS = {}
for m in INGRESS:
    rows = []
    for s in NET[m]:
        for t, head, _ in s["sec"].get("HTTP", []):
            rows.append((t, head[0] if head else "?"))
    HTTP_ROWS[m] = rows
    say(f"{m}: " + " ".join(f"{t - C2:+.1f}:{c}" for t, c in rows if C2 - 3 <= t <= C2 + 8))

# containers
say()
say("== ra's containers (docker ps -a on each machine, once per second)")
CONT = {}
for m in MACHINES:
    ser = []
    for s in PS[m]:
        if "END" not in s["sec"]:
            continue
        rows = [l.split() for l in (text_of(s, "PS") or "").splitlines() if l.strip()]
        ser.append((time_of(s, "PS"), [r for r in rows if len(r) >= 3 and r[2].startswith("ra/")]))
    gone = next((t for t, rows in ser if t > C2 and not rows), None)
    states = sorted({(r[1]) for t, rows in ser if C2 <= t <= C2 + 5 for r in rows})
    CONT[m] = None if gone is None else round(gone - C2, 2)
    say(f"{m}: ra containers {'none' if not any(rows for t, rows in ser) else 'present'} at some sample; states seen in the first 5 s after the commit {states}; "
        f"first sample without any: {CONT[m]} s after the commit")

# ── verdict on the items ───────────────────────────────────────────────────────────────────────
say()
say("== Checks")


def rows_of(kind, **kw):
    return [r for r in ROWS if r["kind"] == kind and all(r[k] == v for k, v in kw.items())]


# connection removal
fw1 = rows_of("fw_connection")
check("Connection removal: the rule naming the Connection (rb -> ra) was on a machine before, and is gone on every machine within 5 s of the commit",
      any(r["present_before_any_removal"] for r in fw1) and all(r["gone_s_after_C1"] is not None and r["gone_s_after_C1"] <= BOUND_FAST for r in fw1),
      "; ".join(f"{r['machine']}: present before={r['present_before_any_removal']}, last present +{r['last_present_s_after_C1']} s, gone +{r['gone_s_after_C1']} s" for r in fw1))
t_ref = tests.get("after_removal")
check("Connection removal: rb can no longer reach ra by name (informational: the name is not resolved on rb's machine)",
      t_ref is not None and t_ref["rc"] != 0, json.dumps(t_ref), required=False)
t_ip = tests.get("after_removal_by_address")
if t_ip:
    check("Connection removal: rb connecting to a ra pod address no longer succeeds (wget exit status not 0; a timeout, not a reset, was seen)",
          t_ip["rc"] != 0, json.dumps(t_ip), required=False)

# app removal
dn = rows_of("dns")
check("App removal: ra.internal and the slot names present before on a machine answer no address within 5 s of the commit, on every machine",
      all(r["gone_s_after_C2"] is not None and r["gone_s_after_C2"] <= BOUND_FAST for r in dn) and
      all(any(x["present_before_any_removal"] for x in dn if x["machine"] == m) for m in MACHINES),
      "; ".join(f"{r['machine']} {r['item']}: last answer +{r['last_present_s_after_C2']} s, none from +{r['gone_s_after_C2']} s" for r in dn))
px = rows_of("proxy")
check("App removal: no ingress proxy route serves the Route (host absent from the loaded admin configuration) within 5 s, on both ingress machines",
      len(px) == 2 and all(r["present_before_any_removal"] for r in px) and all(r["gone_s_after_C2"] is not None and r["gone_s_after_C2"] <= BOUND_FAST for r in px),
      "; ".join(f"{r['machine']}: configured until +{r['last_present_s_after_C2']} s, gone +{r['gone_s_after_C2']} s" for r in px))
fa = rows_of("fw_address")
check("App removal: no firewall rule names ra's addresses, within 5 s of the commit on every machine (they were named on every machine before)",
      all(any(x["present_before_any_removal"] for x in fa if x["machine"] == m) for m in MACHINES) and
      all(r["gone_s_after_C2"] is not None and r["gone_s_after_C2"] <= BOUND_FAST for r in fa),
      "; ".join(f"{r['machine']} {r['item']}: last named +{r['last_present_s_after_C2']} s, gone +{r['gone_s_after_C2']} s" for r in fa))
ov = [r for r in ROWS if r["kind"] in ("overlay_peer", "overlay_route", "overlay_permitted", "neighbour", "forwarding")]
check(f"App removal: all {len(ov)} overlay, neighbour and forwarding entries that existed only for ra's endpoints are gone within 90 s of the commit",
      len(ov) > 0 and all(r["gone_s_after_C2"] is not None and r["gone_s_after_C2"] <= BOUND_OVERLAY for r in ov),
      "latest first-gone: +%s s; never gone: %s" % (max((r["gone_s_after_C2"] for r in ov if r["gone_s_after_C2"] is not None), default=None),
                                                   [(r["machine"], r["item"]) for r in ov if r["gone_s_after_C2"] is None]))
check("ra's containers (docker ps -a) are gone from every machine after the commit",
      all(v is not None for v in CONT.values()), f"first sample with none, seconds after the commit: {CONT}", required=False)

# poll cadence
say()
say("== Poll cadence")
for m in MACHINES:
    st = [s["t"] for s in NET[m] if C1 - 10 <= s["t"] <= C2 + 100]
    gaps = [b - a for a, b in zip(st, st[1:])]
    say(f"{m}: {len(st)} samples between C1-10 s and C2+100 s, gaps min {min(gaps):.3f} s, max {max(gaps):.3f} s")
    check(f"poll of {m} sampled about once per second (max gap <= 2 s)", max(gaps) <= 2.0, f"max gap {max(gaps):.3f} s", required=False)

# ── comparison with the dumps taken before the first deploy ────────────────────────────────────
say()
say("== Differences between the dump before the first deploy ('base') and the dumps 'after' (rb still deployed) and 'final' (rb removed too)")


def tables_of(nft_text):
    """nft ruleset text -> {table header: sorted lines of its body, set elements split one per line}."""
    out, cur = {}, None
    for line in strip_counters(nft_text).splitlines():
        if re.match(r"^table ", line):
            cur = line.strip()
            out[cur] = []
        elif cur is not None and line.strip():
            out[cur].append(line.strip())
    res = {}
    for k, lines in out.items():
        flat = []
        for l in lines:
            if l.startswith("elements = {") or re.match(r"^\d+\.\d+\.\d+\.\d+/\d+", l) or l.startswith("}") and False:
                flat += [x.strip(" ,{}") for x in re.findall(r"\d+\.\d+\.\d+\.\d+/\d+", l)]
            else:
                flat.append(l)
        res[k] = sorted(flat)
    return res


def canon(section, text):
    text = text or ""
    if section == "NFT":
        t = tables_of(text)
        return sorted(f"[{k}] {l}" for k, ls in t.items() for l in ls)
    if section == "ROUTE":
        return sorted(strip_route(l) for l in text.splitlines() if l.strip())
    if section == "NEIGH":
        return sorted(strip_neigh(l) for l in text.splitlines() if l.strip())
    if section in ("FDB", "WG", "WGEP"):
        return sorted(l.strip() for l in text.splitlines() if l.strip())
    if section == "PROXY":
        try:
            return [json.dumps(json.loads(text), sort_keys=True)]
        except ValueError:
            return [text.strip()]
    if section in ("IPADDR", "LINK"):
        return sorted(re.sub(r"\s+", " ", l.strip()) for l in text.splitlines() if l.strip())
    return sorted(l.strip() for l in text.splitlines() if l.strip())


def bridge_mc(m):
    """The IPv6 solicited-node multicast entry of the bridge's own link-local address: 33:33:ff + last 3 bytes of the bridge MAC."""
    for line in (text_of(DUMP["base"][m], "FDB") or "").splitlines():
        if " dev nca0 vlan 1 master nca0 permanent" in line:
            mac = line.split()[0].split(":")
            return "33:33:ff:" + ":".join(mac[3:6])
    return None


def explain(m, phase, section, sign, line):
    rb_here = m == RB_MACHINE and phase == "after"
    if section == "NEIGH" and " dev eth0 " in line:
        return "underlay (eth0) neighbour of the machine: kernel-managed entry for another machine, the gateway or the registry, not an overlay entry"
    if section == "FDB" and sign == "+" and line.startswith((bridge_mc(m) or "no mac") + " dev nca0 self permanent"):
        ll = [l for l in (text_of(DUMP[phase][m], "IPADDR") or "").splitlines() if l.startswith("nca0")]
        return f"multicast group of the bridge nca0's own IPv6 link-local address ({ll[0] if ll else 'nca0'}), made when the bridge first got carrier; it belongs to the bridge, whose MAC it derives from, not to a pod"
    if section in ("IPADDR", "LINK") and rb_here and RB_VETH.get(m) and line.startswith(RB_VETH[m]):
        return "rb's own veth, still deployed in the 'after' dump"
    if section in ("IPADDR", "LINK") and line.startswith("nca0 "):
        return ("the pod bridge nca0: its state (DOWN while no pod is attached, UP while rb's pod is) and its IPv6 link-local address, which the "
                "kernel adds when the bridge first gets carrier and keeps after the carrier is lost; no pod, route or neighbour entry")
    if rb_here and (any(token_re(x).search(line) for x in RB_ADDR) or (RB_VETH.get(m) and f" dev {RB_VETH[m]} " in line) or any(mac in line for mac in rb_mac.values())):
        return "rb's own pod, still deployed in the 'after' dump"
    if rb_here and section == "NFT" and "comment \"nca " in line:
        return "fingerprint of the ruleset, which includes rb's own rules"
    if rb_here and section == "ROUTE" and "dev nca0" in line:
        return "rb's pod block on its own machine's bridge (the bridge has carrier while rb's pod runs)"
    return None


DIFFS = {}
unexplained = 0
for phase in ("after", "final"):
    for m in MACHINES:
        for section in ("NFT", "ROUTE", "NEIGH", "FDB", "WG", "WGEP", "PROXY", "IPADDR", "LINK"):
            a, b = canon(section, text_of(DUMP["base"][m], section)), canon(section, text_of(DUMP[phase][m], section))
            if section == "LINK":
                a = [re.sub(r"\s.*", "", x) for x in a]
                b = [re.sub(r"\s.*", "", x) for x in b]
            minus = [x for x in a if x not in b]
            plus = [x for x in b if x not in a]
            for sign, lines in (("-", minus), ("+", plus)):
                for line in lines:
                    why = explain(m, phase, section, sign, line)
                    DIFFS.setdefault((phase, m, section), []).append((sign, line, why))
                    if why is None:
                        unexplained += 1
    for m in MACHINES:
        for section in ("NFT", "ROUTE", "NEIGH", "FDB", "WG", "WGEP", "PROXY", "IPADDR", "LINK"):
            for sign, line, why in DIFFS.get((phase, m, section), []):
                say(f"[{phase}] {m} {section} {sign} {line[:150]}\n          -> {why or 'UNEXPLAINED'}")
    none = [m for m in MACHINES if not any(k[0] == phase and k[1] == m for k in DIFFS)]
    say(f"[{phase}] machines with no difference in any of NFT, ROUTE, NEIGH, FDB, WG, WGEP, PROXY, IPADDR, LINK: {none}")
    ph_unexpl = sum(1 for (p, *_), v in DIFFS.items() if p == phase for _, _, w in v if w is None)
    check(f"dump '{phase}' against 'base': every remaining difference is explained ({sum(len(v) for (p, *_), v in DIFFS.items() if p == phase)} difference lines, {ph_unexpl} unexplained)",
          ph_unexpl == 0)
# the pod-bridge entries specifically
for phase in ("final",):
    left = [(m, s, l) for (p, m, s), v in DIFFS.items() if p == phase and s in ("ROUTE", "NEIGH", "FDB", "WG", "WGEP") for sg, l, w in v if " dev eth0 " not in l]
    say(f"[{phase}] overlay, neighbour and forwarding differences that are not eth0 neighbours: {len(left)}")

# ── summary ─────────────────────────────────────────────────────────────────────────────────────
json.dump({"C1_event": C1, "C1_call_return": C1_RET, "C2_event": C2, "C2_call_return": C2_RET, "rows": ROWS,
           "containers_gone_s_after_C2": CONT, "ra_addresses": RA_ADDR, "rb_addresses": RB_ADDR,
           "checks": [{"required": r, "name": n, "ok": ok, "detail": d} for r, n, ok, d in RESULTS]},
          open(os.path.join(OUT, "checks.json"), "w"), indent=1)
failed = [n for r, n, ok, d in RESULTS if r and not ok]
say()
say(f"required checks: {sum(1 for r, n, ok, d in RESULTS if r)}; failed: {len(failed)}")
for n in failed:
    say(f"  FAILED: {n}")
sys.exit(1 if failed else 0)
