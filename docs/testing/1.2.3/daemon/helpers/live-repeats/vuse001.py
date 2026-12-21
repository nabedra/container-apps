#!/usr/bin/env python3
"""VUSE-001, the repeat of its first scenario on three Docker machines.

Scenario (the record's): `UsageWebhook(every=10s, split_by=account)` to a receiver that answers 200; an app of 3 pods
(`reserved_cpu` 0.5, `reserved_memory` 256Mi, labels account=a env=prod) placed and stopped at times known from the
event log; an unschedulable pod pending for 30 s; a job run of 20 s with `reserved_cpu` 1. After the last record
arrives, each sentence of the record is compared with what was received. This script judges nothing: it prints
each measured number next to the record's bound and says "in bounds" / "OUT OF BOUNDS".
"""

import json
import sys
import time
import traceback

from common import (App, CL, GIB, IMAGE, IPS, Job, MIB, OUT, SECRET_VALUE, Secret, UsageWebhook, cx, env_report,
                    machines, now_ms, open_transcript, pages, raw, received, received_rows, save, say, wait_for)
from nabedra_container_apps.errors import AuthenticationError
from nabedra_container_apps.webhook import verify_usage

EVERY_MS = 10_000
TOL_MS = 25  # per pod interval
SECRET_NAME = "usage-signing-key"
RESULTS = []


def result(name, ok, detail):
    RESULTS.append({"name": name, "in_bounds": ok, "detail": detail})
    say(f"{'in bounds' if ok else 'OUT OF BOUNDS'}: {name}: {detail}")


def lives_of(events):
    by, order = {}, []
    for e in events:
        pod, ts, d = e["data"].get("pod_id"), e["timestamp"], e["data"]
        if pod is None:
            continue
        if e["type"] == "pod.scheduled":
            order.append(pod)
            by[pod] = {"pod": pod, "app": d.get("app_id"), "job": d.get("job_id"), "machine": d.get("machine_id"),
                       "placed": ts, "stopped": None, "data": d}
        elif e["type"] == "pod.stopped" and pod in by and by[pod]["stopped"] is None:
            by[pod]["stopped"] = ts
    return [by[p] for p in order]


def series_key(r):
    return (r["kind"], r["resource_id"], json.dumps(r.get("machine_labels", {}), sort_keys=True))


