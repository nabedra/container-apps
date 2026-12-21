#!/usr/bin/env python3
"""VUSE-001, the repeat of its first scenario on three Docker machines (second live repeat: collects everything, then
analyses offline).

Scenario (the record's): `UsageWebhook(every=10s, split_by=account)` to a receiver that answers 200; an app of 3 pods
(`reserved_cpu` 0.5, `reserved_memory` 256Mi, labels account=a env=prod, `requires={"live": "a"}` so that the pods land
on m2 and m3 and the app is one record series) placed and stopped at times known from the event log; an unschedulable
pod pending; a job run with `reserved_cpu` 1.

This script only drives the cluster and saves raw inputs; it compares nothing itself. Every raw input is saved as early
as it exists and again in the `finally` block, so that a fault anywhere (a wait that times out, a bug in the analysis)
never needs a second run:

    batches.ndjson (every request: receive time, headers, raw body), events-all.json (the whole event log),
    machines-before.json / machines-after.json, job-run-first-terminal.json, job-run.json (after `complete: true`),
    usage-final.json, meta.json (t0, the stop request, the looks at the pending pod, what failed), journals/, transcript.txt.

After everything is saved it calls vuse001_analyze.analyze(), which prints each measured number next to the record's bound
and writes analysis.txt and results.json. The same function can be run offline on the saved files:
`python3 vuse001_analyze.py <assets dir>`.
"""

import json
import sys
import time
import traceback

from common import (App, CL, IMAGE, IPS, Job, OUT, PREFIX, SECRET_VALUE, Secret, UsageWebhook, cx, env_report, machines,
                    now_ms, open_transcript, pages, raw, received, save, say, sh, wait_for)
import vuse001_analyze

EVERY_MS = 10_000
SECRET_NAME = "usage-signing-key"
META = {"failed_steps": [], "pend_looks": []}


def put_meta(**kw):
    META.update(kw)
    save("meta.json", json.dumps(META, indent=1, default=str))


def step(name, fn, default=None):
    """Run one step; a fault is printed and remembered, never raised: the scenario is not started a second time."""
    try:
        return fn()
    except Exception:  # noqa: BLE001
        say(f"STEP FAILED: {name}\n{traceback.format_exc()}")
        META["failed_steps"].append(name)
        try:
            put_meta()
        except Exception:  # noqa: BLE001
            pass
        return default


def sleep_until(ms):
    time.sleep(max(0, (ms - now_ms()) / 1000))


def save_json(name, obj):
    save(name, json.dumps(obj, indent=1, default=str))


def save_machines(name):
    save_json(name, {m["id"]: m for m in pages("/v3/machines")})


def snapshot(tag):
    """The receiver's file and the whole event log, exactly as they are now."""
    def rows():
        text = cx("cat", "/data/batches.ndjson", check=False).stdout
        save("batches.ndjson", text)
        return text.count("\n")

    def events():
        evs = pages("/v3/events")
        save_json("events-all.json", evs)
        return len(evs)

    n_rows = step(f"save the received requests ({tag})", rows)
    n_ev = step(f"save the event log ({tag})", events)
    say(f"saved ({tag}): {n_rows} requests in batches.ndjson, {n_ev} events in events-all.json")


def look_pend(label, t0):
    """The pending app, as the API says it, at this moment."""
    st = raw("GET", "/v3/apps/usage-pend/status")
    pods = pages("/v3/apps/usage-pend/pods")
    META["pend_looks"].append({"label": label, "t_ms": now_ms() - t0, "status": st, "pods": pods})
    put_meta()
    say(f"usage-pend look '{label}' at t0+{now_ms() - t0} ms: pending_pods {st.get('pending_pods')} running_pods {st.get('running_pods')} "
        f"ready_pods {st.get('ready_pods')} state {st.get('state')} message {st.get('message')!r}; pods {[(p.get('id'), p.get('state'), p.get('machine_id')) for p in pods]}")


