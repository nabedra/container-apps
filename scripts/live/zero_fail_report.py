"""zero_fail_report.py FLOW_LOG SCEN_TSV SUBNET_PREFIX: failed and slow requests per scenario and ingress machine.

FLOW_LOG: one request per line, "start_ms end_ms ip host code seconds error" (request_stream.py).
SCEN_TSV: one scenario per line, "name<TAB>start_ms<TAB>end_ms<TAB>excluded host or -".
A request belongs to the scenario window it started in; requests that start outside every window are
reported as the scenario "between". A failed request is any answer but 200 (including time-outs and resets);
a slow request is a 200 that took more than 1 s. Requests for a scenario's excluded host (an app that is
stopped on purpose) are counted separately and never as failures. Prints one PASS or FAIL line per scenario and
ingress machine, then the first failing and slow requests of each scenario with their time relative to its start.
Exit status 1 when any FAIL line is printed."""
import collections
import sys

flow_path, scen_path, prefix = sys.argv[1], sys.argv[2], sys.argv[3]
names = {f"{prefix}.11": "m1", f"{prefix}.12": "m2", f"{prefix}.13": "m3", f"{prefix}.14": "m4"}
scens = []
for line in open(scen_path):
    p = line.rstrip("\n").split("\t")
    if len(p) == 4:
        scens.append((p[0], int(p[1]), int(p[2]), p[3]))
scens.sort(key=lambda s: s[1])

stats = collections.OrderedDict()
detail = collections.defaultdict(list)


def bucket(start):
    for name, t0, t1, excl in scens:
        if t0 <= start < t1:
            return name, t0, excl
    return "between", 0, "-"


for s in [x[0] for x in scens] + ["between"]:
    stats[s] = collections.defaultdict(lambda: [0, 0, 0, 0])  # total, failed, slow, excluded
for line in open(flow_path):
    p = line.split()
    if len(p) < 7:
        continue
    start, end, ip, host, code, sec, err = int(p[0]), int(p[1]), p[2], p[3], p[4], float(p[5]), p[6]
    name, t0, excl = bucket(start)
    m = names.get(ip, ip)
    row = stats[name][m]
    if host == excl:
        row[3] += 1
        continue
    row[0] += 1
    if code != "200":
        row[1] += 1
        detail[name].append(f"FAILED  {name} +{(start - t0) / 1000:7.3f}s {m}/{host.split('.')[0]} code {code} after {sec:.3f}s {err}")
    elif sec > 1.0:
        row[2] += 1
        detail[name].append(f"SLOW    {name} +{(start - t0) / 1000:7.3f}s {m}/{host.split('.')[0]} {sec:.3f}s")

bad = 0
total = [0, 0, 0, 0]
for name, per in stats.items():
    if name == "between" and not per:
        continue
    for m in sorted(per):
        t, f, s, x = per[m]
        for i, v in enumerate((t, f, s, x)):
            total[i] += v
        verdict = "PASS" if f == 0 and t > 0 else "FAIL"
        bad += verdict == "FAIL"
        extra = f", {x} requests to the stopped app left out" if x else ""
        print(f"{verdict} ZERO {name} {m} {t} requests, {f} failed, {s} slower than 1 s{extra}")
print(f"TOTAL {total[0]} requests, {total[1]} failed, {total[2]} slower than 1 s, {total[3]} left out (stopped app)")
for name in stats:
    for d in detail[name][:25]:
        print(d)
    if len(detail[name]) > 25:
        print(f"... {len(detail[name]) - 25} more lines for {name}")
sys.exit(1 if bad else 0)
