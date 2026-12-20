#!/usr/bin/env python3
"""RES-010 on a live cluster of ONE machine: CPU requests are whole millicores and the reserved value is exact.

Runs on the WSL host against the cluster that ``enroll1.sh`` made (see run.sh). The record asks for requests
of 0.0005, 0.0011 and 0.0001 cores. admin API v3 says "CPU uses cores in increments of 0.001" and refuses
such values, so the sentences are tried as written (SDK and raw ``POST /v3/deploy``) and, next to them, with the
requests the product accepts. Both are reported separately.

Expectations, fixed before the run (m = the one machine; "milli" = round(cores * 1000); a value is exact when
cores * 1000 is within 1e-6 of milli AND cores == milli / 1000 as a double):

 AS WRITTEN  (a) scale 3, reserved_cpu 0.0005: allocated rises by exactly 3 milli.   expected: refused, so not observed
             (b) scale 1, reserved_cpu 0.0011: allocated rises by exactly 2 milli.   expected: refused, so not observed
             (d) with exactly 0.001 cores available, one pod of 0.0001 is placed and a second stays pending.
                                                                                      expected: refused, so not observed
             The refusal must be `400 invalid` at `resources[0].reserved_cpu` from the daemon and `ValidationError` from
             the SDK; nothing is created and `allocated` does not move.
 AS WRITTEN  (c) scale 1, reserved_cpu 0.25: allocated rises by exactly 250 milli, in `machines.get(id).resources` and
             in `cluster.resources()`, equal to each other and exact.                 expected: observed true
 ACCEPTED REQUESTS (the same sentences with requests the product takes)
             (a') scale 3 x 0.001 -> +3 milli;  (b') scale 1 x 0.002 -> +2 milli;
             (t1) scale 1 x 1.001 -> +1001 milli and (t2) 1.003 -> +1003 (1.001 * 1000 is 1000.9999999999999 in a double,
             so a build that truncates reserves 1000: these two are the cases a truncating build gets wrong);
             after each app is removed `allocated` returns to its value before, exactly.
             (d') the filler app leaves exactly 0.001 cores available; an app with scale 2 x 0.001 has one pod placed
             (allocated +1 milli, available 0) and one pod `pending` with no machine for the whole 30 s watch, allocated
             not moving; a request of 0.0001 in that state is refused by the daemon and nothing changes.
 Values are read from the SDK (`cluster.machines.get(id).resources`, `cluster.resources()`) and, unparsed, from
 `GET /v3/machines/{id}` and `GET /v3/cluster/resources`.

Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; RES010_LABEL names the build)
Writes OUT_DIR/results.json and prints one CHECK line per judged fact. The admin key is read by live.py and never printed.
"""
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402
import restore_lib  # noqa: E402

from nabedra_container_apps import App, Cluster, Job  # noqa: E402

OUT = sys.argv[1]
LABEL = os.environ.get("RES010_LABEL", "product")
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
MEM = "16Mi"
RESULTS = {"label": LABEL, "checks": [], "timeline": [], "cases": {}, "meta": {}}
T0 = time.monotonic()


def now():
    return round(time.monotonic() - T0, 2)


def load():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(text):
    print(f"[{now():7.1f}s] {text}", flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": now(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:500]}")


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def milli(cores):
    return round(cores * 1000)


def exact(cores):
    m = milli(cores)
    return abs(cores * 1000 - m) < 1e-6 and cores == m / 1000.0


key = live.api_key()
c = Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=key, timeout="30s")
api = restore_lib.Api(live.ip_of("m1"), key)


def spec(app_id, cpu, scale, max_cpu=None):
    d = {"id": app_id, "image": IMAGE, "port": None, "command": ["sh", "-c", LOOP], "reserved_cpu": cpu,
         "reserved_memory": MEM, "scale": scale}
    if max_cpu is not None:
        d["max_cpu"] = max_cpu
    return d


def raw_deploy(kind, sp):
    return api.call("POST", "/v3/deploy", body={"resources": [{"kind": kind, "spec": sp}], "dry_run": False,
                                                "refresh_images": False, "adopt": []})


