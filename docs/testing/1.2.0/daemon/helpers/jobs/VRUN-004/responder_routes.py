#!/usr/bin/env python3
"""VRUN-004: the whole v3 route table against the "Responder attempt" row of the authorization oracle.

`VDEP-005/routes.py` lists every operation of the daemon's v3 router (83 method/route/verb entries and the
unrouted operations) with the roles the frozen oracle allows. VDEP-005 left the responder-attempt role to
this record. The credential here is the `NCA_API_KEY` of a live infrastructure attempt (read from the attempt's
container, never printed), for each of the three responder families:

    provisioning (capacity.needed), storage (volume.*), idle handling (machine.idle)

Oracle row: "Subset of infrastructure authority for its active request. Provisioning can invite workers, idle
handling can drain/remove its worker, storage may answer only its request. Revoke at attempt end or lost
authority." Expectations written from that sentence and the "Infrastructure key" row (never from the daemon's
gate):

  deny    every operation the infrastructure key itself may not do; every infrastructure write outside the
          family's own statement (an invite or confirmation by a storage or idle attempt, a drain or removal by a
          provisioning or storage attempt, a reply to another request); the local-socket routes: 403.
  auth    GET /v3/info (the handshake, which the SDK performs first): 200; the family's own writes sent with a
          harmless body (invite with an invalid label: 400, confirm of an unknown token: 404): not 401 or 403.
  either  the remaining infrastructure reads (a subset may be withheld): 200 or 403, and the answer is recorded.

Side effects: the durable state (every table except the clock-driven ones that change on an idle fixture, which
are measured first and listed) is digested around every request; a refusal must leave it unchanged. Then the
family's own effective writes run once (real invite and confirmation; the reply to its own volume request; the
drain and removal of the idle worker, last), and refusals of the real targets (a controller, the worker) are
checked before them. The same keys are sent to the worker's own TLS listener (83 requests each, all 403).
"""

import json
import random
import ssl
import sys
import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume

import matrix
import routes
from callbacks import poll
from protected import check_keys
from v3_fixture import IMAGE, VOTERS, WORK, Http, code, emit, key_for, local, sdk
from vrun4_lib import (MACHINES, RECORDED, Rec, alloc_pods, attempt_of, canaries_of, env_of, fingerprint,
                       remove_job, token_id_of)

LOOP = ["sh", "-c", "while [ ! -e /tmp/vrun4-exit ]; do sleep 1; done"]
SEED = 3189
AUTH_STATUS = {200, 201, 202, 400, 404}
FAMILY_WRITES = {
    "capacity": {"POST /v3/machines:invite", "POST /v3/tokens/{}:confirm"},
    "idle": set(),     # its own machine is real; the drain and removal of it are the final effective step
    "volume": set(),   # its own request is real; the reply to it is an effective step
}


def expectation(entry, family):
    if entry.local or "infrastructure" not in entry.allowed:
        return "deny", {403}
    if entry.key == "GET /v3/info":
        return "auth", {200}
    if entry.method == "GET":
        return "either", {200, 403}
    if entry.key in FAMILY_WRITES[family]:
        return "auth", AUTH_STATUS
    return "deny", {403}


def quiet_tables(admin, node):
    """Tables that change by themselves on this fixture while the attempts run (measured, then not compared)."""
    first = matrix.table_digests(admin, node)
    time.sleep(12)
    second = matrix.table_digests(admin, node)
    return sorted(t for t in first if first[t] != second[t] and t in matrix.STATE)


def digest(admin, node, ignore):
    tables = tuple(t for t in matrix.STATE if t not in ignore)
    return matrix.state_digest(admin, node, tables)


def attempt_key(job):
    found = attempt_of(job)
    if not found:
        return None
    pod, run, number = found
    env = env_of(pod)
    return {"key": env["NCA_API_KEY"], "event": json.loads(env["NCA_EVENT"]), "node": pod["node"], "run": run,
            "attempt": number}