def main():
    open_transcript()
    save("environment.txt", env_report())
    say(f"cluster: {CL.status()}")
    ms = machines()
    save("machines-before.json", json.dumps({k: v["raw"] for k, v in ms.items()}, indent=1))
    for k, v in ms.items():
        say(f"machine {v['name']} {k} role {v['role']} labels {v['labels']} resources {v['raw'].get('resources')}")

    # ── the batch: webhook, the 3-pod app, the pod that stays pending, the job ─────────────────────
    CL.secrets.set(SECRET_NAME, SECRET_VALUE)
    app = App("usage-a", image=IMAGE, command=["python", "-u", "-m", "http.server", "8080"], port=8080, health="/",
              scale=3, reserved_cpu=0.5, max_cpu=1, reserved_memory="256Mi", max_memory="512Mi",
              labels={"account": "a", "env": "prod"}, stop_timeout="2s")
    pend = App("usage-pend", image=IMAGE, command=["sleep", "3600"], port=None, scale=1, reserved_cpu=64,
               max_cpu=64, reserved_memory="1Gi", labels={"account": "p"}, stop_timeout="2s")
    job = Job("usage-job", image=IMAGE, command=["sleep", "20"], reserved_cpu=1, max_cpu=1, reserved_memory="128Mi",
              max_memory="256Mi", labels={"account": "j", "team": "batch"})
    hook = UsageWebhook(url=f"https://{IPS['m1'].rsplit('.', 1)[0]}.30:8443/", secret=Secret(SECRET_NAME),
                        every=f"{EVERY_MS // 1000}s", split_by="account")
    before = now_ms()
    d = CL.deploy(hook, app, pend, job)
    after = now_ms()
    say(f"deploy: {d} (call from {before} to {after})")
    run = CL.jobs.run("usage-job")
    say(f"job run triggered: {run.id} state {run.state}")
    created = [e for e in pages("/v3/events", {"types": "app.created"})]
    t0 = min(e["timestamp"] for e in created if e["data"].get("app_id") in ("usage-a", "usage-pend")) if created else before
    say(f"t0 (app.created of the deploy entry) = {t0}; the call began {before - t0} ms before it and returned {after - t0} ms after it")

    wait_for(120, "usage-a 3 ready", lambda: CL.apps.status("usage-a").ready_pods == 3)
    st = CL.apps.status("usage-a")
    say(f"usage-a ready {now_ms() - t0} ms after t0: {st}")

    # the pending pod, 30 s after the deploy
    time.sleep(max(0, (t0 + 30_000 - now_ms()) / 1000))
    ps = CL.apps.status("usage-pend")
    pp = CL.apps.pods("usage-pend")
    say(f"usage-pend {(now_ms() - t0) / 1000:.1f} s after t0: status {ps}; pods {[(p.id, p.state, p.machine_id, p.message) for p in pp]}")
    pend_ok = ps.pending_pods == 1 and ps.running_pods == 0
    result("an unschedulable pod is pending 30 s after the deploy and runs nowhere", pend_ok,
           f"pending_pods {ps.pending_pods}, running_pods {ps.running_pods}, message {ps.message!r}")

    # the job run finishes
    finished = wait_for(120, "job run finished", lambda: (lambda r: r if r["state"] in ("succeeded", "failed", "cancelled") else None)(raw("GET", f"/v3/runs/{run.id}")))
    say(f"job run finished: {json.dumps(finished)}")
    save("job-run.json", json.dumps(finished, indent=1))

    # keep the app running to about 60 s after t0, then stop it
    time.sleep(max(0, (t0 + 62_000 - now_ms()) / 1000))
    stop_req = now_ms()
    raw("POST", "/v3/apps/usage-a:stop", {})
    say(f"stop requested at t0+{stop_req - t0} ms")
    evs = lambda: pages("/v3/events", {"types": "pod.scheduled,pod.stopped"})  # noqa: E731
    wait_for(60, "3 pod.stopped of usage-a", lambda: sum(1 for p in lives_of(evs()) if p["app"] == "usage-a" and p["stopped"]) == 3)
    lives = lives_of(evs())
    stops = [p["stopped"] for p in lives if p["app"] == "usage-a"]
    say(f"usage-a pod.stopped at t0+{[s - t0 for s in stops]} ms")

    # after the last record arrives: a record that ends at or after the last stop, then two more windows, then 0 undelivered
    last_stop = max(stops)
    wait_for(120, "a usage-a record ending at or after the last pod.stopped",
             lambda: any(r["end"] >= last_stop for r in received()[2] if r["resource_id"] == "usage-a"))
    time.sleep(2 * EVERY_MS / 1000 + 3)
    wait_for(60, "usage.get undelivered 0", lambda: CL.usage.get().undelivered == 0)
    us = CL.usage.get()
    say(f"usage.get(): {us}")

    # ── analysis ──────────────────────────────────────────────────────────────────────────────────
    rows, batches, recs = received()
    save("batches.ndjson", "".join(json.dumps(r) + "\n" for r in rows))
    save("events-pods.json", json.dumps(evs(), indent=1))
    ms = machines()
    save("machines-after.json", json.dumps({k: v["raw"] for k, v in ms.items()}, indent=1))
    say(f"received: {len(rows)} requests, {len(batches)} distinct batch ids, {len(recs)} records")
    on = {}
    for p in lives:
        on.setdefault(p["app"] or p["job"], []).append((p["pod"], ms.get(p["machine"], {}).get("name"), p["placed"] - t0,
                                                         None if p["stopped"] is None else p["stopped"] - t0))
    say(f"pod lives (pod, machine, placed t0+ms, stopped t0+ms): {json.dumps(on)}")
    save("pod-lives.json", json.dumps(on, indent=1))
    a_lives = [p for p in lives if p["app"] == "usage-a"]
    result("usage-a has 3 pod intervals in the event log", len(a_lives) == 3, f"{len(a_lives)} intervals on machines {sorted({ms[p['machine']]['name'] for p in a_lives})}")
    result("m1 (the controller) takes no pod in this setup", all(ms[p["machine"]]["name"] != "m1" for p in lives),
           f"pods per machine: { {n: sum(1 for p in lives if ms[p['machine']]['name'] == n) for n in IPS} }")

    # sums against the event log
    app_recs = [r for r in recs if r["kind"] == "app" and r["resource_id"] == "usage-a"]
    got = {k: sum(r["usage"].get(k, 0) for r in app_recs) for k in ("pod_ms", "cpu_reserved_core_ms", "memory_reserved_mib_ms")}
    exp_ms = sum(p["stopped"] - p["placed"] for p in a_lives)
    want = {"pod_ms": exp_ms, "cpu_reserved_core_ms": exp_ms * 0.5, "memory_reserved_mib_ms": exp_ms * 256.0}
    per = len(a_lives) * TOL_MS
    allowed = {"pod_ms": per, "cpu_reserved_core_ms": per * 0.5, "memory_reserved_mib_ms": per * 256.0}
    for k in got:
        diff = got[k] - want[k]
        result(f"sum of {k} over usage-a's records equals the event log within {TOL_MS} ms per pod interval",
               abs(diff) <= allowed[k], f"got {got[k]}, event log {want[k]:.1f}, diff {diff:+.1f}, allowed +-{allowed[k]:.1f}")
    for p in a_lives:
        say(f"  pod {p['pod']} on {ms[p['machine']]['name']}: placed t0+{p['placed'] - t0}, stopped t0+{p['stopped'] - t0}, {p['stopped'] - p['placed']} ms")
    # by series
    by_series = {}
    for r in app_recs:
        s = by_series.setdefault(json.dumps(r["machine_labels"], sort_keys=True), {"pod_ms": 0, "n": 0})
        s["pod_ms"] += r["usage"].get("pod_ms", 0)
        s["n"] += 1
    say(f"usage-a records per machine-label series: {by_series}")
    for m in ("m2", "m3"):
        ints = [p["stopped"] - p["placed"] for p in a_lives if ms[p["machine"]]["name"] == m]
        say(f"  event-log pod_ms on {m}: {sum(ints)} ({len(ints)} pods)")

    # the pending pod adds nothing
    pend_recs = [r for r in recs if r["resource_id"] == "usage-pend"]
    pend_sched = [p for p in lives if p["app"] == "usage-pend"]
    result("the pending pod adds nothing", not pend_recs and not pend_sched,
           f"{len(pend_recs)} records of usage-pend, {len(pend_sched)} pod.scheduled events of it")

    # the job
    job_recs = [r for r in recs if r["resource_id"] == "usage-job"]
    kinds = sorted({r["kind"] for r in job_recs})
    result("the job run is in records of kind job", bool(job_recs) and kinds == ["job"], f"{len(job_recs)} records, kinds {kinds}, labels {sorted({json.dumps(r['labels'], sort_keys=True) for r in job_recs})}")
    ju = finished.get("usage") or {}
    keys = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms", "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")
    jsum = {k: sum(r["usage"].get(k, 0) for r in job_recs) for k in keys}
    differ = {k: (jsum[k], ju.get(k, 0)) for k in keys if jsum[k] != ju.get(k, 0)}
    result("the job run's records equal JobRun.usage", not differ,
           f"records sum {jsum}; JobRun.usage { {k: ju.get(k) for k in keys} } complete={ju.get('complete')}; differing (records, JobRun) {differ}")

    # labels
    bad = [r["id"] for r in app_recs if r["labels"] != {"account": "a", "env": "prod"}]
    ml_sets = {json.dumps(r["machine_labels"], sort_keys=True) for r in app_recs}
    want_ml = {json.dumps(ms[p["machine"]]["labels"], sort_keys=True) for p in a_lives}
    result("every record of the app carries both labels and its machine labels", not bad and ml_sets == want_ml,
           f"{len(app_recs)} records; with other labels: {bad}; machine-label sets in records {sorted(ml_sets)}; of the machines its pods ran on {sorted(want_ml)}")

    # continuity per series (kind, resource id, machine labels), in order of time; and in order of arrival (info)
    by = {}
    for r in recs:
        by.setdefault(series_key(r), []).append(r)
    gaps, arrival_viol = [], []
    for key, rs in by.items():
        ordered = sorted(rs, key=lambda r: (r["start"], r["end"]))
        for a, b in zip(ordered, ordered[1:]):
            if b["start"] != a["end"]:
                gaps.append((key, a["id"], a["end"], b["id"], b["start"], b["start"] - a["end"]))
        arrived = sorted(rs, key=lambda r: (r["_recv_ms"], r["id"]))
        for a, b in zip(arrived, arrived[1:]):
            if b["start"] != a["end"]:
                arrival_viol.append((key, a["id"], a["end"], b["id"], b["start"]))
    result("for each series (kind, resource id, machine labels) start of a record equals end of the one before (order of time)", not gaps,
           f"{len(by)} series, {len(recs)} records; breaks {gaps[:6]}")
    say(f"  (information) breaks in order of arrival: {len(arrival_viol)} {arrival_viol[:4]}")

    # no zero in usage
    zeros = [(r["id"], r["usage"]) for r in recs if not r["usage"] or any(v == 0 for v in r["usage"].values()) or r["end"] <= r["start"]]
    result("no usage holds a zero", not zeros, f"{len(recs)} records checked, {len(zeros)} with an empty usage, a zero or end <= start {zeros[:3]}")

    # held of the app's last record before the stop
    first_stop = min(stops)
    per_series = {}
    for r in app_recs:
        if r["end"] <= first_stop:
            k = json.dumps(r["machine_labels"], sort_keys=True)
            if k not in per_series or r["end"] > per_series[k]["end"]:
                per_series[k] = r
    held = {k: (r["id"], r["end"] - t0, r["held"]) for k, r in per_series.items()}
    say(f"last record of usage-a ending at or before the first pod.stopped (t0+{first_stop - t0}), per series: {json.dumps(held)}")
    last_any = max((r for r in app_recs if r["end"] <= first_stop), key=lambda r: r["end"])
    h = last_any["held"]
    result("held of the app's last record before the stop reports 3 pods, 1.5 reserved cores and 805306368 bytes of reserved memory (the single last record, by end)",
           (h["pods"], h["reserved_cpu"], h["reserved_memory"]) == (3, 1.5, 805306368),
           f"record {last_any['id']} (machine labels {last_any['machine_labels']}): held {h}")
    tot = {"pods": sum(r["held"]["pods"] for r in per_series.values()),
           "reserved_cpu": sum(r["held"]["reserved_cpu"] for r in per_series.values()),
           "reserved_memory": sum(r["held"]["reserved_memory"] for r in per_series.values())}
    result("held, summed over the last record of each series before the stop, is 3 pods, 1.5 reserved cores and 805306368 bytes",
           (tot["pods"], tot["reserved_cpu"], tot["reserved_memory"]) == (3, 1.5, 805306368), f"{tot}")

    # signatures
    bad_hand = [r["batch"].get("id") for r in rows if not r["signature_ok"]]
    bad_sdk = [(r["batch"].get("id"), r["sdk_error"]) for r in rows if not r["sdk_verify"]]
    result("each batch verifies by hand with the declared secret", not bad_hand, f"{len(rows)} requests, failures {bad_hand}")
    result("each batch verified with webhook.verify_usage as it arrived (default max_skew 5m, in the receiver)", not bad_sdk, f"{len(rows)} requests, failures {bad_sdk}")
    host_bad, tamper_bad = [], []
    for r in rows:
        body = r["body"].encode()
        hdr = {"X-NCA-Signature": r["headers_sig"]}
        try:
            b = verify_usage(body, hdr, secret=SECRET_VALUE, max_skew="3h")
            if b.id != r["batch"]["id"] or len(b.records) != len(r["batch"].get("records", [])):
                host_bad.append((r["batch"]["id"], "different content"))
        except Exception as e:  # noqa: BLE001
            host_bad.append((r["batch"].get("id"), f"{type(e).__name__}: {e}"))
        mid = len(body) // 2
        tampered = body[:mid] + bytes([body[mid] ^ 1]) + body[mid + 1:]
        try:
            verify_usage(tampered, hdr, secret=SECRET_VALUE, max_skew="3h")
            tamper_bad.append((r["batch"]["id"], "accepted"))
        except AuthenticationError:
            pass
        except Exception as e:  # noqa: BLE001
            tamper_bad.append((r["batch"]["id"], f"{type(e).__name__}"))
    result("each batch verifies again on the host with verify_usage and the secret (max_skew 3h)", not host_bad, f"{len(rows)} requests, failures {host_bad[:3]}")
    result("one changed byte of the body raises AuthenticationError (extra, record's in-process sentence)", not tamper_bad, f"{len(rows)} requests, failures {tamper_bad[:3]}")
    ids = [r["batch"].get("id") for r in rows]
    result("delivery: every batch once, answered 200, nothing waiting at the end", len(ids) == len(set(ids)) and us.undelivered == 0 and us.last_error is None,
           f"{len(ids)} requests, {len(set(ids))} distinct ids, usage.get undelivered {us.undelivered}, last_error {us.last_error}")
    kinds_all = {}
    for r in recs:
        kinds_all[r["kind"]] = kinds_all.get(r["kind"], 0) + 1
    say(f"records by kind: {kinds_all}")
    split_bad = [b["batch"]["id"] for b in batches if len({r["labels"].get("account") for r in b["batch"].get("records", [])} - {None}) > 1]
    say(f"batches whose records hold two values of account: {split_bad}")
    save("results.json", json.dumps(RESULTS, indent=1))
    say(f"{sum(1 for r in RESULTS if r['in_bounds'])} of {len(RESULTS)} comparisons in bounds; out of bounds: {[r['name'] for r in RESULTS if not r['in_bounds']]}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        say("DRIVER ERROR\n" + traceback.format_exc())
        save("results.json", json.dumps(RESULTS, indent=1))
        sys.exit(1)
