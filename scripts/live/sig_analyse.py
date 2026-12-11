"""sig_analyse.py WORK ID CAUSE IMAGE T0_MS SURVIVORS: the verdict of one COR-213 run (decision 55, the stop gate).

Reads, in WORK:
  ID.before    "machine container-id container-name host-token" of every container of the app before the action
  ID.terms     "machine container-name sigterm_ns sigkill_ns die_ns" (Docker events of the engine; "-" when absent)
  ID.flow      the request stream (request_stream.py with FLOW_BODY=1): start_ms end_ms ip host code seconds error body
  ID.plog.NAME the pod's own log with Docker's timestamps (`docker logs -t`): the pod prints "SIGTERM-received" when
               its trap runs, and busybox httpd -vv prints "url:/" when a request arrives at the pod and "response:200"
  ID.journal   "machine unix_ts ... STOP_GATE instance=APP/main/N waited_ms=MS passed" lines of every daemon's journal
               (NCA_PROBE set): the leader's stop gate passing, MS after the pod's withdrawal from the machines' proxies
               and resolvers

Per old container it prints (to stdout, one line per container, then one summary line) the withdrawal-to-SIGTERM time,
the number of requests that arrived at the pod after its SIGTERM (its own access log), the number of stream requests
that started after the SIGTERM and were answered by it, the last arrival before the SIGTERM, and (for the image that
ignores SIGTERM) the time from SIGTERM to SIGKILL. Exit status 1 when a bound is violated:
  requests after SIGTERM: 0 (access log and stream)
  withdrawal to SIGTERM: at most 6.0 s (5 s gate plus about a second); a missing gate line is a violation
  trap image: the container has exited within 5 s of the stop command T0 (DECISIONS 81); ignoring image: SIGKILL 30.0 to 32 s after SIGTERM
  failed stream requests with surviving pods: 0
"""
import datetime
import re
import sys

work, sid, cause, image, t0, survivors = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5]), int(sys.argv[6])