def main():
    admin = Rec("m2")
    admin_key = key_for()
    prefix = f"rr-{uuid4().hex[:6]}"
    workload = {"image": IMAGE, "reserved_cpu": 0.1, "reserved_memory": "32Mi", "stop_timeout": "1s"}
    jobs = {"capacity": f"{prefix}-prov", "volume": f"{prefix}-vol"}
    cluster = sdk()
    canaries = [admin_key]
    keys = {}
    disk = f"{prefix}-disk"
    try:
        cluster.deploy(Job(jobs["capacity"], on=["capacity.needed"], infrastructure=True, timeout="25m",
                           command=LOOP, **workload),
                       Job(jobs["volume"], on=["volume.*"], infrastructure=True, timeout="25m", command=LOOP,
                           **workload))
        cluster.deploy(App(f"{prefix}-short", port=None, command=["sleep", "1800"],
                           requires={"vrun4-no-machine": "x"}, **workload))
        cluster.deploy(App(disk, port=None, command=["sleep", "1800"],
                           volumes={"/data": Volume("disk", type="persistent", size="64Mi")}, **workload))
        keys["capacity"] = poll(lambda: attempt_key(jobs["capacity"]), 150)
        keys["volume"] = poll(lambda: attempt_key(jobs["volume"]), 60)
        keys["idle"] = poll(lambda: attempt_key("vrun4-idle"), 480)
        for family, item in keys.items():
            canaries += canaries_of(item["key"])
            emit("attempt", family=family, event=item["event"]["type"], machine=item["node"], run=item["run"],
                 attempt=item["attempt"], key_fingerprint=fingerprint(item["key"]),
                 token_id=token_id_of(item["key"]))
        request = keys["volume"]["event"]["data"]["request_id"]
        idle_machine = keys["idle"]["event"]["data"]["machine_id"]
        emit("targets", volume_request=request, idle_machine=idle_machine)

        entries = [e for e in routes.build_entries() if e.template != "/v3/join"]
        problems = routes.coverage(routes.build_entries())
        emit("route table", entries=len(entries), unrouted=len(routes.UNROUTED), coverage_problems=problems)
        assert not problems
        ghost = routes.ghost_targets()
        ghost.app_obj = App(f"{prefix}-ghost", image=IMAGE, scale=0)
        ghost.machine = "0000000000000003"   # reads of the real worker; writes use the ghost id below
        ghost_write = routes.ghost_targets()
        ghost_write.app_obj = ghost.app_obj

        node = "m2"
        ignore = quiet_tables(admin, node)
        emit("tables that change by themselves on this fixture, excluded from the comparison", tables=ignore)
        failures, counts = [], {}
        rng = random.Random(SEED)
        for family, item in keys.items():
            callers = {n: Rec(n, item["key"], tls_key=admin_key) for n in VOTERS}
            tally = {"deny": 0, "auth": 0, "either": 0, "unrouted": 0}
            either = {}
            work = list(entries)
            rng.shuffle(work)
            start = digest(admin, node, ignore)
            for entry in work:
                kind, wanted = expectation(entry, family)
                target = ghost if entry.method == "GET" else ghost_write
                body_fn = entry.noop_body if (kind == "auth" and entry.noop_body) else entry.body
                path = entry.path(target)
                body = body_fn(target) if body_fn else None
                voter = rng.choice(VOTERS)
                before = digest(admin, node, ignore)
                status, reply, request_id = callers[voter].call(entry.method, path, body)
                after = digest(admin, node, ignore)
                check_keys(reply, canaries)
                ok = status in wanted and before == after
                if kind == "either":
                    either[entry.key] = status
                tally[kind] += 1
                emit("route", family=family, route=entry.key, kind=kind, voter=voter, expected=sorted(wanted),
                     observed=status, code=code(reply), unchanged=before == after, request_id=request_id)
                if not ok:
                    failures.append({"family": family, "route": entry.key, "expected": sorted(wanted),
                                     "observed": status, "unchanged": before == after})
            for method, path_fn, body in routes.UNROUTED:
                voter = rng.choice(VOTERS)
                status, reply, request_id = callers[voter].call(method, path_fn(ghost_write), body)
                check_keys(reply, canaries)
                tally["unrouted"] += 1
                emit("unrouted", family=family, method=method, path=path_fn(ghost_write), observed=status,
                     request_id=request_id)
                if status not in (401, 403, 404, 405):
                    failures.append({"family": family, "route": f"{method} {path_fn(ghost_write)}", "observed": status})
            end = digest(admin, node, ignore)
            emit("family table done", family=family, requests=sum(tally.values()), by_kind=tally,
                 state_unchanged=start == end, reads_withheld_or_served=either)
            if start != end:
                failures.append({"family": family, "error": "state changed over the whole table"})
            counts[family] = tally

        # real targets that the oracle denies to every attempt: a controller, and the worker for a non-idle attempt
        for family, item in keys.items():
            caller = Rec("m1", item["key"], tls_key=admin_key)
            before = digest(admin, node, ignore)
            cases = [("drain a controller", "POST", "machines/0000000000000001:drain", {}),
                     ("remove a controller", "DELETE", "machines/0000000000000001", None),
                     ("invite a controller", "POST", "machines:invite", {"role": "controller"})]
            if family != "idle":
                cases += [("drain the worker", "POST", "machines/0000000000000003:drain", {}),
                          ("remove the worker", "DELETE", "machines/0000000000000003", None)]
            if family == "volume":
                cases += [("answer another request", "POST", "volumes/vr-0000000000000001-v-0000000000000000:done", {})]
            for label, method, path, body in cases:
                status, reply, request_id = caller.call(method, path, body)
                check_keys(reply, canaries)
                emit("real target refusal", family=family, case=label, observed=status, code=code(reply),
                     request_id=request_id, state_unchanged=before == digest(admin, node, ignore))
                if status != 403:
                    failures.append({"family": family, "case": label, "observed": status})
            if before != digest(admin, node, ignore):
                failures.append({"family": family, "error": "state changed by real-target refusals"})

        # the worker's own TLS listener serves local endpoints only: every route, every attempt key, 403
        public_ca = local("m3", "sqlite3", "-readonly", "/var/lib/nca/local.db",
                          "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'worker_ca.pem'").stdout.decode()
        assert public_ca.startswith("-----BEGIN CERTIFICATE-----")
        total = refused = 0
        for family, item in keys.items():
            worker = Rec("m3", item["key"], tls_key=admin_key)
            worker.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            worker.context.load_verify_locations(cadata=public_ca)
            for entry in entries:
                target = ghost if entry.method == "GET" else ghost_write
                body = entry.body(target) if entry.body else None
                status, reply, request_id = worker.call(entry.method, entry.path(target), body)
                check_keys(reply, canaries)
                total += 1
                refused += status == 403 and code(reply) == "forbidden"
        emit("worker listener", requests=total, refused_403_forbidden=refused, keys=len(keys))
        if refused != total:
            failures.append({"error": "the worker listener answered something else than 403", "refused": refused,
                             "of": total})

        # effective writes, once: provisioning, storage, idle handling (last, it removes the worker)
        item = keys["capacity"]
        invite_http = Rec("m4", item["key"], tls_key=admin_key)
        status, invite, request_id = invite_http.call("POST", "machines:invite", {"role": "worker", "expires_in": 600000})
        assert status == 201, (status, code(invite))
        canaries += [invite["value"], *canaries_of(invite["value"])]
        confirm = invite_http.call("POST", f"tokens/{invite['id']}:confirm", {})
        emit("provisioning attempt: worker invite and its confirmation", invite_status=status, confirm_status=confirm[0],
             confirmed_active=confirm[1].get("active") if isinstance(confirm[1], dict) else None,
             invite_token_id=invite["id"], request_id=request_id)
        assert confirm[0] == 200 and confirm[1]["active"]
        assert admin.call("DELETE", f"tokens/{invite['id']}")[0] == 200

        item = keys["volume"]
        reply_http = Rec("m1", item["key"], tls_key=admin_key)
        status, reply, request_id = reply_http.call("POST", f"volumes/{request}:failed",
                                                    {"message": "VRUN-004 own-request control"})
        volume = admin.ok("GET", f"volumes?app_id={disk}")["items"]
        emit("storage attempt: answer to its own request", status=status, reply=reply,
             volume_state=volume[0]["state"] if volume else "removed", request_id=request_id)
        assert status == 200

        item = keys["idle"]
        idle_http = Rec("m4", item["key"], tls_key=admin_key)
        read = idle_http.call("GET", f"machines/{idle_machine}")
        started = idle_http.call("POST", f"machines/{idle_machine}:drain", {})
        emit("idle attempt: drain of its own worker", read_status=read[0], drain_status=started[0],
             drain_code=code(started[1]), machine=idle_machine)
        assert started[0] in (200, 202), started
        done = poll(lambda: (s := idle_http.call("GET", f"machines/{idle_machine}/drain"))[0] == 200
                    and s[1].get("state") in ("completed", "drained") and s[1], 120)
        removed = idle_http.call("DELETE", f"machines/{idle_machine}")
        emit("idle attempt: removal of its own worker", drain_state=done.get("state"), remove_status=removed[0],
             removed=removed[1].get("removed") if isinstance(removed[1], dict) else None)
        assert removed[0] == 200
        emit("summary", failures=len(failures), first_failures=failures[:10], by_family=counts)
        assert not failures, failures[:5]
    finally:
        remove_job(admin, jobs["capacity"])
        admin.call("DELETE", f"apps/{prefix}-short")
        admin.call("DELETE", f"apps/{disk}")
        for item in admin.call("GET", f"volumes?app_id={disk}")[1].get("items", []):
            admin.call("POST", f"volumes/{item['request_id']}:failed", {"message": "fixture cleanup"})
        poll(lambda: not admin.ok("GET", f"volumes?app_id={disk}")["items"], 40)
        remove_job(admin, jobs["volume"])
        cluster.close()
        WORK.joinpath("responder-routes-canaries.json").write_text(json.dumps(
            [fingerprint(c) for c in canaries]))
        emit("cleanup", prefix=prefix, recorded_answers=len(RECORDED))


if __name__ == "__main__":
    main()
