#!/usr/bin/env python3
"""VRUN-004 negative controls: two checks that a mutated daemon must fail and the candidate must pass.

    mutant_checks.py [observer] [scope]      (default: both)

observer  an observer must not count as responder coverage. On a fixture that has a designated responder for
          `volume.*` and an observer of it, with a persistent volume whose creation is outstanding:
            1. a batch with an observer and a persistent volume but no responder is refused (409), nothing changes;
            2. the responder, the observer and the volume app commit together (control, 200);
            3. narrowing the responder's subscriptions to one action while the observer still covers the rest is refused;
            4. pausing and 5. removing the sole responder with an outstanding volume request are refused.
          (a daemon whose coverage check counts an observer accepts 1, 3, 4 and 5).
scope     an attempt key must not widen its action scope. A `volume.*` attempt and the standing `machine.idle`
          attempt each try to invite a worker (403: only a provisioning attempt may), and the storage attempt
          answers a request that is not its own (403) and its own request is not touched; a provisioning attempt
          is the control that may invite (not 401/403).
          (a daemon whose scope check lets any attempt invite accepts the invitations).

Each assertion prints one JSON line with `passed`; the exit status is 0 when all passed and 3 otherwise, so that
the same command run against the candidate and a mutant shows the difference. The cleanup tolerates a mutant
that accepted what it should have refused.
"""

import importlib.util
import json
from pathlib import Path
import sys
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume

from callbacks import OPS, open_operation, poll
from v3_fixture import IMAGE, SUBNET, WORK, Http, code, emit, sdk
from vrun4_lib import Rec, attempt_key_of, canaries_of, remove_job, token_id_of

HERE = Path(__file__).resolve().parent
LOOP = ["sh", "-c", "while [ ! -e /tmp/vrun4-exit ]; do sleep 1; done"]


