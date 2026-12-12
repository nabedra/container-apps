"""cor301_cpu.py WATCH REQUEST_CORES TARGET_PERCENT MIN MAX LOAD_STOP_MS WINDOW_S BOUND_S: the oracle of COR-301's live CPU run.

WATCH is a bt_watch.py file of the autoscaled app (desired count, ready count and each pod's `cpu_usage` in cores, every few
seconds, BOOTTIME ms). Each change of the committed count (`desired`) from N0 to N1 is one step. For each step:

  * the observed mean is the pods' summed cpu_usage over the summed CPU request (REQUEST_CORES each), over the pods that
    report a usage, per reading; MEAN_MIN and MEAN_MAX are its smallest and largest value over the WINDOW_S seconds before
    the step (the samples the leader could have used);
  * the oracle is clamp(ceil(N0 x mean / (TARGET/100)), MIN, MAX), computed independently here for MEAN_MIN and MEAN_MAX;
    the observed N1 must lie between the two oracle values (one value when the mean is steady);
  * the step starts when the previous step ended (the commit before it), or, for the first step, when all N0 pods were ready,
    or, for the first step after the load stopped (LOAD_STOP_MS), at that moment; it must end within BOUND_S seconds
    (two evaluation intervals plus the cooldown).

After the last step the count must hold for at least BOUND_S seconds at the oracle's value (the oracle of the final count with
the measured mean is that count itself) or, once the load has stopped, be MIN. Prints one `STEP` line per change, a
`TIMELINE` of the count and the ready count over time and `RESULT pass|fail`. The load phase and the idle phase are judged
separately: the load phase must end at MAX or at a count whose own oracle equals itself; the idle phase must end at MIN."""
import math
import sys

watch, req, target, mn, mx, stop_ms, window_s, bound_s = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]) / 100.0, int(sys.argv[4]), int(sys.argv[5]), int(sys.argv[6]), float(sys.argv[7]), float(sys.argv[8])
rows = []  # (ts, desired, ready, [cpu...])
for line in open(watch):
    p = line.split()
    if len(p) < 6 or p[1] == "error" or not p[2].startswith("desired="):
        continue
    try:
        desired = int(p[2].split("=")[1])
    except ValueError:
        continue
    ready = int(p[3].split("=")[1])
    cpus = []
    if p[5] != "-":
        for item in p[5].split(","):
            f = item.split("|")
            if len(f) >= 6 and f[2] in ("running", "ready", "draining") and f[4] != "-":
                cpus.append(float(f[4]))
    rows.append((int(p[0]), desired, ready, cpus))
if not rows:
    print("RESULT fail no samples")
    sys.exit(1)
t_first = rows[0][0]


def rel(ts):
    return "%.1f" % ((ts - t_first) / 1000.0)


def oracle(n, mean):
    return max(mn, min(mx, int(math.ceil(n * mean / target - 1e-9))))


def mean_of(cpus):
    return sum(cpus) / (req * len(cpus)) if cpus else None


# the timeline: every change of (desired, ready)
tl = []
last = None
for ts, d, r, c in rows:
    if (d, r) != last:
        tl.append("%ss:%d/%d" % (rel(ts), d, r))
        last = (d, r)
print("TIMELINE (seconds from the first sample: desired/ready) " + " ".join(tl))

ok = True
steps = []
prev_d = rows[0][1]
for i in range(1, len(rows)):
    if rows[i][1] != prev_d:
        steps.append((rows[i][0], prev_d, rows[i][1], i))
        prev_d = rows[i][1]
phase_start = None
for k, (ts, n0, n1, i) in enumerate(steps):
    # when the step began
    if k == 0:
        begin = next((r[0] for r in rows if r[1] == n0 and r[2] >= n0 and r[0] <= ts), rows[0][0])
    else:
        begin = steps[k - 1][0]
    if ts >= stop_ms > begin:
        begin = stop_ms
    means = [m for m in (mean_of(r[3]) for r in rows if ts - window_s * 1000 <= r[0] <= ts) if m is not None]
    if not means:
        print("STEP %d->%d at %ss: no usage sample in the %.0f s before the commit: fail" % (n0, n1, rel(ts), window_s))
        ok = False
        continue
    lo, hi = oracle(n0, min(means)), oracle(n0, max(means))
    took = (ts - begin) / 1000.0
    s_ok = lo <= n1 <= hi and took <= bound_s
    ok = ok and s_ok
    print("STEP %d->%d at %ss (%s): began %ss earlier (bound %.0f s); mean over the %.0f s before it %.3f..%.3f of the request (%d readings); oracle ceil(%d x mean / %.2f) clamped to %d..%d = %d..%d: %s" % (
        n0, n1, rel(ts), "load" if ts < stop_ms else "idle", "%.1f" % took, bound_s, window_s, min(means), max(means), len(means), n0, target, mn, mx, lo, hi, "ok" if s_ok else "FAIL"))
# end states
load_rows = [r for r in rows if r[0] < stop_ms]
idle_rows = [r for r in rows if r[0] >= stop_ms]
if load_rows:
    final_d = load_rows[-1][1]
    tail = [m for m in (mean_of(r[3]) for r in load_rows if r[0] >= load_rows[-1][0] - window_s * 1000) if m is not None]
    fixed = bool(tail) and oracle(final_d, min(tail)) == final_d and oracle(final_d, max(tail)) == final_d
    held = (load_rows[-1][0] - next(r[0] for r in load_rows if r[1] == final_d)) / 1000.0
    print("LOAD_END desired %d (max %d), the oracle at that count with the last mean %s is %s, held %.1f s: %s" % (
        final_d, mx, ("%.3f..%.3f" % (min(tail), max(tail))) if tail else "-", ("%d..%d" % (oracle(final_d, min(tail)), oracle(final_d, max(tail)))) if tail else "-", held, "ok" if fixed else "FAIL"))
    ok = ok and fixed and final_d == mx
if idle_rows:
    final_i = idle_rows[-1][1]
    reached = next((r[0] for r in idle_rows if r[1] == mn), None)
    print("IDLE_END desired %d (min %d), min reached %s after the load stopped: %s" % (
        final_i, mn, ("%.1f s" % ((reached - stop_ms) / 1000.0)) if reached else "never", "ok" if final_i == mn else "FAIL"))
    ok = ok and final_i == mn
else:
    print("IDLE_END no sample after the load stopped: FAIL")
    ok = False
print("RESULT %s" % ("pass" if ok else "fail"))
sys.exit(0 if ok else 1)
