#!/usr/bin/env python3
"""VUSE-001 live repeat, the offline analysis: reads only the raw inputs that the run saved, prints each measured
number next to the bound of the record and says "in bounds" / "OUT OF BOUNDS". It judges nothing beyond that.

    vuse001_analyze.py <assets dir> [<output dir>]      (output dir defaults to the assets dir)

Inputs (all in the assets dir; whatever is missing is reported and skipped, never an error):
    batches.ndjson       every request the receiver got (recv_ms, signature results, headers, raw body)
    events-all.json      the full event log (GET /v3/events); events-pods.json of the first repeat is read instead
                         when there is no events-all.json (it holds pod.scheduled and pod.stopped only)
    machines-before.json, machines-after.json   GET /v3/machines, {machine id: machine}
    job-run.json         the job run after `usage.complete` was true (job-run-first-terminal.json: the first read)
    usage-final.json     GET /v3/usage-webhook at the end
    meta.json            t0, stop request, the looks at the pending pod, and what the driver did
Outputs (in the output dir): analysis.txt (every line printed) and results.json (every comparison).

The driver calls analyze() at the end of the run, after everything is saved; a fault in this file therefore costs
nothing, the same function can be run again offline.
"""

import json
import os
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 6))
sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))

EVERY_MS = 10_000
TOL_MS = 25  # per pod
STOP_TIMEOUT_MS = 2_000  # the declared stop_timeout of usage-a
SECRET_VALUE = "dummy-live-secret"
KEYS = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms",
        "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")
NAMES = {"11": "m1", "12": "m2", "13": "m3"}
INF = float("inf")


def jl(labels):
    return json.dumps(labels, sort_keys=True)


def overlap(a0, a1, b0, b1):
    return max(0, min(a1, b1) - max(a0, b0))


