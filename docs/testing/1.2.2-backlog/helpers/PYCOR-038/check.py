#!/usr/bin/env python3
"""PYCOR-038: a rejected batch commits nothing (Python SDK 1.2.2, admin API v3).

    LIVE_PREFIX=nca-bl-pycor038 LIVE_SUBNET_PREFIX=172.31.249 python3 check.py [--out DIR] [--part local|live|all]

The SDK under test is $NCA_SDK_SRC, default ``sdk/python/src`` of this clone. The expectations, the defect list and the
reading of ``expected_revision`` were written before the first run: ``expectations.md`` in this directory.

Parts
  local   a scripted HTTPS endpoint (``helpers/shared/endpoint.py``): L (17 local defects, 0 requests, 0 connections),
          S1 (a batch of 3 is one request), S2 (a rejected batch is one request, mapped error and path kept).
  live    the Docker cluster of ``~/nca123/bin/live`` (3 controllers m1, m2, m4 and 1 worker m3): D1..D6 (6 defect kinds,
          a batch of 3 with the defect in the second, snapshots before, right after and 15 s after) and R (10 rounds of
          two clients on two controllers, previews of two different batches on the same 3 new ids, committed together).
Exit 0 when every judged line holds.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import endpoint as E  # noqa: E402

nca = E.use_sdk()

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=None)
ap.add_argument("--part", default="all", choices=("local", "live", "all"))
ARGS = ap.parse_args()
OUT = ARGS.out
LOG = open(os.path.join(OUT, "run.log"), "w") if OUT and os.path.isdir(OUT) else None
CHECKS: list[tuple[str, str, bool]] = []  # (group, name, held)


def say(text: str) -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def check(group: str, name: str, held: bool, detail: object = "") -> bool:
    CHECKS.append((group, name, bool(held)))
    say(f"{'ok  ' if held else 'FAIL'} {name}" + (f"  [{detail}]" if detail != "" else ""))
    return bool(held)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def tree_hash() -> str:
    pkg = os.path.dirname(os.path.realpath(nca.__file__))
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = os.path.join(dirpath, name)
                h.update(os.path.relpath(path, pkg).encode() + b"\0")
                with open(path, "rb") as fh:
                    h.update(fh.read() + b"\0")
    return h.hexdigest()


def canon(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def describe(exc: BaseException | None) -> str:
    if exc is None:
        return "no exception"
    return f"{type(exc).__name__}: {str(exc)[:160]}"


# ================================================================ local part

DEPLOYMENT = {"id": "d-1", "kind": "batch", "resource_id": "app/a,job/j,app/c", "app_id": None, "revision": 7,
              "action": "created", "changes": []}
PREVIEW = {"changes": [], "resolved_images": {}, "review_token": "tok"}


def writes(ep: E.Endpoint) -> list:
    return [r for r in ep.log if r.path != "/v3/info"]


def local_part() -> None:
    say("== local part: scripted endpoint")
    A = nca.App
    a, b, c = A("a", image="nginx"), A("b", image="nginx"), A("c", image="nginx")
    a2 = A("a", image="nginx", env={"V": "2"})
    j, j2 = nca.Job("j", image="busybox", command=["true"]), nca.Job("j", image="busybox", command=["false"])
    s1 = nca.PriceSheet(currency="EUR", basis="used", rules=[nca.Price(cpu_core_hour="0.04")])
    s2 = nca.PriceSheet(currency="EUR", basis="used", rules=[nca.Price(cpu_core_hour="0.05")])
    w = nca.Webhook("w", url="https://hooks.example.com/n", events=["app.*"], secret=nca.Secret("k"))
    w2 = nca.Webhook("w", url="https://hooks.example.com/m", events=["app.*"], secret=nca.Secret("k"))

    ep = E.Endpoint(names=["cluster.example.com"])
    ep.start()
    try:
        ep.on("POST", "/v3/deploy", E.ok(DEPLOYMENT))
        ep.on("GET", "/v3/cluster/status", E.ok({"id": "c", "name": "n", "revision": 6, "leader_id": "1", "voter_ids": ["1"],
                                                 "quorum_available": True, "machine_count": 1, "app_count": 1, "pod_count": 1}))
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            cases = [
                ("same object twice [a, b, a]", lambda: cluster.deploy(a, b, a), "resources[2]"),
                ("two apps one id [a, a2, c]", lambda: cluster.deploy(a, a2, c), "resources[1]"),
                ("two jobs one id [a, j, j2]", lambda: cluster.deploy(a, j, j2), "resources[2]"),
                ("two price sheets [a, s1, s2]", lambda: cluster.deploy(a, s1, s2), "resources[2]"),
                ("two webhooks one id [a, w, w2]", lambda: cluster.deploy(a, w, w2), "resources[2]"),
                ("a dict as second resource", lambda: cluster.deploy(a, {"id": "b"}, c), "resources[1]"),
                ("None as second resource", lambda: cluster.deploy(a, None, c), "resources[1]"),
                ("no resource", lambda: cluster.deploy(), "resources"),
                ("adopt with a repeated id", lambda: cluster.deploy(a, b, adopt=["x", "x"]), "adopt[1]"),
                ("adopt with a bad id", lambda: cluster.deploy(a, b, adopt=["Bad Id"]), "adopt[0]"),
                ("refresh_images a string", lambda: cluster.deploy(a, b, refresh_images="yes"), "refresh_images"),
                ("dry_run a string", lambda: cluster.deploy(a, b, dry_run="no"), "dry_run"),
                ("invalid spec: empty image, second of 3", lambda: cluster.deploy(a, A("b", image=""), c), None),
                ("invalid spec: id Bad_ID, second of 3", lambda: cluster.deploy(a, A("Bad_ID", image="nginx"), c), None),
                ("invalid spec: port 70000, second of 3", lambda: cluster.deploy(a, A("b", image="nginx", port=70000), c), None),
                ("invalid spec: scale -1, second of 3", lambda: cluster.deploy(a, A("b", image="nginx", scale=-1), c), None),
            ]
            for name, call, want_path in cases:
                ep.clear()
                ep.on("POST", "/v3/deploy", E.ok(DEPLOYMENT))
                failed0 = ep.failed_connections
                exc = None
                try:
                    call()
                except BaseException as e:  # noqa: BLE001 - the type is judged below
                    exc = e
                held = type(exc) is nca.ValidationError and len(ep.log) == 0 and ep.failed_connections == failed0
                check("L", f"L {name}: ValidationError, 0 requests, 0 connections", held,
                      f"{describe(exc)}; path {getattr(exc, 'path', None)!r}; requests {len(ep.log)}; wanted path {want_path}")
            # a Preview passed with another resource: the preview itself is a request, nothing after it is
            ep.clear()
            ep.on("POST", "/v3/deploy", E.ok(PREVIEW))
            p = cluster.deploy(a, b, dry_run=True)
            ep.clear()
            ep.on("POST", "/v3/deploy", E.ok(DEPLOYMENT))
            exc = None
            try:
                cluster.deploy(p, a)
            except BaseException as e:  # noqa: BLE001
                exc = e
            check("L", "L a Preview with another resource: ValidationError, 0 requests after the preview",
                  type(exc) is nca.ValidationError and len(ep.log) == 0, f"{describe(exc)}; requests {len(ep.log)}")

            # S1: a valid batch of 3 is one request
            ep.clear()
            ep.on("POST", "/v3/deploy", E.ok(DEPLOYMENT))
            batch = [a, j, c]
            d = cluster.deploy(*batch)
            posts = [r for r in writes(ep) if r.method == "POST" and r.path == "/v3/deploy"]
            body = json.loads(posts[0].body) if posts else {}
            sent = [(r.get("kind"), r.get("spec")) for r in body.get("resources", [])]
            want = [(k, json.loads(json.dumps(x.to_dict()))) for k, x in (("app", a), ("job", j), ("app", c))]
            check("S1", "S1 a batch of 3 is exactly 1 request (POST /v3/deploy), 3 resources in the order passed, specs as to_dict()",
                  len(writes(ep)) == 1 and len(posts) == 1 and sent == want and d.revision == 7,
                  f"requests {[f'{r.method} {r.path}' for r in writes(ep)]}; resources {[k for k, _ in sent]}")

            # S2: a rejection of the one request, mapped, path kept, no other request
            for status, code, cls, path in ((400, "invalid", nca.ValidationError, "resources[1].env.TOKEN"),
                                            (409, "conflict", nca.ConflictError, "resources[1].routes[0]")):
                ep.clear()
                ep.on("POST", "/v3/deploy", E.ok({"error": {"code": code, "message": f"{path}: refused", "path": path,
                                                             "request_id": "req_1"}}, status=status))
                exc = None
                try:
                    cluster.deploy(a, b, c)
                except BaseException as e:  # noqa: BLE001
                    exc = e
                check("S2", f"S2 answer {status} {code}: {cls.__name__}, path {path!r}, 1 write request",
                      type(exc) is cls and getattr(exc, "path", None) == path and len(writes(ep)) == 1,
                      f"{describe(exc)}; write requests {len(writes(ep))}")
    finally:
        ep.stop()


# ================================================================ live part

TAG = os.urandom(2).hex()
SNAPSHOTS: list[dict] = []


def ID(name: str) -> str:
    return f"p38{TAG}-{name}"


def live_part() -> None:
    import live

    say(f"== live part: cluster {live.PREFIX}, subnet {live.SUBNET}.x, tag {TAG}; load {load()}")
    image = f"{live.SUBNET}.29:5000/live/busybox:stable"
    sleep = ["sh", "-c", "exec sleep 3600"]
    domain = f"own-{TAG}.nca-test.example"
    controllers = ["m1", "m2", "m4"]
    key = live.api_key()
    clients: dict[str, object] = {}

    def client(m: str, fresh: bool = False):
        if fresh or m not in clients:
            clients[m] = nca.Cluster(f"https://{live.ip_of(m)}:7400", api_key=key, timeout="60s")
        return clients[m]

    def mk(name: str, **kw):
        base = dict(image=image, command=sleep, port=None, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s")
        base.update(kw)
        return nca.App(ID(name), **base)

    def mkjob(name: str, **kw):
        base = dict(image=image, command=["true"], reserved_cpu=0.05, reserved_memory="16Mi")
        base.update(kw)
        return nca.Job(ID(name), **base)

    def snapshot(cl, app_ids: list[str], job_ids: list[str]) -> dict:
        apps = sorted((x.id, getattr(x, "version", None), canon(x.to_dict())) for x in cl.apps.list())
        jobs = sorted((x.id, getattr(x, "version", None), canon(x.to_dict())) for x in cl.jobs.list())
        snap = {"apps": apps, "jobs": jobs, "revision": cl.status().revision, "history": {}, "pods": {}, "runs": {}}
        for i in sorted(app_ids):
            try:
                snap["history"][i] = len(cl.apps.history(i))
            except nca.NotFoundError:
                snap["history"][i] = "absent"
            try:
                snap["pods"][i] = sorted(p.id for p in cl.apps.pods(i))
            except nca.NotFoundError:
                snap["pods"][i] = "absent"
        for i in sorted(job_ids):
            try:
                snap["runs"][i] = len(cl.jobs.runs.list(i))
            except nca.NotFoundError:
                snap["runs"][i] = "absent"
        return snap

    def digest(snap: dict) -> str:
        return hashlib.sha256(canon(snap).encode()).hexdigest()[:12]

    def summary(snap: dict) -> str:
        pods = sum(len(v) for v in snap["pods"].values() if isinstance(v, list))
        return (f"revision {snap['revision']}, {len(snap['apps'])} apps, {len(snap['jobs'])} jobs, "
                f"history lengths {sorted(v for v in snap['history'].values() if v != 'absent')}, {pods} pods, sha {digest(snap)}")

    created_ids: set[str] = set()
    try:
        # ---------------------------------------------------------------- baseline
        c1 = client("m1")
        base_apps = [mk("e1"), mk("e2"), mk("e3"), mk("e4"),
                     mk("own", port=8080, command=["sh", "-c", "mkdir -p /www; exec httpd -f -p 8080 -h /www"],
                        routes=[nca.Route(domain, https=False)])]
        base_job = mkjob("j1")
        t0 = time.monotonic()
        d = c1.deploy(*base_apps, base_job)
        d.wait_ready(timeout="5m")
        say(f"baseline: revision {d.revision}, 5 apps ready and 1 job, {time.monotonic() - t0:.1f} s; machines "
            f"{c1.status().machine_count}, voters {len(c1.status().voter_ids)}; load {load()}")
        check("setup", "setup: baseline of 5 apps and 1 job deployed and ready, 3 voters",
              len(c1.status().voter_ids) == 3 and len(c1.apps.list()) == 5 and len(c1.jobs.list()) == 1)
        base_ids = [ID(n) for n in ("e1", "e2", "e3", "e4", "own")]

        # ---------------------------------------------------------------- D1..D6
        kinds = [
            ("D1 missing secret in env", "m1", nca.ValidationError,
             lambda: [mk("d1a", env={"V": "d1"}), mk("e1", env={"TOKEN": nca.Secret(f"p38-missing-{TAG}")}),
                      mkjob("d1j", command=["echo", "d1"])], 1, False),
            ("D2 (domain, path) in use", "m2", nca.ConflictError,
             lambda: [mk("e2", env={"V": "d2"}), mk("d2b", port=8080, routes=[nca.Route(domain, https=False)]),
                      mk("d2c", env={"V": "d2"})], 1, False),
            ("D3 stale expected_revision (a touched resource since the preview)", "m4", nca.ConflictError,
             lambda: [mk("d3a", env={"V": "d3"}), mk("e3", env={"V": "d3"}), mkjob("j1", command=["echo", "d3"])], 1, True),
            ("D4 image that does not exist", "m1", nca.ValidationError,
             lambda: [mk("d4a", env={"V": "d4"}), mk("d4b", image=f"{live.SUBNET}.29:5000/live/nca-no-such-image-{TAG}:1"),
                      mk("e4", env={"V": "d4"})], 1, False),
            ("D5 connects_to names an app that does not exist", "m2", nca.ValidationError,
             lambda: [mk("d5a", env={"V": "d5"}), mk("d5b", connects_to=[f"no-such-app-{TAG}"]), mk("e1", env={"V": "d5"})], 1, False),
            ("D6 job answering capacity.needed without a machine scale", "m4", nca.ValidationError,
             lambda: [mk("d6a", env={"V": "d6"}), mkjob("d6j", on=["capacity.needed"], infrastructure=True),
                      mk("e2", env={"V": "d6"})], 1, False),
        ]
        for n, (name, wm, want_cls, build, bad, stale) in enumerate(kinds):
            tag = name.split()[0]
            rm = controllers[(controllers.index(wm) + 1) % 3]
            writer, reader = client(wm), client(rm)
            batch = build()
            ids = [r.id for r in batch]
            new_ids = [r.id for r in batch if r.id not in base_ids and r.id != ID("j1")]
            old_ids = [r.id for r in batch if r.id in base_ids or r.id == ID("j1")]
            job_ids = [r.id for r in batch if isinstance(r, nca.Job)] + [ID("j1")]
            app_ids = sorted(set(base_ids + [r.id for r in batch if isinstance(r, nca.App)]))
            created_ids.update(ids)
            say(f"-- {name}: write on {wm}, reads on {wm} then {rm}; batch {ids}; defect in {ids[bad]}; load {load()}")
            preview = None
            if stale:
                preview = writer.deploy(*batch, dry_run=True)
                touch = writer.deploy(mk("e3", env={"V": "touched"}))
                touch.wait_ready(timeout="3m")
                say(f"   preview taken, then {ids[bad]} changed by another write (revision {touch.revision}), ready")
            s0 = snapshot(writer, app_ids, job_ids)
            say(f"   S0 {summary(s0)}")
            exc = None
            result = None
            t1 = time.monotonic()
            try:
                result = writer.deploy(preview) if stale else writer.deploy(*batch)
            except BaseException as e:  # noqa: BLE001
                exc = e
            took = time.monotonic() - t1
            say(f"   call: {describe(exc) if exc else 'returned ' + str(result)[:120]} after {took:.2f} s; path {getattr(exc, 'path', None)!r}")
            check("D", f"{tag} the call raises exactly {want_cls.__name__}", type(exc) is want_cls, describe(exc))
            n_path = (getattr(exc, "path", None) or "").startswith("resources[1]")
            n_id = ids[bad] in str(exc)
            check("D", f"{tag} the error names the offending resource (path resources[1]: {n_path}; id {ids[bad]} in the message: {n_id})",
                  n_path or n_id, str(exc)[:200])
            s1 = snapshot(writer, app_ids, job_ids)
            say(f"   S1 {summary(s1)}")
            check("D", f"{tag} apps.list(), jobs.list(), revision, history lengths, pod ids and runs right after: identical to before",
                  canon(s1) == canon(s0), "equal" if canon(s1) == canon(s0) else diff(s0, s1))
            time.sleep(15)
            s2 = snapshot(reader, app_ids, job_ids)
            say(f"   S2 (15 s later, read on {rm}) {summary(s2)}")
            check("D", f"{tag} the same 15 s later, read on another controller", canon(s2) == canon(s0),
                  "equal" if canon(s2) == canon(s0) else diff(s0, s2))
            present = {x[0] for x in s2["apps"]} | {x[0] for x in s2["jobs"]}
            absent_ok = all(i not in present for i in new_ids) and all(s2["history"].get(i, "absent") == "absent"
                                                                       for i in new_ids if i in app_ids)
            check("D", f"{tag} the new ids {new_ids} are in neither list and have no history", absent_ok,
                  sorted(i for i in new_ids if i in present))
            same_old = all(s2["history"].get(i) == s0["history"].get(i) for i in old_ids if i in app_ids) and \
                {x for x in s2["apps"] if x[0] in old_ids} == {x for x in s0["apps"] if x[0] in old_ids} and \
                {x for x in s2["jobs"] if x[0] in old_ids} == {x for x in s0["jobs"] if x[0] in old_ids}
            check("D", f"{tag} the changed ids {old_ids} keep their declaration, version and history length", same_old)
            SNAPSHOTS.append({"kind": tag, "writer": wm, "reader": rm, "batch": ids, "s0": s0, "s1": s1, "s2": s2,
                              "error": describe(exc), "path": getattr(exc, "path", None)})
            # a partial result of a failing product or control is put back by the final cleanup (by id), not here

        # ---------------------------------------------------------------- rounds
        say(f"-- rounds: 10 rounds of two clients; load {load()}")
        pairs = [("m1", "m2"), ("m2", "m4"), ("m4", "m1")]
        third = client("m1")
        wins = {"X": 0, "Y": 0}
        round_rows = []
        for n in range(10):
            pm = pairs[n % 3]
            ids = [ID(f"r{n}a"), ID(f"r{n}b"), ID(f"r{n}c")]
            created_ids.update(ids)

            def batch_of(label: str):
                env = {"BATCH": label}
                cmd = ["sh", "-c", f"echo {label}; exec sleep 3600"]
                return [nca.App(ids[0], image=image, command=cmd, env=env, port=None, reserved_cpu=0.05,
                                reserved_memory="16Mi", stop_timeout="1s"),
                        nca.App(ids[1], image=image, command=cmd, env=env, port=None, reserved_cpu=0.05,
                                reserved_memory="16Mi", stop_timeout="1s"),
                        nca.Job(ids[2], image=image, command=["echo", label], env=env, reserved_cpu=0.05,
                                reserved_memory="16Mi")]

            batches = {"X": batch_of("X"), "Y": batch_of("Y")}
            r0 = third.status().revision
            mid: list[int] = []
            barrier = threading.Barrier(2, action=lambda: mid.append(third.status().revision))
            results: dict[str, tuple] = {}

            def work(label: str, m: str) -> None:
                cl = client(m, fresh=True)
                try:
                    p = cl.deploy(*batches[label], dry_run=True)
                except BaseException as e:  # noqa: BLE001
                    results[label] = ("preview-error", e, time.monotonic())
                    try:
                        barrier.wait(timeout=60)
                    except threading.BrokenBarrierError:
                        pass
                    return
                try:
                    barrier.wait(timeout=60)
                except threading.BrokenBarrierError:
                    results[label] = ("barrier", None, time.monotonic())
                    return
                try:
                    results[label] = ("ok", cl.deploy(p), time.monotonic())
                except BaseException as e:  # noqa: BLE001
                    results[label] = ("err", e, time.monotonic())

            threads = [threading.Thread(target=work, args=("X", pm[0])), threading.Thread(target=work, args=("Y", pm[1]))]
            for t in threads:
                t.start()
            for t in threads:
                t.join(180)
            time.sleep(1)
            oks = [k for k, v in results.items() if v[0] == "ok"]
            errs = {k: v[1] for k, v in results.items() if v[0] != "ok"}
            winner = oks[0] if len(oks) == 1 else None
            exactly = len(oks) == 1 and len(errs) == 1 and all(type(e) is nca.ConflictError for e in errs.values())
            r1 = third.status().revision
            apps_now = {x.id: x for x in third.apps.list() if x.id in ids}
            jobs_now = {x.id: x for x in third.jobs.list() if x.id in ids}
            present = set(apps_now) | set(jobs_now)
            origin = None
            if winner:
                def fp(x) -> str:  # what differs between the two batches: env and command
                    return canon({"env": {k: str(v) for k, v in dict(x.env).items()}, "command": list(x.command or ())})
                want_specs = {x.id: fp(x) for x in batches[winner]}
                got = {**{i: fp(x) for i, x in apps_now.items()}, **{i: fp(x) for i, x in jobs_now.items()}}
                origin = got == want_specs
                wins[winner] += 1
            hist = []
            for i in ids[:2]:
                try:
                    hist.append(len(third.apps.history(i)))
                except nca.NotFoundError:
                    hist.append("absent")
            skew = abs(results["X"][2] - results["Y"][2]) if len(results) == 2 else float("nan")
            say(f"   round {n}: clients {pm[0]} (X) and {pm[1]} (Y), r={r0}; results "
                f"{ {k: (v[0], describe(v[1]) if v[0] != 'ok' else f'revision {v[1].revision}') for k, v in results.items()} }; "
                f"revision after previews {mid}, after {r1}; present {sorted(present)}; history {hist}; "
                f"end-of-commit skew {skew * 1000:.0f} ms; load {load()}")
            check("R", f"R{n} exactly 1 call returns a Deployment and the other raises exactly ConflictError", exactly,
                  {k: v[0] for k, v in results.items()})
            check("R", f"R{n} previews wrote nothing (revision {r0} before, {mid} after both previews)", mid == [r0])
            check("R", f"R{n} a, b and c all exist and each equals the winner's declaration (one batch, winner {winner})",
                  bool(winner) and present == set(ids) and origin is True, sorted(present))
            check("R", f"R{n} the revision is r+1 = {r0 + 1} and equals the winner's Deployment (after: {r1})",
                  winner is not None and r1 == r0 + 1 == results[winner][1].revision, r1)
            check("R", f"R{n} apps.history of a and b has length 1", hist == [1, 1], hist)
            round_rows.append({"round": n, "pair": pm, "r": r0, "results": {k: v[0] for k, v in results.items()},
                               "winner": winner, "after": r1, "present": sorted(present), "history": hist})
            for i in ids[:2]:
                try:
                    third.apps.remove(i)
                except nca.ContainerAppsError:
                    pass
            try:
                third.jobs.remove(ids[2])
            except nca.ContainerAppsError:
                pass
        say(f"   wins: X {wins['X']}, Y {wins['Y']}")
        SNAPSHOTS.append({"rounds": round_rows, "wins": wins})
    finally:
        # remove everything this run made, by id; a partial result of a failing build goes too
        try:
            cl = client("m1", fresh=True)
            left_apps = [x.id for x in cl.apps.list() if x.id.startswith(f"p38{TAG}-")]
            left_jobs = [x.id for x in cl.jobs.list() if x.id.startswith(f"p38{TAG}-")]
            for i in left_apps:
                try:
                    cl.apps.remove(i)
                except nca.ContainerAppsError as e:
                    say(f"cleanup: app {i}: {describe(e)}")
            for i in left_jobs:
                try:
                    cl.jobs.remove(i)
                except nca.ContainerAppsError as e:
                    say(f"cleanup: job {i}: {describe(e)}")
            say(f"cleanup: removed {len(left_apps)} apps and {len(left_jobs)} jobs of tag {TAG}")
        except Exception as e:  # noqa: BLE001
            say(f"cleanup failed: {describe(e)}")
        for cl in clients.values():
            try:
                cl.close()
            except Exception:  # noqa: BLE001
                pass


def diff(a: dict, b: dict) -> str:
    out = []
    for k in a:
        if canon(a[k]) != canon(b.get(k)):
            if isinstance(a[k], dict):
                for kk in sorted(set(a[k]) | set(b[k])):
                    if canon(a[k].get(kk)) != canon(b[k].get(kk)):
                        out.append(f"{k}[{kk}]: {canon(a[k].get(kk))[:60]} -> {canon(b[k].get(kk))[:60]}")
            elif k in ("apps", "jobs"):
                ia, ib = {x[0] for x in a[k]}, {x[0] for x in b[k]}
                out.append(f"{k}: added {sorted(ib - ia)}, removed {sorted(ia - ib)}, "
                           f"changed {sorted(x[0] for x in a[k] if x not in b[k] and x[0] in ib)}")
            else:
                out.append(f"{k}: {a[k]} -> {b[k]}")
    return "; ".join(out)[:400]


def main() -> int:
    say(f"PYCOR-038 check; sdk {os.path.dirname(os.path.realpath(nca.__file__))}; tree sha256 {tree_hash()}")
    say(f"python {sys.version.split()[0]}; load {load()}; {time.strftime('%Y-%m-%d %H:%M:%S')}")
    for name, fn in (("local", local_part), ("live", live_part)):
        if ARGS.part in ("all", name):
            try:
                fn()
            except BaseException as e:  # noqa: BLE001
                tb = traceback.format_exc().splitlines()[-4:]
                check(name, f"the {name} part ran to its end", False, f"{describe(e)} | {' / '.join(t.strip() for t in tb)}")
    groups: dict[str, list[bool]] = {}
    for g, _n, held in CHECKS:
        groups.setdefault(g, []).append(held)
    bad = [n for _g, n, held in CHECKS if not held]
    say("summary: " + ", ".join(f"{g} {sum(v)}/{len(v)}" for g, v in groups.items()) +
        f"; {len(CHECKS) - len(bad)} of {len(CHECKS)} held; load {load()}")
    for n in bad:
        say(f"  FAILED: {n}")
    if OUT and os.path.isdir(OUT) and SNAPSHOTS:
        with open(os.path.join(OUT, "snapshots.json"), "w") as f:
            json.dump(SNAPSHOTS, f, indent=1, sort_keys=True)
    say("PASS: every line holds" if not bad else f"FAIL: {len(bad)} of {len(CHECKS)} lines failed")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
