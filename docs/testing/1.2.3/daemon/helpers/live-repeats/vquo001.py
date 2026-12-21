#!/usr/bin/env python3
"""VQUO-001, the repeat of its first two steps on three Docker machines.

Step 1: quota {account: a} with cpu=4, memory=8Gi, pods=10; an app with account=a, reserved_cpu 0.5, max_cpu 1 and
scale 6: exactly 4 pods run and 2 stay pending, the pending reason contains `account=a` and the word `quota`, and
quotas.get reports 4 pods and 4.0 cores of max_cpu held.
Step 2: raise the quota to cpu=6: the 2 pods are placed within 30 s.

Sizes are the record's unless QUOTA_REPRO_* says otherwise (see the evidence note). This script judges nothing: it
prints each measured number next to the record's bound and says "in bounds" / "OUT OF BOUNDS".
"""

import json
import os
import sys
import time
import traceback

from common import App, CL, IMAGE, OUT, cx, machines, now_ms, open_transcript, pages, raw, save, say, wait_for  # noqa: F401

RESERVED_CPU = float(os.environ.get("QUOTA_RESERVED_CPU", "0.5"))
RESERVED_MEM = os.environ.get("QUOTA_RESERVED_MEM", "256Mi")
SCALE = 6
RESULTS = []


def result(name, ok, detail):
    RESULTS.append({"name": name, "in_bounds": ok, "detail": detail})
    say(f"{'in bounds' if ok else 'OUT OF BOUNDS'}: {name}: {detail}")


def held_of(sel):
    q = CL.quotas.get(sel)
    return q, {"pods": q.held.pods, "reserved_cpu": q.held.reserved_cpu, "max_cpu": q.held.max_cpu,
               "reserved_memory": q.held.reserved_memory, "max_memory": q.held.max_memory}


def pod_dump(app):
    return [{"id": p.id, "state": str(p.state), "ready": p.ready, "machine_id": p.machine_id, "message": p.message}
            for p in CL.apps.pods(app)]