def pod_stops():
    evs = pages("/v3/events", {"types": "pod.scheduled,pod.stopped,app.stopped"})
    return [e for e in evs if e["type"] == "pod.stopped" and str(e["data"].get("pod_id", "")).startswith("usage-a:")]


def scenario():  # noqa: C901
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    put_meta(driver_started_utc=started)
    step("environment", lambda: save("environment.txt", env_report()))
    step("cluster status", lambda: say(f"cluster: {CL.status()}"))
    step("machines-before.json", lambda: save_machines("machines-before.json"))

    def show_machines():
        for k, v in machines().items():
            say(f"machine {v['name']} {k} role {v['role']} labels {v['labels']} resources {v['raw'].get('resources')}")
    step("show the machines", show_machines)

    # ── the batch: webhook, the 3-pod app, the pod that stays pending, the job ─────────────────────
    app = App("usage-a", image=IMAGE, command=["python", "-u", "-m", "http.server", "8080"], port=8080, health="/",
              scale=3, reserved_cpu=0.5, max_cpu=1, reserved_memory="256Mi", max_memory="512Mi",
              labels={"account": "a", "env": "prod"}, requires={"live": "a"}, stop_timeout="2s")
    pend = App("usage-pend", image=IMAGE, command=["sleep", "3600"], port=None, scale=1, reserved_cpu=64,
               max_cpu=64, reserved_memory="1Gi", labels={"account": "p"}, stop_timeout="2s")
    job = Job("usage-job", image=IMAGE, command=["sleep", "20"], reserved_cpu=1, max_cpu=1, reserved_memory="128Mi",
              max_memory="256Mi", labels={"account": "j", "team": "batch"})
    hook = UsageWebhook(url=f"https://{IPS['m1'].rsplit('.', 1)[0]}.30:8443/", secret=Secret(SECRET_NAME),
                        every=f"{EVERY_MS // 1000}s", split_by="account")
    CL.secrets.set(SECRET_NAME, SECRET_VALUE)
    before = now_ms()
    d = CL.deploy(hook, app, pend, job)
    after = now_ms()
    say(f"deploy: {d} (call from {before} to {after})")
    run = CL.jobs.run("usage-job")
    say(f"job run triggered: {run.id} state {run.state}")
    put_meta(job_run_id=run.id, deploy_call_start_ms=before, deploy_call_end_ms=after)

    def find_t0():
        created = pages("/v3/events", {"types": "app.created"})
        return min(e["timestamp"] for e in created if e["data"].get("app_id") in ("usage-a", "usage-pend"))
    t0 = step("t0 from the app.created events", find_t0, default=before)
    put_meta(t0=t0, deploy_call_ms=[before - t0, after - t0])
    say(f"t0 = {t0}; the call began {before - t0} ms after it and returned {after - t0} ms after it")

    try:
        # the pending pod, 30 s after the deploy, before waiting for anything else
        sleep_until(t0 + 30_000)
        step("look at usage-pend at 30 s", lambda: look_pend("t30", t0))

        def ready():
            return raw("GET", "/v3/apps/usage-a/status").get("ready_pods") == 3
        if step("usage-a 3 ready", lambda: wait_for(180, "usage-a 3 ready", ready)):
            put_meta(ready_t_ms=now_ms() - t0)
            say(f"usage-a ready at t0+{now_ms() - t0} ms")
            step("save usage-a status", lambda: save_json("app-status-ready.json", raw("GET", "/v3/apps/usage-a/status")))

        # the job run: first terminal read, then wait for complete: true (bounded)
        def terminal():
            r = raw("GET", f"/v3/runs/{run.id}")
            return r if r["state"] in ("succeeded", "failed", "cancelled") else None
        first = step("job run in a terminal state", lambda: wait_for(180, "job run in a terminal state", terminal, every=1))
        if first:
            save_json("job-run-first-terminal.json", first)
            put_meta(job_terminal_t_ms=now_ms() - t0)
            say(f"job run terminal at t0+{now_ms() - t0} ms: state {first['state']}, usage complete={(first.get('usage') or {}).get('complete')}")

        def complete():
            r = raw("GET", f"/v3/runs/{run.id}")
            return r if (r.get("usage") or {}).get("complete") is True else None
        done = step("JobRun.usage complete: true", lambda: wait_for(60, "JobRun.usage complete: true", complete, every=1))
        if done:
            put_meta(job_complete_t_ms=now_ms() - t0, job_usage_complete=True)
        else:
            put_meta(job_usage_complete=False)
            done = step("job run re-read", lambda: raw("GET", f"/v3/runs/{run.id}"))
        if done:
            save_json("job-run.json", done)
            say(f"job run saved: state {done['state']}, usage {done.get('usage')}")

        # keep the app running to about 62 s after t0, then stop it
        sleep_until(t0 + 62_000)
        stop_req = now_ms()
        step("stop usage-a", lambda: raw("POST", "/v3/apps/usage-a:stop", {}))
        put_meta(stop_request_t_ms=stop_req - t0)
        say(f"stop requested at t0+{stop_req - t0} ms")
        stops = step("3 pod.stopped of usage-a", lambda: wait_for(120, "3 pod.stopped of usage-a", lambda: (lambda s: s if len(s) >= 3 else None)(pod_stops())), default=[])
        last_stop = max((e["timestamp"] for e in stops), default=None)
        say(f"usage-a pod.stopped at t0+{sorted(e['timestamp'] - t0 for e in stops)} ms")
        step("snapshot after the stop", lambda: snapshot("after the stop"))

        # a record that ends at or after the last stop, then two more windows, then 0 undelivered
        if last_stop is not None:
            step("a usage-a record ending at or after the last pod.stopped",
                 lambda: wait_for(120, "a usage-a record ending at or after the last pod.stopped",
                                  lambda: any(r["end"] >= last_stop for r in received()[2] if r["resource_id"] == "usage-a")))
        time.sleep(2 * EVERY_MS / 1000 + 3)
        step("usage webhook undelivered 0", lambda: wait_for(60, "usage webhook undelivered 0", lambda: raw("GET", "/v3/usage-webhook").get("undelivered") == 0))
        step("look at usage-pend at the end", lambda: look_pend("end", t0))
    finally:
        # everything raw is saved first, whatever happened above
        snapshot("final")
        step("machines-after.json", lambda: save_machines("machines-after.json"))

        def usage_final():
            u = raw("GET", "/v3/usage-webhook")
            save_json("usage-final.json", u)
            say(f"usage webhook: {u}")
        step("usage-final.json", usage_final)
        step("job-run-final.json", lambda: save_json("job-run-final.json", raw("GET", f"/v3/runs/{run.id}")))

        def journals():
            for m in IPS:
                p = sh(["docker", "exec", f"{PREFIX}-{m}", "journalctl", "-u", "nca.service", "--no-pager", "-o", "short-iso"], check=False, timeout=180)
                save(f"journals/nca-journal-{m}.txt", p.stdout + p.stderr)
                say(f"journal of {m}: {len((p.stdout or '').splitlines())} lines")
        step("daemon journals", journals)
        put_meta(driver_finished_utc=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        say("all raw inputs saved; analysis follows (offline, from the saved files)")
        step("analysis", lambda: vuse001_analyze.analyze(OUT, OUT, emit=say))


def main():
    open_transcript()
    try:
        scenario()
    except Exception:  # noqa: BLE001
        say("DRIVER ERROR (raw inputs were saved in the finally block)\n" + traceback.format_exc())
        META["failed_steps"].append("scenario (raised)")
        try:
            put_meta()
        except Exception:  # noqa: BLE001
            pass
        return 1
    return 1 if META["failed_steps"] else 0


if __name__ == "__main__":
    sys.exit(main())
