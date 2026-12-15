#!/usr/bin/env python3
"""COR-074 analysis: judges the raw data of run.py. Usage: analyze.py OUT_DIR   (exit 1 if a required check fails).

Truth is the committed readiness of the pods of ``web``, read from the leader's ``apps.pods`` (a pod is listed
iff ``ready`` and ``state == "ready"``). A change of a pod's listed state is bracketed by two reads: it
happened after the start of the read that still showed the old state (lo) and before the end of the read that
first showed the new one (hi). The excluded window of a change is [lo, hi + 5 s]: a query is judged only when
its whole interval [sent, answered] lies outside every window.
"""
import bisect
import collections
import glob
import gzip
import json
import os
import re
import statistics
import sys

OUT = sys.argv[1]
EXCLUDE_AFTER = 5.0
EXPECT = {"p1": 3, "p2": 2, "p3": 4, "p4": 2, "p5": 0}
raw = json.load(open(os.path.join(OUT, "raw.json")))
CHECKS = []


def check(name, ok, detail, required=True):
    CHECKS.append({"name": name, "ok": bool(ok), "required": required, "detail": detail})
    print(("PASS " if ok else ("FAIL " if required else "NOTE ")) + name + ": " + detail)


def pct(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else None


# ---- the poll log: listed pods over time -------------------------------------------------------
P = raw["poll"]
F = {n: i for i, n in enumerate(P["sig_fields"])}
sigs = P["sigs"]
polls = P["polls"]
ids_ip = {}
for sig in sigs:
    for row in sig:
        if row[F["addresses"]]:
            ids_ip[row[F["id"]]] = row[F["addresses"]][0]


def listed_of(sig):
    return frozenset(r[F["id"]] for r in sig if r[F["ready"]] and r[F["state"]] == "ready")


sig_listed = [listed_of(s) for s in sigs]
t1s = [p[1] for p in polls]
changes = []
prev = None
for k, (t0, t1, i) in enumerate(polls):
    cur = sig_listed[i]
    if prev is not None:
        for pid in sorted(cur ^ prev):
            changes.append({"pod": pid, "ip": ids_ip.get(pid), "to": pid in cur, "lo": polls[k - 1][0], "hi": t1, "poll": k})
    prev = cur
for c in changes:
    c["width"] = c["hi"] - c["lo"]
windows = [(c["lo"], c["hi"] + EXCLUDE_AFTER) for c in changes]
windows.sort()


def truth_at(s):
    k = bisect.bisect_right(t1s, s) - 1
    if k < 0:
        return None
    return {ids_ip[p] for p in sig_listed[polls[k][2]]}


def in_window(s, r):
    return any(s <= w1 and r >= w0 for w0, w1 in windows)


def in_band(s, r):
    return any(s <= c["hi"] and r >= c["lo"] for c in changes)


# ---- queries -----------------------------------------------------------------------------------
marks = raw["marks"]
seq = ["p1", "p2", "p3", "p4", "p5"]
phase_start = {p: marks[p]["t"] for p in seq}
t_end = marks["end"]["t"]
queries = []
meta = {}
for path in sorted(glob.glob(os.path.join(OUT, "qry_*.jsonl"))):
    label = os.path.basename(path)[:-6]
    for line in open(path):
        r = json.loads(line)
        if r.get("kind") == "meta":
            meta[label] = r
            continue
        r["q"] = label
        queries.append(r)
queries.sort(key=lambda r: r["sent"])


phase_end = {}
phase_settled = {}
for i, p in enumerate(seq):
    lo_t = phase_start[p]
    hi_t = phase_start[seq[i + 1]] if i + 1 < len(seq) else t_end
    last = max([c["hi"] for c in changes if lo_t <= c["lo"] < hi_t], default=lo_t)
    phase_end[p] = hi_t
    phase_settled[p] = max(lo_t, last)


def settled_phase_of(s):
    for p in seq:
        if phase_settled[p] <= s < phase_end[p]:
            return p
    return None


def phase_of(s):
    ph = None
    for p in seq:
        if s >= phase_start[p]:
            ph = p
    return ph if s < t_end else None


total_in_sequence = 0
stats = collections.defaultdict(lambda: collections.Counter())
viol_inc, viol_miss, viol_other = [], [], []
sizes = collections.defaultdict(collections.Counter)
rcodes = collections.Counter()
late = []
latency = []
for r in queries:
    s = r["sent"]
    rr = r["recv"] if r["recv"] else s + 1.0
    r["late"] = s - r["plan"]
    ph = phase_of(s)
    if ph is None:
        continue
    total_in_sequence += 1
    late.append(r["late"])
    if r["recv"]:
        latency.append(r["recv"] - s)
    sp = settled_phase_of(s)
    st = stats[sp] if sp else stats["T" + ph]   # T<phase>: between the action and the last commit of the phase
    st["total"] += 1
    if in_window(s, rr):
        st["excluded"] += 1
        if in_band(s, rr):
            st["in_poll_band"] += 1
        continue
    truth = truth_at(s)
    st["evaluated"] += 1
    sizes[sp or "T" + ph][len(truth)] += 1
    got = r["addrs"]
    rcodes[(sp or "T" + ph, r["rcode"])] += 1
    if r["rcode"] is None:
        st["no_answer"] += 1
        viol_other.append((ph, r))
        st["_timeout_late"] += 1 if r["late"] > 0.2 else 0
        continue
    if r["rcode"] != 0:
        st["rcode_not_noerror"] += 1
        viol_other.append((ph, r))
    if len(got) != len(set(got)):
        st["duplicate_addr"] += 1
        viol_other.append((ph, r))
    extra = set(got) - truth
    missing = truth - set(got)
    if extra:
        st["includes_wrong"] += 1
        viol_inc.append((ph, r, sorted(extra)))
    if missing:
        st["misses_ready"] += 1
        viol_miss.append((ph, r, sorted(missing)))
    if not got:
        st["no_address"] += 1

n_q = len(queries)
print(f"queries logged: {n_q}; inside the sequence: {total_in_sequence}")
with open(os.path.join(OUT, "phases.tsv"), "w") as f:
    f.write("phase\texpected_ready\tlisted_sizes_seen\ttotal\texcluded(window)\tof_which_in_poll_band\tevaluated\tincludes_wrong\tmisses_ready\tno_answer\trcode_not_0\tno_address\tuptime_at_start\n")
    for p in [x for p in seq for x in ("T" + p, p)]:
        s_ = stats[p]
        f.write("\t".join(str(x) for x in [p, EXPECT.get(p, "transition"), dict(sizes[p]), s_["total"], s_["excluded"], s_["in_poll_band"], s_["evaluated"],
                                           s_["includes_wrong"], s_["misses_ready"], s_["no_answer"], s_["rcode_not_noerror"], s_["no_address"],
                                           raw["uptime"][p.lstrip("T")]["uptime"]]) + "\n")
print(open(os.path.join(OUT, "phases.tsv")).read())

check("one querier pod on each of 3 machines", len(meta) == 3 and len(set(raw.get("qry_machines", []))) == 3,
      f"queriers on {raw.get('qry_machines')}, {len(meta)} logs")
ns_used = {m["ns"] for m in meta.values()}
check("each querier used the first nameserver of its own /etc/resolv.conf", all(
    re.search(r"^nameserver\s+" + re.escape(m["ns"]) + r"\s*$", m["resolv_conf"], re.M) for m in meta.values()),
    f"nameserver {sorted(ns_used)}; resolv.conf of the pods: {sorted({m['resolv_conf'].strip() for m in meta.values()})}")
check("at least 1,500 queries over the whole sequence", total_in_sequence >= 1500, f"{total_in_sequence} queries between mark p1 and mark end")
for p in seq:
    check(f"{p}: at least 100 queries outside the excluded windows", stats[p]["evaluated"] >= 100, f"{stats[p]['evaluated']} evaluated, {stats[p]['excluded']} excluded, {stats[p]['total']} total")
    check(f"{p}: the truth had {EXPECT[p]} ready pod(s) in every evaluated query", set(sizes[p]) == {EXPECT[p]}, f"sizes seen {dict(sizes[p])}")
allp = [x for p in seq for x in ("T" + p, p)]
n_eval = sum(stats[p]['evaluated'] for p in allp)
check("0 answers include a not-ready or released pod", not viol_inc,
      f"{len(viol_inc)} of {n_eval} evaluated queries (settled and between-commit); per phase " + str({p: stats[p]['includes_wrong'] for p in allp}))
check("0 answers miss a ready pod", not viol_miss,
      f"{len(viol_miss)} of {n_eval} evaluated queries; per phase " + str({p: stats[p]['misses_ready'] for p in allp}))
no_ans = [x for x in viol_other if x[1]["rcode"] is None]
check("every evaluated query was answered within 1 s", not no_ans,
      f"{len(no_ans)} without an answer; lateness of their send time (ms): {[round(x[1]['late']*1000) for x in no_ans][:20]}")
check("every answer is NOERROR without duplicate addresses", not [x for x in viol_other if x[1]["rcode"] is not None],
      f"rcodes of evaluated answers {dict(sorted(((str(k[0]) + ':' + str(k[1])), v) for k, v in rcodes.items()))}")
p5 = stats["p5"]
p5_rcodes = {k[1]: v for k, v in rcodes.items() if k[0] == "p5"}
p5_answers = p5["evaluated"] - p5["no_answer"]
check("last phase: no address in 100 percent of the answers (rcode NOERROR)", p5_answers > 0 and p5["no_address"] == p5_answers and not p5["rcode_not_noerror"],
      f"{p5['no_address']} of {p5_answers} answers in the settled phase had no address ({p5['evaluated']} queries, {p5['no_answer']} without answer); rcodes {p5_rcodes}")

# ---- queries inside a change's bracket [lo, hi]: excluded above, judged here only for information ----
band_ok = band_bad = 0
band_examples = []
for r in queries:
    s = r["sent"]
    rr = r["recv"] if r["recv"] else s + 1.0
    if phase_of(s) is None or not r["recv"] or not in_band(s, rr):
        continue
    touching = [c for c in changes if s <= c["hi"] + EXCLUDE_AFTER and rr >= c["lo"]]
    k0 = bisect.bisect_right(t1s, min(c["lo"] for c in touching)) - 1
    k1 = bisect.bisect_right(t1s, max(c["hi"] for c in touching) + 1e-9) - 1
    old = {ids_ip[p] for p in sig_listed[polls[max(k0, 0)][2]]}
    new = {ids_ip[p] for p in sig_listed[polls[k1][2]]}
    got = set(r["addrs"])
    if (old & new) <= got <= (old | new):
        band_ok += 1
    else:
        band_bad += 1
        band_examples.append((round(s, 3), sorted(got), sorted(old), sorted(new)))
check("queries inside a poll bracket (excluded above) are consistent with the state before or after the change", band_bad == 0,
      f"{band_ok + band_bad} answered queries touch a bracket [lo, hi]; {band_ok} hold every pod listed both before and after the changes whose window holds the query, and only pods listed before or after; {band_bad} do not {band_examples[:3]}", required=False)

# ---- follow-up time of each committed change, per querier -------------------------------------
by_q = collections.defaultdict(list)
for r in queries:
    by_q[r["q"]].append(r)
lags = []
for c in changes:
    if c["ip"] is None:
        continue
    for q, rows in by_q.items():
        if c["lo"] < rows[0]["sent"]:
            continue
        first = None
        for r in rows:
            if r["sent"] >= c["lo"] and r["recv"]:
                present = c["ip"] in r["addrs"]
                if present == c["to"]:
                    first = r
                    break
        lags.append({"q": q, "pod": c["pod"], "ip": c["ip"], "to": "listed" if c["to"] else "dropped", "lo": c["lo"], "hi": c["hi"],
                     "first_recv": first["recv"] if first else None,
                     "lag_from_lo": (first["recv"] - c["lo"]) if first else None,
                     "lag_from_hi": (first["recv"] - c["hi"]) if first else None})
with open(os.path.join(OUT, "lags.tsv"), "w") as f:
    f.write("querier\tpod\tchange\tlag_from_lo_s(upper bound)\tlag_from_hi_s\n")
    for l in lags:
        f.write(f"{l['q']}\t{l['pod']}\t{l['to']}\t{l['lag_from_lo']}\t{l['lag_from_hi']}\n")
no_follow = [l for l in lags if l["lag_from_lo"] is None]
over_hi = [l for l in lags if l["lag_from_hi"] is not None and l["lag_from_hi"] > EXCLUDE_AFTER]
over_lo = [l for l in lags if l["lag_from_lo"] is not None and l["lag_from_lo"] > EXCLUDE_AFTER]
vals = [l["lag_from_lo"] for l in lags if l["lag_from_lo"] is not None]
check("every committed change reached every querier's answers within 5 s", not no_follow and not over_hi,
      f"{len(lags)} (change, querier) pairs; lag from the earliest possible commit: median {statistics.median(vals):.3f} s, max {max(vals):.3f} s; "
      f"{len(over_lo)} above 5 s from lo, {len(over_hi)} above 5 s from hi, {len(no_follow)} never followed" if vals else "no changes")
with open(os.path.join(OUT, "changes.tsv"), "w") as f:
    f.write("pod\tip\tchange\tlo\thi\twidth_ms\n")
    for c in changes:
        f.write(f"{c['pod']}\t{c['ip']}\t{'listed' if c['to'] else 'not listed'}\t{c['lo']:.3f}\t{c['hi']:.3f}\t{c['width']*1000:.0f}\n")
widths = [c["width"] * 1000 for c in changes]
dur = [polls[k][1] - polls[k][0] for k in range(len(polls))]
gaps = [polls[k][0] - polls[k - 1][0] for k in range(1, len(polls))]
check("precision of the commit times (poll bracket)", True,
      f"{len(polls)} reads of apps.pods, {len(P['errors'])} failed; read latency median {statistics.median(dur)*1000:.0f} ms, max {max(dur)*1000:.0f} ms; "
      f"interval between reads median {statistics.median(gaps)*1000:.0f} ms, max {max(gaps)*1000:.0f} ms; bracket of the {len(changes)} changes: median {statistics.median(widths):.0f} ms, max {max(widths):.0f} ms", required=False)

# ---- events cross check ------------------------------------------------------------------------
ev_rows = []
for e in raw["events"]:
    if e["type"] in ("pod.ready", "pod.draining", "pod.stopped") and e["app_id"] == "web":
        ev_rows.append(e)
cmp_rows = []
no_event = []
for c in changes:
    want = "pod.ready" if c["to"] else "pod.draining"
    for e in ev_rows:
        if e["data"].get("pod_id") == c["pod"] and e["type"] == want and c["lo"] - 2.0 <= e["ts"] <= c["hi"] + 2.0:
            cmp_rows.append((c["pod"], want, e["ts"] - c["lo"], c["hi"] - e["ts"], e["recv"] - e["ts"]))
            break
    else:
        no_event.append((c["pod"], "listed" if c["to"] else "not listed"))
with open(os.path.join(OUT, "events-vs-polls.tsv"), "w") as f:
    f.write("pod\tevent\tts_minus_lo_s\thi_minus_ts_s\trecv_minus_ts_s\n")
    for row in cmp_rows:
        f.write("\t".join(str(x) if isinstance(x, str) else f"{x:.3f}" for x in row) + "\n")
inside = [r for r in cmp_rows if r[2] >= -0.001 and r[3] >= -0.001]
check("event timestamps agree with the poll brackets", True,
      f"{len(cmp_rows)} changes have a pod.ready or pod.draining event; {len(inside)} of them have ts inside [lo, hi]; "
      f"{sum(1 for r in cmp_rows if r[1] == 'pod.ready')} pod.ready and {sum(1 for r in cmp_rows if r[1] == 'pod.draining')} pod.draining events matched; "
      f"changes without an event within 2 s: {no_event} (a readiness failure emits no event)", required=False)

# ---- pods starting, pulling or draining --------------------------------------------------------
state_polls = collections.Counter()
for t0, t1, i in polls:
    for r in sigs[i]:
        state_polls[(r[F["state"]], bool(r[F["ready"]]))] += 1
ip_state_by_poll = []
for t0, t1, i in polls:
    ip_state_by_poll.append({r[F["addresses"]][0]: (r[F["state"]], bool(r[F["ready"]])) for r in sigs[i] if r[F["addresses"]]})
ans_by_state_all = collections.Counter()
ans_by_state_eval = collections.Counter()
for r in queries:
    s = r["sent"]
    if phase_of(s) is None or not r["recv"]:
        continue
    k = bisect.bisect_right(t1s, s) - 1
    if k < 0:
        continue
    ev = not in_window(s, r["recv"])
    for a in r["addrs"]:
        st = ip_state_by_poll[k].get(a, ("unknown address", None))
        key = st[0] + (" ready=true" if st[1] else "")
        ans_by_state_all[key] += 1
        if ev:
            ans_by_state_eval[key] += 1
not_listed_states = sorted({k[0] for k in state_polls if not (k[0] == "ready" and k[1])})
check("states of web pods seen in the reads", True,
      "reads by (state, ready): " + json.dumps({f"{k[0]}/{k[1]}": v for k, v in sorted(state_polls.items())}) +
      "; answer addresses by the state of their pod in the last read before the query, all queries: " + json.dumps(dict(ans_by_state_all)) +
      "; outside windows: " + json.dumps(dict(ans_by_state_eval)), required=False)
bad_states = {k: v for k, v in ans_by_state_eval.items() if not k.startswith("ready ready=true")}
check("no address of a pod that is pending, pulling, starting, running, draining or stopped appears outside the windows", not bad_states, json.dumps(bad_states) or "none")

# ---- lateness ----------------------------------------------------------------------------------
check("timing of the queriers", True,
      f"{len(late)} queries in the sequence; lateness (sent minus planned) median {statistics.median(late)*1000:.1f} ms, p99 {pct(late, .99)*1000:.1f} ms, max {max(late)*1000:.1f} ms; "
      f"{sum(1 for x in late if x > 0.05)} later than 50 ms, {sum(1 for x in late if x > 0.2)} later than 200 ms; "
      f"answer time median {statistics.median(latency)*1000:.2f} ms, p99 {pct(latency, .99)*1000:.2f} ms, max {max(latency)*1000:.2f} ms; "
      f"{sum(1 for r in queries if r['recv'] is None and phase_of(r['sent']))} without an answer in 1 s", required=False)

# ---- readiness fails, liveness holds ------------------------------------------------------------
live_codes = collections.Counter()
ready_after = collections.defaultdict(collections.Counter)
toggled = {t["pod"]: t for t in raw["toggles"]}
final_logs = {}
for tag in ("p1-end", "p2-end", "p3-end", "p4-end", "p5-end"):
    for key, text in raw["probe_logs"].get(tag, {}).items():
        final_logs[key] = text          # the last snapshot of each container holds its whole log
for key, text in final_logs.items():
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "probe=live" in parts[1]:
            live_codes[parts[-1]] += 1
        elif len(parts) >= 3 and "probe=ready" in parts[1]:
            ready_after[key][parts[-1]] += 1
check("liveness probe answered 200 every time on every web pod (no liveness restart cause)", set(live_codes) == {"200"} and live_codes["200"] > 0,
      f"probe=live answers by code over all web pods: {dict(live_codes)}")
check("each toggled pod answered the readiness probe 503 after the toggle", all(
    any(k.endswith(("/main/%d@%s" % (t["slot"], t["pod"].rsplit(":", 1)[1]))) and ready_after[k].get("503", 0) > 0 for k in ready_after)
    for t in toggled.values()), f"{len(toggled)} toggled pods; readiness 503 counts: " + json.dumps({k: dict(v) for k, v in ready_after.items() if v.get("503")}))
restarts = []
snaps = raw["snapshots"]
order = ["web-ready", "p1-end", "p2-end", "p3-end", "p4-end", "p5-end"]
first = {(m, r["id"]): r for m, rows in snaps["web-ready"]["containers"].items() for r in rows}
last_seen = {}
last_tag = {}
for tag in order:
    for m, rows in snaps[tag]["containers"].items():
        for r in rows:
            last_seen[(m, r["id"])] = r
            last_tag[(m, r["id"])] = tag
for key, r0 in first.items():
    r1 = last_seen.get(key)
    if r1 is None or r1["started_at"] != r0["started_at"] or r1["restart_count"] != r0["restart_count"] or r1["pid"] != r0["pid"]:
        restarts.append((key, r0, r1))
alive_ids = {(m, r["id"]) for m, rows in snaps["p5-end"]["containers"].items() for r in rows}
survivors = {k: v for k, v in first.items() if k in alive_ids}
check("no first-3 web container restarted or was replaced (same id, StartedAt, RestartCount, PID) from first ready to its last appearance", not restarts and len(first) == 3,
      f"{len(first)} web containers at first ready ({sorted(v['alloc'] for v in first.values())}); last seen in {sorted(set(last_tag[k] for k in first if k in last_tag))}; "
      f"alive at the end: {sorted(v['alloc'] for v in survivors.values())}; changed: {len(restarts)}")
end_pods = marks["end"].get("states")
check("pods toggled not ready stay running", all(st in ("running",) for _, st, rd in end_pods if not rd) and len(end_pods) > 0, f"pods at the end: {end_pods}")

# ---- the capture ---------------------------------------------------------------------------------
# Chain in the pod: /etc/resolv.conf names Docker's embedded resolver (127.0.0.11), whose upstream (ExtServers) is the
# bridge gateway address nca0 of the machine, where the daemon's resolver listens. The daemon forwards what is not
# `.internal` to the machine's own resolver (its /etc/resolv.conf).
gw = {}
for m, text in raw["bridge_addrs"].items():
    mt = re.search(r"nca0\s+inet (\d+\.\d+\.\d+\.\d+)/", text)
    if mt:
        gw[m] = mt.group(1)
pod_ext = {k: re.findall(r"ExtServers: \[([^\]]*)\]", t) for k, t in raw["pod_resolv_conf"].items()}
pk = re.compile(r"^(\d+\.\d+)\s+(\S+)\s+(In|Out|P)\s+IP6? (\S+) > (\S+): (.*)$")
cap = {}
web_to = collections.Counter()
p5_web_to = collections.Counter()
reply_p5 = collections.Counter()
other_names = collections.Counter()
fwd_lines = []
t_p5 = phase_start["p5"]
for path in sorted(glob.glob(os.path.join(OUT, "dns-m*.txt"))):
    m = os.path.basename(path)[4:6]
    n = 0
    for line in open(path):
        line = line.rstrip("\n")
        mt = pk.match(line)
        if not mt:
            continue
        t, iface, d, src, dst, rest = mt.groups()
        n += 1
        t = float(t)
        dst_ip = dst.rsplit(".", 1)[0]
        if " A? " in rest or " AAAA? " in rest:
            name = re.search(r"\? (\S+)", rest).group(1)
            if name.startswith("web.internal"):
                web_to[(m, dst_ip)] += 1
                if t_p5 <= t < t_end:
                    p5_web_to[(m, dst_ip)] += 1
            else:
                other_names[(m, name, dst_ip)] += 1
                if "fwd-control" in name:
                    fwd_lines.append(f"{m}: {line}")
        elif t_p5 <= t < t_end and src.endswith(".53"):
            parts = rest.split()
            reply_p5[parts[1] if len(parts) > 1 else rest] += 1
    cap[m] = n
leaving = {k: v for k, v in web_to.items() if k[1] != gw.get(k[0])}
check("every web.internal query on port 53 goes to the machine's own resolver address (nca0), none elsewhere (whole run)", not leaving and sum(web_to.values()) > 0,
      f"{sum(web_to.values())} web.internal query packets (`-i any`: one per interface crossed); destinations {json.dumps({f'{k[0]}->{k[1]}': v for k, v in web_to.items()})}; "
      f"nca0 addresses {gw}; ExtServers named in the pods' resolv.conf {sorted(pod_ext.values())}; port-53 packets per machine {cap}")
check("last phase: web.internal queries on port 53 only to the machine's own resolver", not {k: v for k, v in p5_web_to.items() if k[1] != gw.get(k[0])} and sum(p5_web_to.values()) > 0,
      f"{sum(p5_web_to.values())} packets in phase 5: {json.dumps({f'{k[0]}->{k[1]}': v for k, v in p5_web_to.items()})}; reply summaries from port 53 in phase 5 (an/ns/ar counts; NXDomain would show): {json.dumps(dict(reply_p5.most_common(6)))}")
# the host-resolver leg: every packet to the machine's upstream resolver, any port, with its payload
up_pk = re.compile(r"^(\d+\.\d+)\s+(\S+)\s+(In|Out|P)\s+IP6? (\S+) > (\S+): (.*)$")
up_total = collections.Counter()
up_web = collections.Counter()
up_p5 = collections.Counter()
up_fwd = []
for path in sorted(glob.glob(os.path.join(OUT, "upstream-m*.txt"))):
    m = os.path.basename(path)[9:11]
    cur = None
    for line in open(path, errors="replace"):
        mt = up_pk.match(line.rstrip("\n"))
        if mt:
            cur = {"t": float(mt.group(1)), "m": m, "line": line.strip(), "payload": ""}
            up_total[m] += 1
            if t_p5 <= cur["t"] < t_end:
                up_p5[m] += 1
            cur["counted"] = False
            continue
        if cur is not None:
            cur["payload"] += line
            if "web.internal" in cur["payload"] and not cur["counted"]:
                up_web[m] += 1
                cur["counted"] = True
            if "fwd-control" in cur["payload"] and cur.get("fwd") is None:
                cur["fwd"] = True
                up_fwd.append(cur["line"])
fc = raw.get("forward_control", {})
check("host-resolver leg: no packet to the machine's upstream resolver carries web.internal (whole run, 4 machines)", sum(up_web.values()) == 0,
      f"packets to the upstream resolver (any port): {dict(up_total)}, in phase 5: {dict(up_p5)}; with web.internal in the payload: {dict(up_web)}; upstream per machine {raw['upstreams']}")
check("capture control: a query for a name outside .internal does reach the upstream resolver", len(up_fwd) > 0,
      f"pod query result: {fc.get('out')}; packets to the upstream with fwd-control in the payload: {up_fwd[:4]}")
print("machine resolv.conf nameservers:", raw["upstreams"])
other = {f"{k[0]} {k[1]} -> {k[2]}": v for k, v in other_names.items()}
print("other names seen on port 53:", json.dumps(other)[:1500])

# ---- write -------------------------------------------------------------------------------------
with gzip.open(os.path.join(OUT, "queries.jsonl.gz"), "wt") as f:
    for r in queries:
        f.write(json.dumps(r) + "\n")
json.dump(CHECKS, open(os.path.join(OUT, "checks.json"), "w"), indent=1)
bad = [c for c in CHECKS if c["required"] and not c["ok"]]
print(f"{len(CHECKS)} checks, {len(bad)} required checks fail")
for r in viol_inc[:5]:
    print("example wrong answer:", r[0], round(r[1]["sent"], 3), r[1]["addrs"], "extra", r[2])
sys.exit(1 if bad else 0)