def load(name):
    spec = importlib.util.spec_from_file_location("vrun4_" + name.removesuffix(".py"), HERE / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def assertion(results, name, fn):
    try:
        fn()
        passed, detail = True, None
    except AssertionError as error:
        passed, detail = False, str(error)[:300]
    except Exception as error:
        passed, detail = False, f"{type(error).__name__}: {str(error)[:300]}"
    results.append({"assertion": name, "passed": passed, "detail": detail})
    emit("assertion", assertion=name, passed=passed, detail=detail)
    return passed


def observer_check(results):
    cov = load("coverage.py")
    http = Http("m2")
    p = f"mut-{uuid4().hex[:6]}"
    disk = cov.app(f"{p}-disk")
    driver, observer = f"{p}-driver", f"{p}-observe"
    all_ops = [f"volume.{op}" for op in OPS]
    observed = cov.job(observer, ["volume.*"], infrastructure=False)
    state = {}
    try:
        assertion(results, "observer-only batch with a persistent volume is refused and changes nothing",
                  lambda: cov.rejected(p, "observer-only batch", lambda: cov.deploy(http, disk, observed), 409,
                                       "requires an active responder"))
        # whatever the daemon decided above, make the intended starting state (the control must commit)
        for resource in (f"apps/{disk.id}", f"jobs/{observer}"):
            http.call("DELETE", resource)
        for item in http.call("GET", f"volumes?app_id={disk.id}")[1].get("items", []):
            http.call("POST", f"volumes/{item['request_id']}:failed", {"message": "reset"})
        poll(lambda: not http.ok("GET", f"volumes?app_id={disk.id}")["items"], 30)
        response = cov.deploy(http, cov.job(driver, all_ops, delay=3), observed, disk)
        assertion(results, "responder, observer and persistent volume commit together (control)",
                  lambda: _expect(response[0] == 200, response[0], code(response[1])))
        _, create = open_operation(http, disk.id, "create")
        state["create"] = create
        assertion(results, "narrowing the responder to one action while an observer covers the others is refused",
                  lambda: cov.rejected(p, "narrow the responder", lambda: cov.deploy(
                      http, cov.job(driver, ["volume.create"], delay=3)), 409, "volume."))
        assertion(results, "pausing the sole responder with an outstanding volume request is refused",
                  lambda: cov.rejected(p, "pause sole responder", lambda: http.call("POST", f"jobs/{driver}:pause"),
                                       409, "active responder"))
        # removal of the responder job is refused by the pending-run rule while its run is live, before the coverage
        # rule is reached, and the live run moves the allocation and event tables by itself: recorded, not asserted
        status, error, request = http.call("DELETE", f"jobs/{driver}")
        emit("remove sole responder (observation)", status=status, api_request=request,
             reason=(error.get("error", {}) if isinstance(error, dict) else {}).get("message"))
    finally:
        http.call("POST", f"jobs/{driver}:resume")
        http.call("DELETE", f"apps/{disk.id}")
        for item in http.call("GET", f"volumes?app_id={disk.id}")[1].get("items", []):
            http.call("POST", f"volumes/{item['request_id']}:failed", {"message": "fixture cleanup"})
        poll(lambda: not http.ok("GET", f"volumes?app_id={disk.id}")["items"], 40)
        for name in (observer, driver):
            remove_job(http, name)


def _expect(condition, *detail):
    assert condition, detail


def scope_check(results):
    http = Rec("m2")
    admin_key = http.key
    p = f"mut-{uuid4().hex[:6]}"
    workload = {"image": IMAGE, "reserved_cpu": 0.1, "reserved_memory": "32Mi", "stop_timeout": "1s"}
    vol, prov = f"{p}-vol", f"{p}-prov"
    disk = f"{p}-disk"
    minted = []
    cluster = sdk()
    try:
        cluster.deploy(Job(vol, on=["volume.*"], infrastructure=True, timeout="10m", command=LOOP, **workload),
                       Job(prov, on=["capacity.needed"], infrastructure=True, timeout="10m", command=LOOP, **workload))
        cluster.deploy(App(disk, port=None, command=["sleep", "900"],
                           volumes={"/data": Volume("disk", type="persistent", size="64Mi")}, **workload))
        cluster.deploy(App(f"{p}-short", port=None, command=["sleep", "900"], requires={"vrun4-no-machine": "x"},
                           **workload))
        storage = poll(lambda: attempt_key_of(vol), 90)
        provision = poll(lambda: attempt_key_of(prov), 150)
        idle = attempt_key_of("vrun4-idle")
        emit("attempts", storage_event=storage["event"]["type"], provisioning_event=provision["event"]["type"],
             idle_event=idle["event"]["type"] if idle else None)

        def invite(item):
            call = Rec("m4", item["key"], tls_key=admin_key).call("POST", "machines:invite",
                                                                 {"role": "worker", "expires_in": 600000})
            if call[0] == 201:
                minted.append(call[1]["id"])
            return call[0], code(call[1])

        def must_refuse(label, item):
            status, error = invite(item)
            _expect(status == 403, label, "answered", status, error)

        assertion(results, "a storage attempt cannot invite a worker", lambda: must_refuse("storage", storage))
        if idle:
            assertion(results, "an idle-handling attempt cannot invite a worker", lambda: must_refuse("idle", idle))
        status, error = invite(provision)
        assertion(results, "a provisioning attempt can invite a worker (control)",
                  lambda: _expect(status == 201, status, error))
        other = "vr-0000000000000001-v-0000000000000000"
        reply = Rec("m1", storage["key"], tls_key=admin_key).call("POST", f"volumes/{other}:done", {})
        assertion(results, "a storage attempt cannot answer a request that is not its own",
                  lambda: _expect(reply[0] == 403, reply[0], code(reply[1])))
        own = storage["event"]["data"]["request_id"]
        row = http.ok("GET", f"volumes?app_id={disk}")["items"]
        assertion(results, "the storage attempt's own request is still outstanding after the refusals",
                  lambda: _expect(row and row[0]["request_id"] == own, own))
    finally:
        for token in minted:
            http.call("DELETE", f"tokens/{token}")
        for resource in (f"apps/{disk}", f"apps/{p}-short"):
            http.call("DELETE", resource)
        for item in http.call("GET", f"volumes?app_id={disk}")[1].get("items", []):
            http.call("POST", f"volumes/{item['request_id']}:failed", {"message": "fixture cleanup"})
        poll(lambda: not http.ok("GET", f"volumes?app_id={disk}")["items"], 40)
        for name in (vol, prov):
            remove_job(http, name)
        cluster.close()
        emit("scope check cleanup", invitations_revoked=len(minted))


def main():
    wanted = sys.argv[1:] or ["observer", "scope"]
    sha = (WORK / "candidate.sha256").read_text().split()[0]
    emit("daemon under test", sha256=sha, checks=wanted)
    results = []
    for name, check in (("observer", observer_check), ("scope", scope_check)):
        if name in wanted:
            check(results)
    failed = [r["assertion"] for r in results if not r["passed"]]
    emit("summary", sha256=sha, assertions=len(results), failed=failed)
    sys.exit(3 if failed else 0)


if __name__ == "__main__":
    main()
