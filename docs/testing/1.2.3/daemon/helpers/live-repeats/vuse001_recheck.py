#!/usr/bin/env python3
"""VUSE-001 live repeat, second look at the same run (nothing is run again): the cluster is still up and
`batches.ndjson` of the run is in the assets.

Two things vuse001.py did not do as it should have:
  1. It read `JobRun.usage` at the moment the run showed `succeeded`, when the answer still said `complete: false`.
     This re-reads the run now and compares the records of the job with it.
  2. It took "the stop" to be the first `pod.stopped`. Here the pods ran about 10 s after the stop request (the
     app's `app.stopped` event is earlier), so the last record before it was a record of the draining pods. This
     prints `held` of every record of the app over time, and the last record before each of the two moments.
"""

import json
import os

from common import OUT, machines, pages, raw, say, open_transcript, save

open_transcript("recheck.txt")
rows = [json.loads(line) for line in open(os.path.join(OUT, "batches.ndjson"))]
seen, recs = set(), []
for row in rows:
    b = json.loads(row["body"])
    if b["id"] in seen:
        continue
    seen.add(b["id"])
    for r in b["records"]:
        recs.append(dict(r, _recv_ms=row["recv_ms"]))

run_id = json.load(open(os.path.join(OUT, "job-run.json")))["id"]
run = raw("GET", f"/v3/runs/{run_id}")
save("job-run-reread.json", json.dumps(run, indent=1))
ju = run["usage"]
say(f"JobRun {run_id} re-read: state {run['state']}, usage complete={ju.get('complete')}")
keys = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms", "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")
job_recs = [r for r in recs if r["resource_id"] == "usage-job"]
jsum = {k: sum(r["usage"].get(k, 0) for r in job_recs) for k in keys}
say(f"job records: {len(job_recs)}, kinds {sorted({r['kind'] for r in job_recs})}")
say(f"records sum {jsum}")
say(f"JobRun.usage {{k: ju.get(k) for k in keys}} = { {k: ju.get(k) for k in keys} }")
differ = {k: (jsum[k], ju.get(k, 0)) for k in keys if jsum[k] != ju.get(k, 0)}
say(f"{'in bounds' if not differ else 'OUT OF BOUNDS'}: the job run's records equal JobRun.usage; differing (records, JobRun): {differ}")
for a in run["attempts"]:
    say(f"attempt: {json.dumps(a)}")

ev = pages("/v3/events", {"types": "pod.scheduled,pod.stopped,app.stopped,app.created"})
types = sorted({e["type"] for e in ev})
say(f"event types seen: {types}")
t0 = min(e["timestamp"] for e in ev if e["type"] == "app.created" and e["data"].get("app_id") in ("usage-a", "usage-pend"))
stop_app = [e["timestamp"] for e in ev if e["type"] == "app.stopped" and e["data"].get("app_id") == "usage-a"]
stop_pods = [e["timestamp"] for e in ev if e["type"] == "pod.stopped" and e["data"].get("pod_id", "").startswith("usage-a:")]
say(f"t0 {t0}; app.stopped of usage-a at t0+{[t - t0 for t in stop_app]}; pod.stopped at t0+{[t - t0 for t in stop_pods]}")
for e in ev:
    if e["type"] in ("pod.scheduled", "pod.stopped") and not str(e["data"].get("pod_id", "")).startswith("usage-a:"):
        say(f"  event {e['type']} t0+{e['timestamp'] - t0} {json.dumps(e['data'])[:200]}")

ms = machines()
name = {json.dumps(v["labels"], sort_keys=True): v["name"] for v in ms.values()}
by = {}
for r in recs:
    if r["resource_id"] == "usage-a":
        by.setdefault(name[json.dumps(r["machine_labels"], sort_keys=True)], []).append(r)
for m, rs in sorted(by.items()):
    rs.sort(key=lambda r: r["end"])
    say(f"usage-a records on {m}, in order of time: (id suffix, start t0+, end t0+, pod_ms, held pods / reserved_cpu / reserved_memory)")
    for r in rs:
        h = r["held"]
        say(f"   {r['id'].split('.', 2)[2]:8} {r['start'] - t0:>7} {r['end'] - t0:>7} {r['usage'].get('pod_ms'):>6}  {h['pods']} / {h['reserved_cpu']} / {h['reserved_memory']}  (batch received t0+{r['_recv_ms'] - t0})")


def last_before(limit, label):
    tot = {"pods": 0, "reserved_cpu": 0.0, "reserved_memory": 0}
    parts = []
    for m, rs in sorted(by.items()):
        c = [r for r in rs if r["end"] <= limit]
        r = c[-1]
        parts.append((m, r["id"].split(".", 2)[2], r["end"] - t0, r["held"]["pods"], r["held"]["reserved_cpu"], r["held"]["reserved_memory"]))
        tot["pods"] += r["held"]["pods"]
        tot["reserved_cpu"] += r["held"]["reserved_cpu"]
        tot["reserved_memory"] += r["held"]["reserved_memory"]
    ok = (tot["pods"], tot["reserved_cpu"], tot["reserved_memory"]) == (3, 1.5, 805306368)
    say(f"{'in bounds' if ok else 'OUT OF BOUNDS'}: last record of each series ending at or before {label} (t0+{limit - t0}): {parts}; summed over the series {tot} (the record: 3 pods, 1.5, 805306368)")


last_before(max(stop_app), "the app.stopped event")
last_before(min(stop_pods), "the first pod.stopped")