def analyze(src, out=None, emit=print):  # noqa: C901
    out = out or src
    os.makedirs(out, exist_ok=True)
    lines, results = [], []

    def say(text=""):
        lines.append(text)
        emit(text)

    def result(name, ok, detail):
        results.append({"name": name, "in_bounds": ok, "detail": detail})
        say(f"{'in bounds' if ok else 'OUT OF BOUNDS'}: {name}: {detail}")

    def load(name, default=None):
        path = os.path.join(src, name)
        if not os.path.exists(path):
            say(f"(input missing: {name})")
            return default
        with open(path) as f:
            return json.load(f)

    def section(title, fn):
        say("")
        say(f"=== {title}")
        try:
            fn()
        except Exception:  # noqa: BLE001
            say("ANALYSIS FAULT in this section (the rest still runs):\n" + traceback.format_exc())

    # ── inputs ────────────────────────────────────────────────────────────────────────────────────
    rows = []
    path = os.path.join(src, "batches.ndjson")
    for line in open(path) if os.path.exists(path) else []:
        if not line.strip():
            continue
        row = json.loads(line)
        try:
            row["batch"] = json.loads(row["body"])
        except ValueError:
            row["batch"] = {"unparsed": True}
        rows.append(row)
    seen, batches, recs = set(), [], []
    for row in rows:
        b = row["batch"]
        if b.get("id") in seen:
            continue
        seen.add(b.get("id"))
        batches.append(row)
        for r in b.get("records", []):
            recs.append(dict(r, _batch=b["id"], _recv_ms=row["recv_ms"]))

    events = None
    for name in ("events-all.json", "events-pods.json"):
        if os.path.exists(os.path.join(src, name)):
            events = load(name)
            say(f"(events read from {name}: {len(events)} events)")
            break
    if events is None:
        events = []
        say("(no event log saved)")

    def machine_map(name):
        d = load(name)
        if d is None:
            return {}
        items = d if isinstance(d, list) else list(d.values())
        res = {}
        for m in items:
            ip = m["address"].rsplit(":", 1)[0]
            res[m["id"]] = {"name": NAMES.get(ip.rsplit(".", 1)[1], ip), "labels": m.get("labels", {}),
                            "role": m.get("role"), "raw": m}
        return res

    ms = machine_map("machines-after.json") or machine_map("machines-before.json")
    meta = load("meta.json", {}) or {}
    job_run = load("job-run.json")
    job_first = load("job-run-first-terminal.json")
    usage_final = load("usage-final.json")

    # ── pod lives from the event log ──────────────────────────────────────────────────────────────
    lives, order, draining = {}, [], {}
    for e in events:
        d = e.get("data", {})
        pod = d.get("pod_id")
        if pod is None:
            continue
        if e["type"] == "pod.scheduled":
            order.append(pod)
            lives[pod] = {"pod": pod, "app": d.get("app_id") or pod.split(":")[0], "machine": d.get("machine_id"),
                          "placed": e["timestamp"], "stopped": None}
        elif e["type"] == "pod.stopped" and pod in lives and lives[pod]["stopped"] is None:
            lives[pod]["stopped"] = e["timestamp"]
        elif e["type"] == "pod.draining" and pod not in draining:
            draining[pod] = e["timestamp"]
    lives = [lives[p] for p in order]
    a_lives = [p for p in lives if p["app"] == "usage-a"]

    def first(etype, pred=lambda e: True):
        c = [e["timestamp"] for e in events if e["type"] == etype and pred(e)]
        return min(c) if c else None

    created = [e["timestamp"] for e in events if e["type"] == "app.created" and e.get("data", {}).get("app_id") in ("usage-a", "usage-pend")]
    t0 = meta.get("t0") or (min(created) if created else None) or (min(r["start"] for r in recs) if recs else 0)
    app_stopped = [e["timestamp"] for e in events if e["type"] == "app.stopped" and e.get("data", {}).get("app_id") == "usage-a"]
    stop_ev = min(app_stopped) if app_stopped else None
    pod_stops = [p["stopped"] for p in a_lives if p["stopped"] is not None]
    last_pod_stop = max(pod_stops) if pod_stops else None

    def rel(ms_):
        return None if ms_ is None else ms_ - t0

    def machine_name(mid):
        return ms.get(mid, {}).get("name", mid)

    app_recs = [r for r in recs if r["kind"] == "app" and r["resource_id"] == "usage-a"]
    job_recs = [r for r in recs if r["resource_id"] == "usage-job"]

    # job pod intervals: from the event log if it holds the job's pod, else the run's attempt (created_at to finished_at)
    job_ivs = []
    job_src = "none"
    jl_lives = [p for p in lives if p["app"].startswith("_crons")]
    if jl_lives:
        job_ivs = [(p["machine"], p["placed"], p["stopped"] if p["stopped"] is not None else INF) for p in jl_lives]
        job_src = "pod.scheduled / pod.stopped events"
    elif job_run:
        job_ivs = [(a.get("machine_id"), a["created_at"], a.get("finished_at") or INF) for a in job_run.get("attempts", [])]
        job_src = "the run's attempts (created_at to finished_at); the event log holds no pod event of the job's pod"

    # ── the scenario as it fell ───────────────────────────────────────────────────────────────────
    def scenario():
        say(f"t0 = {t0} (the app.created events of the deploy entry); times below are ms after t0")
        say(f"requests {len(rows)}, distinct batch ids {len(batches)}, records {len(recs)}; by kind "
            f"{ {k: sum(1 for r in recs if r['kind'] == k) for k in sorted({r['kind'] for r in recs})} }")
        for m, v in sorted(ms.items(), key=lambda kv: kv[1]["name"]):
            say(f"machine {v['name']} {m} role {v['role']} labels {v['labels']}")
        for e in events:
            if e["type"] in ("app.created", "app.ready", "app.stopped", "app.degraded", "app.updated", "job.started", "job.completed",
                             "job.failed", "run.started", "run.succeeded", "run.failed") or e["type"].startswith("usage."):
                say(f"  event {e['type']:16} t0+{e['timestamp'] - t0:>7} {json.dumps(e.get('data', {}))[:160]}")
        for p in lives:
            say(f"  pod {p['pod']} on {machine_name(p['machine'])}: placed t0+{rel(p['placed'])}, "
                f"{'draining t0+%s, ' % rel(draining[p['pod']]) if p['pod'] in draining else ''}"
                f"stopped t0+{rel(p['stopped'])}" + (f", {p['stopped'] - p['placed']} ms" if p["stopped"] else ""))
        if job_run:
            for a in job_run.get("attempts", []):
                say(f"  job run {job_run['id']}: state {job_run['state']}, attempt created t0+{rel(a['created_at'])}, started t0+{rel(a.get('started_at'))}, "
                    f"finished t0+{rel(a.get('finished_at'))} on {machine_name(a.get('machine_id'))}, pending_ms {a.get('pending_ms')}, "
                    f"started to finished {None if not a.get('finished_at') or not a.get('started_at') else a['finished_at'] - a['started_at']} ms")
        for k in ("deploy_call_ms", "ready_t_ms", "stop_request_t_ms", "job_terminal_t_ms", "job_complete_t_ms"):
            if k in meta:
                say(f"  driver {k}: {meta[k]}")

    section("the scenario as it fell from the event log", scenario)

    # ── the first scenario, sentence by sentence ──────────────────────────────────────────────────
    def sentences():
        # pending
        looks = meta.get("pend_looks", [])
        if not looks:
            say("(no look at usage-pend saved)")
        for lk in looks:
            st = lk.get("status") or {}
            ok = st.get("pending_pods") == 1 and st.get("running_pods") == 0
            result(f"an unschedulable pod is pending and runs nowhere at the look '{lk['label']}' (t0+{lk['t_ms']} ms)", ok,
                   f"pending_pods {st.get('pending_pods')}, running_pods {st.get('running_pods')}, message {st.get('message')!r}")
        pend_recs = [r for r in recs if r["resource_id"] == "usage-pend"]
        pend_sched = [p for p in lives if p["app"] == "usage-pend"]
        result("the pending pod adds nothing", not pend_recs and not pend_sched,
               f"{len(pend_recs)} records of usage-pend, {len(pend_sched)} pod.scheduled events of it")

        # placement and series
        result("usage-a has 3 pod intervals in the event log", len(a_lives) == 3,
               f"{len(a_lives)} intervals on machines {sorted(machine_name(p['machine']) for p in a_lives)}")
        want_labels = {"live": "a"}
        result("the 3 pods of usage-a ran only on machines labelled live=a (m2, m3)",
               bool(a_lives) and all(ms.get(p["machine"], {}).get("labels") == want_labels for p in a_lives),
               f"pods per machine { {n: sum(1 for p in a_lives if machine_name(p['machine']) == n) for n in sorted({machine_name(p['machine']) for p in a_lives})} }")
        series = sorted({jl(r["machine_labels"]) for r in app_recs})
        result("usage-a is one record series (one set of machine labels, {live: a})", series == [jl(want_labels)],
               f"{len(app_recs)} records of usage-a in {len(series)} series: {series}")

        # sums
        got = {k: sum(r["usage"].get(k, 0) for r in app_recs) for k in ("pod_ms", "cpu_reserved_core_ms", "memory_reserved_mib_ms")}
        done = [p for p in a_lives if p["stopped"] is not None]
        exp_ms = sum(p["stopped"] - p["placed"] for p in done)
        want = {"pod_ms": exp_ms, "cpu_reserved_core_ms": exp_ms * 0.5, "memory_reserved_mib_ms": exp_ms * 256.0}
        per = len(done) * TOL_MS
        allowed = {"pod_ms": per, "cpu_reserved_core_ms": per * 0.5, "memory_reserved_mib_ms": per * 256.0}
        for k in got:
            diff = got[k] - want[k]
            result(f"sum of {k} over usage-a's records equals the sum of the pod intervals of the event log within {TOL_MS} ms per pod interval",
                   abs(diff) <= allowed[k], f"got {got[k]}, event log {want[k]:.1f}, diff {diff:+.1f}, allowed +-{allowed[k]:.1f} ({len(done)} intervals: {[p['stopped'] - p['placed'] for p in done]})")

        # job
        kinds = sorted({r["kind"] for r in job_recs})
        result("the job run is in records of kind job", bool(job_recs) and kinds == ["job"],
               f"{len(job_recs)} records, kinds {kinds}, labels {sorted({jl(r['labels']) for r in job_recs})}, machine labels {sorted({jl(r['machine_labels']) for r in job_recs})}")
        if job_run:
            ju = job_run.get("usage") or {}
            jsum = {k: sum(r["usage"].get(k, 0) for r in job_recs) for k in KEYS}
            differ = {k: (jsum[k], ju.get(k, 0)) for k in KEYS if jsum[k] != ju.get(k, 0)}
            result("the job run's records equal JobRun.usage (read after complete: true)", not differ and ju.get("complete") is True,
                   f"records sum {jsum}; JobRun.usage { {k: ju.get(k) for k in KEYS} } complete={ju.get('complete')}; differing (records, JobRun) {differ}")
        if job_first:
            fu = job_first.get("usage") or {}
            say(f"  (information) the first read of the run in a terminal state: state {job_first['state']}, usage complete={fu.get('complete')}, pod_ms {fu.get('pod_ms')}")

        # labels
        bad = [r["id"] for r in app_recs if r["labels"] != {"account": "a", "env": "prod"}]
        ml_sets = {jl(r["machine_labels"]) for r in app_recs}
        want_ml = {jl(ms.get(p["machine"], {}).get("labels", {})) for p in a_lives}
        result("every record of the app carries both labels and its machine labels", not bad and ml_sets == want_ml,
               f"{len(app_recs)} records; with other labels: {bad}; machine-label sets in records {sorted(ml_sets)}; of the machines its pods ran on {sorted(want_ml)}")

        # continuity per series
        by = {}
        for r in recs:
            by.setdefault((r["kind"], r["resource_id"], jl(r.get("machine_labels", {}))), []).append(r)
        gaps, arrival = [], []
        for key, rs in by.items():
            ordered = sorted(rs, key=lambda r: (r["start"], r["end"]))
            for a, b in zip(ordered, ordered[1:]):
                if b["start"] != a["end"]:
                    gaps.append((key, a["id"], a["end"] - t0, b["id"], b["start"] - t0, b["start"] - a["end"]))
            arr = sorted(rs, key=lambda r: (r["_recv_ms"], r["id"]))
            for a, b in zip(arr, arr[1:]):
                if b["start"] != a["end"]:
                    arrival.append(key)
        result("for each series (kind, resource id, machine labels) the start of a record equals the end of the one before (order of time)", not gaps,
               f"{len(by)} series, {len(recs)} records; breaks {gaps[:6]}")
        say(f"  (information) breaks in order of arrival: {len(arrival)}")
        for key, rs in sorted(by.items()):
            ordered = sorted(rs, key=lambda r: r["start"])
            say(f"  series {key}: {len(rs)} records, first start t0+{ordered[0]['start'] - t0}, last end t0+{ordered[-1]['end'] - t0}")

        zeros = [(r["id"], r["usage"]) for r in recs if not r["usage"] or any(v == 0 for v in r["usage"].values()) or r["end"] <= r["start"]]
        result("no usage holds a zero", not zeros, f"{len(recs)} records checked, {len(zeros)} with an empty usage, a zero or end <= start {zeros[:3]}")

        # signatures
        bad_hand = [r["batch"].get("id") for r in rows if not r.get("signature_ok")]
        bad_sdk = [(r["batch"].get("id"), r.get("sdk_error")) for r in rows if not r.get("sdk_verify")]
        result("each batch verifies by hand with the declared secret", not bad_hand, f"{len(rows)} requests, failures {bad_hand}")
        result("each batch verified with webhook.verify_usage as it arrived (default max_skew 5m, in the receiver)", not bad_sdk, f"{len(rows)} requests, failures {bad_sdk}")
        try:
            from nabedra_container_apps.errors import AuthenticationError
            from nabedra_container_apps.webhook import verify_usage
        except Exception as e:  # noqa: BLE001
            say(f"(the SDK could not be imported here, host re-verification skipped: {type(e).__name__}: {e})")
        else:
            host_bad, tamper_bad = [], []
            for r in rows:
                body = r["body"].encode()
                hdr = {"X-NCA-Signature": r["headers_sig"]}
                # max_skew: the age of the signature now plus 10 minutes, so that this also passes when read days later
                skew = f"{int(abs(time.time() - int(r['signature_t']) / 1000)) + 600}s"
                try:
                    b = verify_usage(body, hdr, secret=SECRET_VALUE, max_skew=skew)
                    if b.id != r["batch"]["id"] or len(b.records) != len(r["batch"].get("records", [])):
                        host_bad.append((r["batch"]["id"], "different content"))
                except Exception as e:  # noqa: BLE001
                    host_bad.append((r["batch"].get("id"), f"{type(e).__name__}: {e}"))
                mid = len(body) // 2
                tampered = body[:mid] + bytes([body[mid] ^ 1]) + body[mid + 1:]
                try:
                    verify_usage(tampered, hdr, secret=SECRET_VALUE, max_skew=skew)
                    tamper_bad.append((r["batch"]["id"], "accepted"))
                except AuthenticationError:
                    pass
                except Exception as e:  # noqa: BLE001
                    tamper_bad.append((r["batch"]["id"], type(e).__name__))
            result("each batch verifies again on the host with verify_usage and the secret (max_skew: the signature's age plus 10 minutes)", not host_bad, f"{len(rows)} requests, failures {host_bad[:3]}")
            result("one changed byte of the body raises AuthenticationError (extra, a sentence of the in-process scenario)", not tamper_bad, f"{len(rows)} requests, failures {tamper_bad[:3]}")
        ids = [r["batch"].get("id") for r in rows]
        if usage_final:
            result("delivery: every batch once, nothing waiting at the end", len(ids) == len(set(ids)) and usage_final.get("undelivered") == 0 and usage_final.get("last_error") is None,
                   f"{len(ids)} requests, {len(set(ids))} distinct ids, usage webhook undelivered {usage_final.get('undelivered')}, last_error {usage_final.get('last_error')}, version {usage_final.get('version')}")
        else:
            say(f"  delivery: {len(ids)} requests, {len(set(ids))} distinct ids (no usage-final.json)")
        split_bad = [b["batch"]["id"] for b in batches if len({r["labels"].get("account") for r in b["batch"].get("records", [])} - {None}) > 1]
        say(f"  batches whose records hold two values of account: {split_bad}")

    section("the first scenario, sentence by sentence", sentences)

    # ── windows ───────────────────────────────────────────────────────────────────────────────────
    def windows():
        say(f"pods metered in a record's window = pods of the record's resource and machine labels whose interval in the event log overlaps the window (job: {job_src}).")
        say(f"within = |pod_ms - pods x (end - start)| <= {TOL_MS} ms per pod. The second measure (info) is pod_ms against the summed overlap of the pod intervals with the window, same tolerance.")
        ends = {}
        for r in recs:
            ends.setdefault(r["end"], set()).add(r["kind"])
        say("")
        say("distinct record `end` values: ms after t0, gap to the one before, the end modulo 10000 ms (absolute time), kinds that end there")
        prev = None
        for e in sorted(ends):
            say(f"  t0+{e - t0:>8}  gap {'-' if prev is None else e - prev:>6}  mod 10000 {e % EVERY_MS:>5}  {','.join(sorted(ends[e]))}")
            prev = e
        for kinds in (("app", "job"), ("machine",)):
            es = sorted({r["end"] for r in recs if r["kind"] in kinds})
            say(f"  ends of kind {'+'.join(kinds)}: {len(es)}, gaps {[b - a for a, b in zip(es, es[1:])]}, mod 10000 {[e % EVERY_MS for e in es]}")
        say("")
        say("app and job records")
        table = []
        for r in sorted((r for r in recs if r["kind"] in ("app", "job")), key=lambda r: (r["kind"], r["resource_id"], jl(r["machine_labels"]), r["start"])):
            if r["kind"] == "app":
                ivs = [(p["placed"], p["stopped"] if p["stopped"] is not None else INF) for p in lives
                       if p["app"] == r["resource_id"] and ms.get(p["machine"], {}).get("labels") == r["machine_labels"]]
            else:
                ivs = [(a, b) for mid, a, b in job_ivs if ms.get(mid, {}).get("labels") == r["machine_labels"]]
            w = r["end"] - r["start"]
            pm = r["usage"].get("pod_ms", 0)
            n = sum(1 for a, b in ivs if overlap(a, b, r["start"], r["end"]) > 0)
            ov = sum(overlap(a, b, r["start"], r["end"]) for a, b in ivs)
            ex = pm - n * w
            exb = pm - ov
            within_a = abs(ex) <= TOL_MS * n
            within_b = abs(exb) <= TOL_MS * n
            table.append({"r": r, "w": w, "pm": pm, "n": n, "ex": ex, "exb": exb, "a": within_a, "b": within_b})
            say(f"  {r['kind']:3} {r['resource_id']:10} {jl(r['machine_labels']):16} {r['id'].rsplit('.', 2)[-2]}.{r['id'].rsplit('.', 1)[-1]:3} "
                f"start t0+{r['start'] - t0:>7} end t0+{r['end'] - t0:>7} (mod {r['end'] % EVERY_MS:>5}) window {w:>6} pod_ms {pm:>6} held.pods {r['held']['pods']} "
                f"pods in window {n} -> {n * w:>6}  excess {ex:+7}  {'within' if within_a else 'OUTSIDE':7} | overlap-expected {ov:>6} diff {exb:+7} {'within' if within_b else 'OUTSIDE'}")
        if not table:
            say("  (no app or job records)")
            return
        out_a = [t for t in table if not t["a"]]
        out_b = [t for t in table if not t["b"]]
        top = max(table, key=lambda t: t["ex"])
        low = min(table, key=lambda t: t["ex"])
        say("")
        say(f"app and job records: {len(table)}; outside by the measure pods x (end - start): {len(out_a)}; outside by the overlap measure (information): {len(out_b)}")
        def extreme(label, t, amount):
            if amount <= 0:
                return f"{label}: none (0 ms)"
            return f"{label}: {amount} ms, record {t['r']['id']} ({t['r']['resource_id']}, window {t['w']} ms, pod_ms {t['pm']}, pods {t['n']})"
        ex_text = extreme("largest excess (pod_ms above pods x window)", top, top["ex"])
        sf_text = extreme("largest shortfall (pod_ms below pods x window)", low, -low["ex"])
        say(ex_text)
        say(sf_text)
        if out_a:
            say("records outside by the first measure:")
            for t in out_a:
                r = t["r"]
                say(f"  {r['id']} {r['resource_id']} start t0+{r['start'] - t0} end t0+{r['end'] - t0} window {t['w']} pod_ms {t['pm']} pods {t['n']} excess {t['ex']:+} (overlap diff {t['exb']:+})")
        result("windows: every app and job record's pod_ms within 25 ms per pod of pods x (end - start)", not out_a,
               f"{len(table) - len(out_a)} of {len(table)} within; {ex_text}; {sf_text}")
        # machine records, extra
        bad = 0
        mrecs = [r for r in recs if r["kind"] == "machine"]
        for r in mrecs:
            a = ms.get(r["resource_id"], {}).get("raw", {}).get("resources", {}).get("allocatable", {}).get("cpu")
            if a is None:
                continue
            bad += abs(r["usage"].get("cpu_capacity_core_ms", 0) - a * (r["end"] - r["start"])) > 1
        say(f"(information) machine records whose cpu_capacity_core_ms differs from allocatable x (end - start) by more than 1: {bad} of {len(mrecs)}")

    section("windows", windows)

    # ── held around the stop ──────────────────────────────────────────────────────────────────────
    def held_stop():
        if stop_ev is None:
            say("no app.stopped event of usage-a in the saved log: the sentence is compared with the first pod.stopped instead")
        cut = stop_ev if stop_ev is not None else (min(pod_stops) if pod_stops else None)
        if cut is None:
            say("no stop in the saved log")
            return
        say(f"app.stopped t0+{rel(stop_ev)}; pod.stopped t0+{sorted(rel(s) for s in pod_stops)}; last pod.stopped t0+{rel(last_pod_stop)}")

        def placed_at(t, labels):  # pods of the record's series (same machine labels) still placed at t
            return [p for p in a_lives if p["placed"] <= t and (p["stopped"] is None or p["stopped"] > t)
                    and ms.get(p["machine"], {}).get("labels") == labels]

        before = [r for r in app_recs if r["end"] <= cut]
        if before:
            last = max(before, key=lambda r: r["end"])
            h = last["held"]
            res = placed_at(last["end"], last["machine_labels"])
            result("held of the app's last record ending at or before the stop reports 3 pods, 1.5 reserved cores and 805306368 bytes of reserved memory",
                   (h["pods"], h["reserved_cpu"], h["reserved_memory"]) == (3, 1.5, 805306368),
                   f"record {last['id']} (machine labels {last['machine_labels']}) end t0+{last['end'] - t0}: held pods {h['pods']}, reserved_cpu {h['reserved_cpu']}, reserved_memory {h['reserved_memory']}; "
                   f"pods placed at its end per the event log: {len(res)}")
            per_series = {}
            for r in before:
                k = jl(r["machine_labels"])
                if k not in per_series or r["end"] > per_series[k]["end"]:
                    per_series[k] = r
            if len(per_series) > 1:
                tot = (sum(r["held"]["pods"] for r in per_series.values()), sum(r["held"]["reserved_cpu"] for r in per_series.values()),
                       sum(r["held"]["reserved_memory"] for r in per_series.values()))
                say(f"  (more than one series) summed over the last record of each series: {tot}")
        else:
            say("no record of usage-a ends at or before the stop")
        if last_pod_stop is None:
            return
        say("records of usage-a ending after the stop request, up to and including the last pod.stopped, and the first one after it:")
        mid = sorted((r for r in app_recs if cut < r["end"]), key=lambda r: r["end"])
        shown_after = 0
        for r in mid:
            inside = r["end"] <= last_pod_stop
            if not inside:
                if shown_after:
                    break
                shown_after = 1
            h = r["held"]
            placed = placed_at(r["end"], r["machine_labels"])
            tag = "between app.stopped and the last pod.stopped" if inside else "first record ending after the last pod.stopped (information)"
            line = (f"  {r['id']} end t0+{r['end'] - t0} ({tag}): held pods {h['pods']}, reserved_cpu {h['reserved_cpu']}, reserved_memory {h['reserved_memory']}; "
                    f"pods placed at its end per the event log: {len(placed)} ({[machine_name(p['machine']) for p in placed]}), "
                    f"pod_ms {r['usage'].get('pod_ms')}, window {r['end'] - r['start']}")
            if inside:
                result(f"held.pods of the record ending t0+{r['end'] - t0} equals the pods the event log shows still placed at its end", h["pods"] == len(placed), line.strip())
            else:
                say(line)
        if not mid:
            say("  (none)")

    section("held around the stop", held_stop)

    # ── the stop ──────────────────────────────────────────────────────────────────────────────────
    def stop():
        if stop_ev is None:
            say("no app.stopped event saved")
            return
        say(f"declared stop_timeout of usage-a: {STOP_TIMEOUT_MS} ms; stop request of the driver: {meta.get('stop_request_t_ms', 'not saved')} ms after t0")
        say(f"app.stopped at t0+{rel(stop_ev)}")
        for p in a_lives:
            d = f"; pod.draining at app.stopped {draining[p['pod']] - stop_ev:+} ms" if p["pod"] in draining else ""
            say(f"  {p['pod']} on {machine_name(p['machine'])}: pod.stopped {None if p['stopped'] is None else p['stopped'] - stop_ev} ms after app.stopped{d}")
        if pod_stops:
            say(f"  first {min(pod_stops) - stop_ev} ms, last {max(pod_stops) - stop_ev} ms after app.stopped")

    section("how long the stop took", stop)

    with open(os.path.join(out, "analysis.txt"), "w") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(out, "results.json"), "w") as f:
        json.dump(results, f, indent=1)
    emit(f"{sum(1 for r in results if r['in_bounds'])} of {len(results)} comparisons in bounds; out of bounds: {[r['name'] for r in results if not r['in_bounds']]}")
    return results


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(2)
    analyze(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