def read(mid):
    """Machine and cluster accounting through the SDK and unparsed. CPU in cores as the API gives it."""
    mres = c.machines.get(mid).resources
    cres = c.resources()
    rm = api.get(f"/v3/machines/{mid}")["resources"]
    rc = api.get("/v3/cluster/resources")
    return {
        "m_alloc": mres.allocated.cpu, "c_alloc": cres.allocated.cpu,
        "m_avail": mres.available.cpu, "c_avail": cres.available.cpu,
        "m_allocatable": mres.allocatable.cpu,
        "raw_m_alloc": rm["allocated"]["cpu"], "raw_c_alloc": rc["allocated"]["cpu"],
        "raw_m_avail": rm["available"]["cpu"], "raw_c_avail": rc["available"]["cpu"],
    }


def consistent(r):
    """Machine and cluster read the same, SDK and raw, and every value is a whole number of millicores."""
    vals = [r["m_alloc"], r["c_alloc"], r["raw_m_alloc"], r["raw_c_alloc"]]
    return len(set(vals)) == 1 and all(exact(v) for v in vals) and r["m_avail"] == r["c_avail"] == r["raw_m_avail"] == r["raw_c_avail"]


def settle(mid, app_id, scale, timeout=90):
    """Poll once a second until no pod of app_id is pending (or timeout); return the series of reads."""
    series, t = [], time.monotonic()
    while True:
        pods = c.apps.pods(app_id)
        r = read(mid)
        series.append({"t": now(), "states": sorted(p.state for p in pods), "alloc": r["m_alloc"]})
        if len(pods) == scale and all(p.state in ("running", "ready") for p in pods):
            break
        if time.monotonic() - t > timeout:
            break
        time.sleep(1)
    time.sleep(2)
    return series, c.apps.pods(app_id)


def gone(app_id):
    st, _ = api.call("GET", f"/v3/apps/{app_id}")
    return st == 404


def remove_and_wait(mid, app_id, base_alloc, timeout=90):
    c.apps.remove(app_id)
    t = time.monotonic()
    while time.monotonic() - t < timeout:
        r = read(mid)
        if r["m_alloc"] == base_alloc and r["c_alloc"] == base_alloc and gone(app_id):
            return round(time.monotonic() - t, 1), r
        time.sleep(1)
    return None, read(mid)


def run_case(mid, tag, app_id, cpu, scale, expect_milli, max_cpu=None):
    """Deploy one app; the allocation must rise by exactly expect_milli milli; remove it; it must fall back."""
    before = read(mid)
    note("case-start", case=tag, app=app_id, cpu=cpu, scale=scale, expect_milli=expect_milli, uptime=load(), before=before)
    d = c.deploy(App(app_id, image=IMAGE, port=None, command=["sh", "-c", LOOP], reserved_cpu=cpu, reserved_memory=MEM,
                     scale=scale, **({} if max_cpu is None else {"max_cpu": max_cpu})))
    series, pods = settle(mid, app_id, scale)
    after = read(mid)
    delta_m = milli(after["m_alloc"]) - milli(before["m_alloc"])
    delta_c = milli(after["c_alloc"]) - milli(before["c_alloc"])
    raw_delta = milli(after["raw_m_alloc"]) - milli(before["raw_m_alloc"])
    pod_cpus = [p.reserved_cpu for p in pods]
    RESULTS["cases"][tag] = {"cpu": cpu, "scale": scale, "expect_milli": expect_milli, "before": before, "after": after,
                             "delta_machine_milli": delta_m, "delta_cluster_milli": delta_c, "delta_raw_milli": raw_delta,
                             "pods": [{"id": p.id, "state": p.state, "machine": p.machine_id, "reserved_cpu": p.reserved_cpu}
                                      for p in pods], "series_tail": series[-6:], "series_len": len(series),
                             "deployment": getattr(d, "id", None), "uptime": load()}
    check(f"{tag}: {scale} pod(s) of {cpu} cores placed and not pending", len(pods) == scale and all(p.machine_id == mid and p.state in ("running", "ready") for p in pods),
          states=[p.state for p in pods])
    check(f"{tag}: machine allocated rises by exactly {expect_milli} milli ({expect_milli / 1000} cores)",
          delta_m == expect_milli and exact(after["m_alloc"]) and exact(before["m_alloc"]),
          measured_milli=delta_m, before=before["m_alloc"], after=after["m_alloc"])
    check(f"{tag}: cluster.resources() allocated rises by the same {expect_milli} milli", delta_c == expect_milli and raw_delta == expect_milli,
          measured_milli=delta_c, raw_milli=raw_delta, before=before["c_alloc"], after=after["c_alloc"])
    check(f"{tag}: machine and cluster accounting read equal (SDK and raw), all whole millicores", consistent(after), read=after)
    check(f"{tag}: every pod reports reserved_cpu equal to the request", all(p == cpu for p in pod_cpus), pods=pod_cpus)
    secs, back = remove_and_wait(mid, app_id, before["m_alloc"])
    RESULTS["cases"][tag]["after_remove"] = back
    check(f"{tag}: after removal allocated returns exactly to its value before", secs is not None and exact(back["m_alloc"]),
          seconds=secs, alloc=back["m_alloc"], expected=before["m_alloc"])
    save()