def main():
    open_transcript()
    ms = machines()
    save("machines.json", json.dumps({k: v["raw"] for k, v in ms.items()}, indent=1))
    for k, v in ms.items():
        say(f"machine {v['name']} {k} role {v['role']} labels {v['labels']} resources {v['raw'].get('resources')}")

    # clean start: nothing of account=a from the VUSE repeat is left
    for a in ("usage-a", "usage-pend"):
        try:
            CL.apps.remove(a)
        except Exception as e:  # noqa: BLE001
            say(f"remove {a}: {type(e).__name__}: {str(e)[:100]}")
    try:
        CL.jobs.remove("usage-job")
    except Exception as e:  # noqa: BLE001
        say(f"remove usage-job: {type(e).__name__}: {str(e)[:100]}")
    wait_for(120, "no pod of account=a held", lambda: held_of({"account": "a"})[1]["pods"] == 0)
    say(f"quota list before: {[ (q.selector, q.cpu, q.memory, q.pods) for q in CL.quotas.list()]}")

    # ── step 1 ────────────────────────────────────────────────────────────────────────────────────
    q = CL.quotas.set({"account": "a"}, cpu=4, memory="8Gi", pods=10)
    say(f"quotas.set account=a cpu=4 memory=8Gi pods=10 -> {q}")
    app = App("quota-app", image=IMAGE, command=["python", "-u", "-m", "http.server", "8080"], port=8080, health="/",
              scale=SCALE, reserved_cpu=RESERVED_CPU, max_cpu=1, reserved_memory=RESERVED_MEM, max_memory="512Mi",
              labels={"account": "a"}, stop_timeout="2s")
    t_deploy = now_ms()
    d = CL.deploy(app)
    say(f"deploy quota-app scale {SCALE}: {d}")
    wait_for(180, "4 pods running", lambda: CL.apps.status("quota-app").running_pods >= 4)
    t4 = now_ms()
    say(f"4 running {t4 - t_deploy} ms after the deploy; waiting 40 s to see whether a fifth is ever placed")
    time.sleep(40)
    st = CL.apps.status("quota-app")
    pods = pod_dump("quota-app")
    q1, h1 = held_of({"account": "a"})
    sched1 = [e for e in pages("/v3/events", {"types": "pod.scheduled"}) if e["data"].get("app_id") == "quota-app"]
    say(f"status {st}")
    for p in pods:
        say(f"  pod {p}")
    say(f"quotas.get(account=a): {q1}")
    result("exactly 4 pods run", st.running_pods == 4 and len(sched1) == 4,
           f"running_pods {st.running_pods}, pending_pods {st.pending_pods}, desired {st.desired_pods}, pod.scheduled events {len(sched1)}")
    result("2 pods stay pending", st.pending_pods == 2, f"pending_pods {st.pending_pods}")
    pend = [p for p in pods if p["state"].endswith("pending")]
    texts = [p["message"] or "" for p in pend]
    result("the pending reason contains `account=a` and the word `quota`",
           len(pend) == 2 and all("account=a" in t and "quota" in t for t in texts), f"{len(pend)} pending pods; reasons {texts}; app status message {st.message!r}")
    result("quotas.get reports 4 pods and 4.0 cores of max_cpu held", h1["pods"] == 4 and h1["max_cpu"] == 4.0,
           f"held {h1}; limits cpu {q1.cpu}, memory {q1.memory}, pods {q1.pods}, explicit {q1.explicit}")
    save("step1.json", json.dumps({"status": str(st), "pods": pods, "held": h1}, indent=1))

    # ── step 2 ────────────────────────────────────────────────────────────────────────────────────
    t_put0 = now_ms()
    q2 = CL.quotas.set({"account": "a"}, cpu=6, memory="8Gi", pods=10)
    t_put1 = now_ms()
    say(f"quotas.set account=a cpu=6 (memory 8Gi, pods 10) -> {q2} (the call took {t_put1 - t_put0} ms)")
    wait_for(60, "6 pods running", lambda: CL.apps.status("quota-app").running_pods >= 6, every=1)
    t_run = now_ms()
    sched2 = sorted(e["timestamp"] for e in pages("/v3/events", {"types": "pod.scheduled"}) if e["data"].get("app_id") == "quota-app")
    new_placed = sched2[4:]
    say(f"pod.scheduled timestamps of quota-app (ms after the quota PUT answered): {[t - t_put1 for t in sched2]}")
    st2 = CL.apps.status("quota-app")
    q3, h3 = held_of({"account": "a"})
    result("the 2 pods are placed within 30 s of the raise", len(sched2) == 6 and all(t - t_put1 <= 30_000 for t in new_placed),
           f"placed {[t - t_put1 for t in new_placed]} ms after the answer of the PUT (bound 30000); running {st2.running_pods} {t_run - t_put1} ms after it; status {st2}")
    result("after the raise quotas.get reports 6 pods and 6.0 cores of max_cpu held", h3["pods"] == 6 and h3["max_cpu"] == 6.0, f"held {h3}")
    save("step2.json", json.dumps({"placed_after_put_ms": [t - t_put1 for t in sched2], "status": str(st2), "held": h3}, indent=1))

    # clean up what the repeat created in the cluster
    CL.apps.remove("quota-app")
    CL.quotas.remove({"account": "a"})
    say(f"quota list after remove: {[(q.selector, q.cpu) for q in CL.quotas.list()]}")
    save("results.json", json.dumps(RESULTS, indent=1))
    say(f"{sum(1 for r in RESULTS if r['in_bounds'])} of {len(RESULTS)} comparisons in bounds; out of bounds: {[r['name'] for r in RESULTS if not r['in_bounds']]}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        say("DRIVER ERROR\n" + traceback.format_exc())
        save("results.json", json.dumps(RESULTS, indent=1))
        sys.exit(1)