def rfc(ts):
    m = re.match(r"(\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)(\.\d+)?Z", ts)
    if not m:
        return None
    frac = (m.group(3) or ".0")[:7]
    d = datetime.datetime.strptime(m.group(1) + "T" + m.group(2), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return d.timestamp() + float(frac)


before = {}
for line in open(f"{work}/{sid}.before"):
    p = line.split()
    if len(p) == 4:
        before[p[2]] = (p[0], p[1], p[3])
terms = {}
for line in open(f"{work}/{sid}.terms"):
    p = line.split()
    if len(p) == 5:
        terms[p[1]] = tuple(None if x == "-" else int(x) / 1e9 for x in p[2:])  # seconds
flow = [l.split() for l in open(f"{work}/{sid}.flow")]
gates = []  # (pass_ts, app, slot, after_ms, how)
try:
    for line in open(f"{work}/{sid}.journal"):
        # the host that sends the SIGTERM prints "STOP_GATE instance=APP/main/N waited_ms=MS passed" when the gate has passed
        # (MS: how long it waited since it first saw the gate); the leader prints "STOP_GATE_LEADER instance=... after_ms=MS how"
        # when it passes a gate (MS: since the withdrawal). Both give a withdrawal time: line time less MS.
        m = re.search(r"^(\S+) (\d+\.\d+) .*STOP_GATE(?:_LEADER)? instance=(\S+) (?:waited|after)_ms=(\d+)\s*(.*)$", line)
        if m:
            gates.append((float(m.group(2)), m.group(3), int(m.group(4)), m.group(5).strip() or "passed"))
except FileNotFoundError:
    pass

bad, rows = [], []
stopped = [n for n in before if n in terms and terms[n][0] is not None]
if not stopped:
    bad.append("no container of the app received a SIGTERM event")
arrivals_after_total = late_stream_total = 0
w2t_all = []
for n in sorted(stopped):
    t_evt, t_kill, t_die = terms[n]
    host = before[n][2]
    # the pod's own log
    sig_pod, arrivals = None, []
    try:
        for line in open(f"{work}/{sid}.plog.{n}", errors="replace"):
            ts, _, rest = line.partition(" ")
            t = rfc(ts)
            if t is None:
                continue
            if "SIGTERM-received" in rest and sig_pod is None:
                sig_pod = t
            elif rest.strip().endswith("url:/"):
                arrivals.append(t)
    except FileNotFoundError:
        bad.append(f"{n}: no pod log")
    t_sig = sig_pod if sig_pod is not None else t_evt
    src = "pod log" if sig_pod is not None else "engine event"
    after = [a for a in arrivals if a > t_sig]
    before_arr = [a for a in arrivals if a <= t_sig]
    pre = host[:40]
    late = [r for r in flow if len(r) >= 8 and r[7].startswith(pre) and int(r[0]) / 1000 > t_sig]
    served = [r for r in flow if len(r) >= 8 and r[7].startswith(pre) and int(r[0]) / 1000 <= t_sig and r[4] == "200"]
    if not served:
        bad.append(f"{n}: no request was answered by it before its SIGTERM, so the late-request check cannot see it")
    arrivals_after_total += len(after)
    late_stream_total += len(late)
    if after:
        bad.append(f"{n}: {len(after)} requests arrived at the pod after its SIGTERM (first {1000 * (after[0] - t_sig):.0f} ms after)")
    if late:
        bad.append(f"{n}: {len(late)} stream requests started after its SIGTERM were answered by it (first {1000 * (late[0][0] and int(late[0][0]) / 1000 - t_sig):.0f} ms after)")
    # withdrawal: the gate line whose pass time is the last one at or before the SIGTERM (within 0.5 s after)
    m = re.match(r"nca-(.+)-main-(\d+)-g\d+$", n)
    inst = f"{m.group(1)}/main/{m.group(2)}" if m else None
    cands = [g for g in gates if g[1] == inst and g[0] <= t_sig + 0.5]
    g = max(cands, key=lambda x: x[0]) if cands else None
    if g is None:
        w2t = None
        bad.append(f"{n}: no STOP_GATE line for {inst}")
    else:
        w2t = t_sig - (g[0] - g[2] / 1000)
        w2t_all.append(w2t)
        if w2t > 6.0:
            bad.append(f"{n}: SIGTERM {w2t:.2f} s after the withdrawal (gate {g[2]} ms, {g[3]}; want at most 6.0)")
        if w2t < 0:
            bad.append(f"{n}: SIGTERM {-w2t:.2f} s BEFORE the withdrawal")
    last = f"{t_sig - max(before_arr):.3f}" if before_arr else "none"
    extra = ""
    if image == "ignore":
        if t_kill is None:
            bad.append(f"{n}: no SIGKILL event")
        else:
            gap = t_kill - t_evt
            extra = f" sigterm-to-sigkill {gap:.2f}s"
            if not 30.0 <= gap <= 32.0:
                bad.append(f"{n}: SIGKILL {gap:.2f} s after SIGTERM (want 30.0 to 32)")
    else:
        if t_die is None:
            bad.append(f"{n}: no die event")
        else:
            gap = t_die - t_evt
            since_cmd = t_die - t0 / 1000
            extra = f" exit-after-sigterm {gap:.2f}s exit-after-stop-command {since_cmd:.2f}s"
            if since_cmd > 5.0:
                bad.append(f"{n}: the container exited {since_cmd:.2f} s after the stop command (want at most 5 s, DECISIONS 81)")
    rows.append(f"  {n}: withdrawal-to-SIGTERM {'%.2f s' % w2t if w2t is not None else 'n/a'} ({src}); {len(after)} arrivals at the pod after SIGTERM, {len(late)} stream requests after it; last arrival {last} s before SIGTERM{extra}")
failed_all = [r for r in flow if r[4] != "200"]
if survivors and failed_all:
    bad.append(f"{len(failed_all)} failed requests with surviving pods (first {failed_all[0][4]} {failed_all[0][6]})")
w = f"withdrawal-to-SIGTERM {min(w2t_all):.2f} to {max(w2t_all):.2f} s" if w2t_all else "withdrawal-to-SIGTERM n/a"
print(f"{cause}/{image}: {len(flow)} requests, {len(failed_all)} failed; {len(stopped)} containers stopped; {w}; arrivals after SIGTERM {arrivals_after_total} (pod access log), {late_stream_total} (stream)" + ("; VIOLATIONS: " + " | ".join(bad) if bad else ""))
for r in rows:
    print(r)
sys.exit(1 if bad else 0)