def main():
    RESULTS["meta"]["uptime_start"] = load()
    machines = c.machines.list()
    check("the cluster has exactly one machine", len(machines) == 1, machines=[m.id for m in machines])
    mid = machines[0].id
    base = read(mid)
    RESULTS["meta"]["baseline"] = base
    note("baseline", mid=mid, **base)
    check("baseline: allocated is 0 and the readings are consistent", base["m_alloc"] == 0 and consistent(base), read=base)

    # ---- as written: (a) and (b), fractional requests -------------------------------------------------------
    for tag, app_id, cpu, scale, exp in (("as-written (a)", "res010-a", 0.0005, 3, 3), ("as-written (b)", "res010-b", 0.0011, 1, 2)):
        err_sdk = None
        try:
            c.deploy(App(app_id, image=IMAGE, port=None, command=["sh", "-c", LOOP], reserved_cpu=cpu, reserved_memory=MEM, scale=scale))
        except Exception as e:  # noqa: BLE001
            err_sdk = f"{type(e).__name__}: {e}"
        st, body = raw_deploy("app", spec(app_id, cpu, scale))
        after = read(mid)
        delta = milli(after["m_alloc"]) - milli(base["m_alloc"])
        RESULTS["cases"][tag] = {"cpu": cpu, "scale": scale, "sdk": err_sdk, "raw_status": st, "raw_body": body, "delta_milli": delta,
                                 "app_exists": not gone(app_id), "uptime": load()}
        note("as-written", case=tag, sdk=err_sdk, raw=st, body=body, delta=delta)
        check(f"{tag}: SDK refuses with ValidationError at reserved_cpu", err_sdk is not None and "ValidationError" in err_sdk and "reserved_cpu" in err_sdk, required=False, sdk=err_sdk)
        check(f"{tag}: daemon answers 400 invalid at resources[0].reserved_cpu", st == 400 and isinstance(body, dict)
              and body["error"]["code"] == "invalid" and body["error"].get("path") == "resources[0].reserved_cpu", required=False, status=st, body=body)
        check(f"{tag}: nothing is created and allocated does not move", gone(app_id) and delta == 0, required=False, delta_milli=delta)
        check(f"{tag}: AS WRITTEN, allocated rises by exactly {exp} milli ({exp / 1000} cores)", delta == exp, measured_milli=delta)
    # the other places a CPU number is taken
    st, body = raw_deploy("job", {"id": "res010-job", "image": IMAGE, "command": ["true"], "reserved_cpu": 0.0005, "reserved_memory": MEM})
    note("job-fraction", status=st, body=body)
    check("job reserved_cpu 0.0005 is refused 400 invalid", st == 400 and body["error"]["code"] == "invalid", required=False, status=st, body=body)
    st, body = raw_deploy("app", spec("res010-m", 0.25, 1, max_cpu=0.2505))
    note("max-cpu-fraction", status=st, body=body)
    check("max_cpu 0.2505 is refused 400 invalid", st == 400 and body["error"]["code"] == "invalid", required=False, status=st, body=body)
    st, body = raw_deploy("app", spec("res010-m", 0.25, 1, max_cpu=0.2))
    note("max-below-reserved", status=st, body=body)

    # ---- (c) as written; then accepted requests ---------------------------------------------------------------
    run_case(mid, "as-written (c)", "res010-c", 0.25, 1, 250)
    run_case(mid, "accepted (a')", "res010-a1", 0.001, 3, 3, max_cpu=0.1)
    run_case(mid, "accepted (b')", "res010-b1", 0.002, 1, 2, max_cpu=0.1)
    run_case(mid, "accepted (t1)", "res010-t1", 1.001, 1, 1001)
    run_case(mid, "accepted (t2)", "res010-t2", 1.003, 1, 1003)

    # ---- (d) ----------------------------------------------------------------------------------------------------
    r0 = read(mid)
    free = milli(r0["m_avail"])
    note("fill", uptime=load(), free_milli=free, read=r0)
    filler = (free - 1) / 1000
    c.deploy(App("res010-fill", image=IMAGE, port=None, command=["sh", "-c", LOOP], reserved_cpu=filler, reserved_memory=MEM, scale=1))
    settle(mid, "res010-fill", 1)
    r1 = read(mid)
    RESULTS["cases"]["fill"] = {"free_milli_before": free, "filler_cores": filler, "after": r1}
    check("(d) filler leaves exactly 0.001 cores available (1 milli) on the machine and in cluster.resources()",
          milli(r1["m_avail"]) == 1 and milli(r1["c_avail"]) == 1 and consistent(r1), read=r1)
    st, body = raw_deploy("app", spec("res010-d0", 0.0001, 1))
    r2 = read(mid)
    RESULTS["cases"]["as-written (d)"] = {"raw_status": st, "raw_body": body, "after": r2, "app_exists": not gone("res010-d0")}
    note("as-written (d)", status=st, body=body)
    check("as-written (d): daemon answers 400 invalid for a pod of 0.0001", st == 400 and body["error"]["code"] == "invalid", required=False, status=st, body=body)
    check("as-written (d): AS WRITTEN, a pod of 0.0001 is placed and a second stays pending", st == 200, status=st)

    c.deploy(App("res010-d", image=IMAGE, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.001, max_cpu=0.1, reserved_memory=MEM, scale=2))
    watch, t = [], time.monotonic()
    while time.monotonic() - t < 30:
        pods = c.apps.pods("res010-d")
        r = read(mid)
        watch.append({"t": round(time.monotonic() - t, 1), "pods": sorted([(p.slot, p.state, p.machine_id) for p in pods], key=str), "alloc_milli": milli(r["m_alloc"]), "avail_milli": milli(r["m_avail"])})
        time.sleep(2)
    RESULTS["cases"]["accepted (d')"] = {"watch": watch}
    last = watch[-1]
    placed = [p for p in c.apps.pods("res010-d") if p.machine_id == mid]
    pending = [p for p in c.apps.pods("res010-d") if p.state == "pending"]
    r3 = read(mid)
    note("d-watch", n=len(watch), last=last, uptime=load())
    check("accepted (d'): exactly one pod placed on the machine and one pending with no machine", len(placed) == 1 and len(pending) == 1 and pending[0].machine_id is None,
          placed=[(p.id, p.state) for p in placed], pending=[(p.id, p.state, p.message) for p in pending])
    check("accepted (d'): allocated is filler + 1 milli, available 0, in machine and cluster", milli(r3["m_alloc"]) == free and milli(r3["m_avail"]) == 0 and milli(r3["c_alloc"]) == free and consistent(r3),
          alloc_milli=milli(r3["m_alloc"]), expected_milli=free, read=r3)
    check("accepted (d'): in all %d reads of 30 s exactly one pod is pending with no machine and allocated does not move" % len(watch),
          all(sum(1 for p in w["pods"] if p[1] == "pending" and p[2] is None) == 1 and w["alloc_milli"] == free for w in watch), first=watch[0], last=last)
    st, body = raw_deploy("app", spec("res010-d2", 0.0001, 1))
    r4 = read(mid)
    check("accepted (d'): a request of 0.0001 in this state is refused 400 and nothing changes", st == 400 and milli(r4["m_alloc"]) == free and gone("res010-d2"), required=False, status=st, alloc_milli=milli(r4["m_alloc"]))
    # when the placed pod's room is freed the pending one takes it
    c.apps.remove("res010-fill")
    time.sleep(20)
    pods = c.apps.pods("res010-d")
    r5 = read(mid)
    note("fill-removed", pods=[(p.state, p.machine_id) for p in pods], read=r5)
    check("after the filler is removed both pods of the app are placed (informational)", len(pods) == 2 and all(p.machine_id == mid for p in pods), required=False,
          states=[(p.state, p.machine_id) for p in pods], alloc_milli=milli(r5["m_alloc"]))
    secs, back = remove_and_wait(mid, "res010-d", 0)
    check("everything removed: allocated returns to exactly 0", secs is not None and back["m_alloc"] == 0, seconds=secs, read=back)
    RESULTS["meta"]["uptime_end"] = load()
    save()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    say(f"required checks failed: {len(bad)} of {sum(1 for x in RESULTS['checks'] if x['required'])}")
    for x in bad:
        say("  FAIL " + x["check"])
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        rc = main()
    finally:
        save()
    sys.exit(rc)
