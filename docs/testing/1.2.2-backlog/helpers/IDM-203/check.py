#!/usr/bin/env python3
"""IDM-203: run commands are safe under retry, on a live cluster of 3 controllers (Docker machines of ``~/nca123/bin/live``).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--seeds 20 | --seed-list 99] [--wave 5] [--out DIR]

The expectations are in ``expectations.md`` and were committed before the first run; this file only carries them out.
The admin key is read in memory from the live work directory and is never printed or written. Exit 0 when every
expectation of every seed holds.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import gzip
import hashlib
import http.client
import json
import os
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--seeds", type=int, default=20)
ap.add_argument("--seed-list", default=None, help="comma separated seeds instead of 1..N (a harness smoke test)")
ap.add_argument("--wave", type=int, default=5, help="seeds run at the same time")
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "IDM-203"))
ARGS = ap.parse_args()

import live  # noqa: E402
import endpoint as E  # noqa: E402

nca = E.use_sdk()
errors = nca.errors
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
LOCK = threading.Lock()
ROWS: list[dict] = []          # one row per expectation per seed
SEEDS: dict[int, dict] = {}    # raw data per seed
PROXY_LOG: list[dict] = []     # every request through a proxy
DOCKER: list[dict] = []        # container events of the machines
KEY = live.api_key()           # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())
CLUSTER_ID = None
LEADER = None
REGISTRY = f"{live.SUBNET}.29:5000"
IMAGE = f"{REGISTRY}/live/busybox:stable"
KW = dict(image=IMAGE, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="2s")
LONG = "trap 'exit 143' TERM; sleep 600 & wait"
CONTROLLERS = ["m1", "m2", "m4"]
CUTKINDS = ["zero", "head", "half"]
DROPPLAN: dict[str, list[str]] = {}   # job id -> the cut kind of its n-th key
CUT_KEYS: dict[str, dict] = {}        # (job id) -> {key: ordinal} of keys seen on the drop job


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def expect(seed, name, cond, detail=""):
    cond = bool(cond)
    with LOCK:
        ROWS.append(dict(seed=seed, name=name, ok=cond, detail=detail))
    say("OK" if cond else "FAIL", seed=seed, name=name, detail=detail)
    return cond


# ----------------------------------------------------------------------------------------------- direct reads
def rcall(machine, method, path, body=None, tries=4):
    last = None
    for _ in range(tries):
        try:
            c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=60)
            headers = {"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3", "Content-Type": "application/json"}
            c.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, (json.loads(data) if data else None)
        except (OSError, http.client.HTTPException) as e:
            last = e
            time.sleep(0.5)
    raise last


def get_run(machine, rid):
    st, js = rcall(machine, "GET", f"/v3/runs/{rid}")
    return js if st == 200 else None


def strip(js):
    return None if js is None else {k: v for k, v in js.items() if k != "usage"}


def list_all(machine, path):
    items, token = [], None
    while True:
        q = path + ("&" if "?" in path else "?") + "limit=1000" + (f"&page_token={urllib.parse.quote(token)}" if token else "")
        st, js = rcall(machine, "GET", q)
        if st != 200:
            raise RuntimeError(f"{path}: {st}")
        items += js["items"]
        token = js.get("next_page_token")
        if not token:
            return items


def runs_of(machine, job):
    return list_all(machine, f"/v3/runs?job_id={job}")


def wait_run(machine, rid, pred, timeout):
    deadline = time.monotonic() + timeout
    js = None
    while time.monotonic() < deadline:
        js = get_run(machine, rid)
        if js is not None and pred(js):
            return js
        time.sleep(0.25)
    return None


def mname(machine_id):
    return None if machine_id is None else "m" + str(int(machine_id, 16))


def inflight(intervals):
    """The largest number of intervals (start, end) open at the same time."""
    pts = sorted([(a, 1) for a, _ in intervals] + [(b, -1) for _, b in intervals], key=lambda p: (p[0], p[1]))
    best = cur = 0
    for _, d in pts:
        cur += d
        best = max(best, cur)
    return best


# ----------------------------------------------------------------------------------------------------- proxy
class Proxy:
    """A TLS-terminating proxy in front of one controller. Every request is forwarded with the admin key and logged
    (arrival, answer, key, status, run id of the answer). The first answer of each key of a ``sNN-drop`` trigger is
    read in full (the run is committed) and then cut: the client gets only the first bytes and a hang-up."""

    def __init__(self, machine):
        self.machine, self.host = machine, live.ip_of(machine)
        self.ep = E.Endpoint(cluster_id=CLUSTER_ID)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)

    def forward(self, request):
        t_in = time.time()
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + KEY
        conn = http.client.HTTPSConnection(self.host, live.ADMIN_PORT, context=CTX, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        finally:
            conn.close()
        key = request.header("Idempotency-Key")
        run_id = state = None
        if status in (200, 201) and body[:1] == b"{":
            try:
                answer = json.loads(body)
                run_id, state = answer.get("id"), answer.get("state")
            except ValueError:
                pass
        head = self.ep._head(status, back, {"Content-Length": str(len(body))})
        wire = head + body
        cut_at, kind = None, None
        m = re.fullmatch(r"/v3/jobs/(s\d\d-drop)/runs", request.path)
        if request.method == "POST" and m and status == 201:
            job = m.group(1)
            with LOCK:
                seen = CUT_KEYS.setdefault(job, {})
                first = key not in seen
                if first:
                    seen[key] = len(seen)
                ordinal = seen[key]
            if first:
                kind = DROPPLAN[job][ordinal]
                cut_at = {"zero": 0, "head": len(head), "half": len(head) + len(body) // 2}[kind]
        entry = dict(proxy=self.machine, method=request.method, path=request.path, key=key, t_in=t_in, status=status,
                     run_id=run_id, state=state, cut_kind=kind, cut_at=cut_at, of=len(wire),
                     body_sha=hashlib.sha256(body).hexdigest()[:16])
        entry["t_out"] = time.time()
        with LOCK:
            PROXY_LOG.append(entry)
        return E.cut(E.raw(wire), cut_at) if cut_at is not None else E.raw(wire)


# ----------------------------------------------------------------------------------------------- docker events
class DockerWatch:
    def __init__(self):
        self.procs = []

    def start(self):
        for m in ("m1", "m2", "m3", "m4"):
            p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--filter", "type=container",
                                  "--format", "{{json .}}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(p)
            threading.Thread(target=self._read, args=(m, p), daemon=True).start()

    def _read(self, m, p):
        for line in p.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            attrs = ev.get("Actor", {}).get("Attributes", {})
            name = attrs.get("name", "")
            if name.startswith("nca-_crons-s"):
                with LOCK:
                    DOCKER.append(dict(m=m, t=ev.get("timeNano", 0) / 1e9, action=ev.get("Action"), name=name,
                                       signal=attrs.get("signal"), exit_code=attrs.get("exitCode")))

    def stop(self):
        for p in self.procs:
            p.terminate()


# ------------------------------------------------------------------------------------------------------ a seed
def call_timed(fn):
    t0 = time.time()
    exc = None
    value = None
    try:
        value = fn()
    except Exception as e:  # noqa: BLE001
        exc = e
    return dict(value=value, exc=exc, t0=t0, t1=time.time())


def concurrent_calls(fns, rng):
    """Run the callables at the same moment (a barrier); the start order of the threads is drawn from the seed."""
    order = list(range(len(fns)))
    rng.shuffle(order)
    barrier = threading.Barrier(len(fns))
    out = [None] * len(fns)

    def one(i):
        barrier.wait()
        out[i] = call_timed(fns[i])

    threads = [threading.Thread(target=one, args=(i,)) for i in order]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out, order


def run_seed(seed, proxies):
    rng = random.Random(seed)
    tag = f"s{seed:02d}"
    jobs = {k: f"{tag}-{k}" for k in ("drop", "conc", "long", "ok", "bad")}
    ctl_order = rng.sample(CONTROLLERS, 3)
    data = dict(seed=seed, ctl_order=ctl_order, leader=LEADER, jobs=jobs)
    SEEDS[seed] = data
    clients = [nca.Cluster(proxies[ctl_order[i % 3]].ep.url, api_key=proxies[ctl_order[i % 3]].ep.api_key) for i in range(5)]
    data["client_controllers"] = [ctl_order[i % 3] for i in range(5)]
    admin = nca.Cluster(f"https://{live.ip_of(ctl_order[0])}:{live.ADMIN_PORT}", api_key=KEY)
    reader = lambda: ctl_order[rng.randrange(3)]  # noqa: E731  (the controller a direct read goes to)
    try:
        specs = [
            nca.Job(jobs["drop"], command=["sh", "-c", "echo hi"], requires={"nca-test": "none"}, **KW),
            nca.Job(jobs["conc"], command=["sh", "-c", "echo hi"], requires={"nca-test": "none"}, **KW),
            nca.Job(jobs["long"], command=["sh", "-c", LONG], **KW),
            nca.Job(jobs["ok"], command=["sh", "-c", "exit 0"], **KW),
            nca.Job(jobs["bad"], command=["sh", "-c", "exit 3"], **KW),
        ]
        admin.deploy(*specs)
        for c in clients:
            c.status()  # every connection is up before a barrier

        # ---- case 1: dropped answers, same key
        plan = [rng.choice(CUTKINDS) for _ in range(10)]
        DROPPLAN[jobs["drop"]] = plan
        who = [rng.randrange(5) for _ in range(10)]
        data["case1"] = dict(cut_plan=plan, client_of_call=who)
        calls = []
        for i in range(10):
            calls.append(call_timed(lambda i=i: clients[who[i]].jobs.run(jobs["drop"])))
        returned = [c["value"].id if c["exc"] is None else None for c in calls]
        exc1 = [repr(c["exc"])[:200] for c in calls if c["exc"] is not None]
        with LOCK:
            posts = [e for e in PROXY_LOG if e["method"] == "POST" and e["path"] == f"/v3/jobs/{jobs['drop']}/runs"]
        by_key: dict[str, list] = {}
        for e in sorted(posts, key=lambda e: e["t_in"]):
            by_key.setdefault(e["key"], []).append(e)
        keys = list(by_key)
        listed = {m: sorted(r["id"] for r in runs_of(m, jobs["drop"])) for m in CONTROLLERS}
        first_ids = [by_key[k][0]["run_id"] for k in keys]
        all_ids_same = [len({e["run_id"] for e in by_key[k]}) == 1 for k in keys]
        data["case1"].update(returned=returned, exceptions=exc1, keys=len(keys), attempts_per_key=[len(by_key[k]) for k in keys],
                             first_cut=[by_key[k][0]["cut_kind"] for k in keys],
                             retry_body_equal_first=[len({e["body_sha"] for e in by_key[k]}) == 1 for k in keys],
                             statuses=[[e["status"] for e in by_key[k]] for k in keys],
                             listed={m: len(v) for m, v in listed.items()},
                             call_times=[(round(c["t0"], 3), round(c["t1"], 3)) for c in calls])
        expect(seed, "1a 10 distinct run ids returned", not exc1 and len(set(returned)) == 10 and None not in returned,
               f"returned {len(set(r for r in returned if r))} distinct of 10, exceptions {exc1}")
        same = all(len(set(v)) == 10 and v == listed[CONTROLLERS[0]] for v in listed.values())
        expect(seed, "1b the job has exactly 10 runs on each controller", same and len(listed["m1"]) == 10,
               f"runs on m1/m2/m4: {[len(listed[m]) for m in CONTROLLERS]}, equal sets {same}")
        ok1c = (len(keys) == 10 and all(len(by_key[k]) >= 2 for k in keys)
                and all(by_key[k][0]["cut_kind"] is not None for k in keys) and all(all_ids_same)
                and first_ids == returned)
        expect(seed, "1c each key: first answer cut, retried with the same key, same run id in every answer and in the result", ok1c,
               f"keys {len(keys)}, attempts {[len(by_key[k]) for k in keys]}, first cut {sum(by_key[k][0]['cut_kind'] is not None for k in keys)}, "
               f"ids same in every answer {sum(all_ids_same)}, result == first answer {sum(a == b for a, b in zip(first_ids, returned))}")

        # ---- case 2: 20 concurrent triggers from 5 clients, distinct keys
        fns = [(lambda c=c: clients[c].jobs.run(jobs["conc"])) for c in range(5) for _ in range(4)]
        out2, order2 = concurrent_calls(fns, rng)
        ids2 = [o["value"].id if o["exc"] is None else None for o in out2]
        with LOCK:
            posts2 = [e for e in PROXY_LOG if e["method"] == "POST" and e["path"] == f"/v3/jobs/{jobs['conc']}/runs"]
        listed2 = {m: sorted(r["id"] for r in runs_of(m, jobs["conc"])) for m in CONTROLLERS}
        keys2 = {e["key"] for e in posts2}
        px_flight = inflight([(e["t_in"], e["t_out"]) for e in posts2])
        cl_flight = inflight([(o["t0"], o["t1"]) for o in out2])
        data["case2"] = dict(thread_start_order=order2, returned=ids2, keys=len(keys2), requests=len(posts2), listed={m: len(v) for m, v in listed2.items()},
                             max_in_flight_proxy=px_flight, max_in_flight_client=cl_flight,
                             client_times=[(round(o["t0"], 3), round(o["t1"], 3)) for o in out2],
                             proxy_times=sorted((round(e["t_in"], 3), round(e["t_out"], 3), e["proxy"]) for e in posts2))
        exc2 = [repr(o["exc"])[:200] for o in out2 if o["exc"] is not None]
        expect(seed, "2a 20 distinct run ids, 20 distinct keys", not exc2 and len(set(ids2)) == 20 and len(keys2) == 20,
               f"distinct ids {len(set(i for i in ids2 if i))}, keys {len(keys2)}, requests {len(posts2)}, exceptions {exc2}")
        expect(seed, "2b the job has exactly the 20 runs on each controller",
               all(v == sorted(ids2) for v in listed2.values()), f"runs on m1/m2/m4: {[len(listed2[m]) for m in CONTROLLERS]}")
        expect(seed, "2c the calls overlapped (at least 10 in flight at the proxies)", px_flight >= 10,
               f"in flight at the proxies {px_flight}, at the clients {cl_flight}")

        # ---- case 3: cancel on a running run
        def start_long(label):
            r = clients[rng.randrange(5)].jobs.run(jobs["long"])
            js = wait_run(reader(), r.id, lambda j: j["state"] == "running" and j["attempts"][0]["machine_id"], 120)
            return r.id, js

        def cancel_phase(label, rid, js_running, sequential):
            info = dict(run=rid, label=label, machine=mname(js_running["attempts"][0]["machine_id"]) if js_running else None,
                        state_before=js_running["state"] if js_running else None)
            exc_seq, seq_times = [], []
            if sequential:
                for i in rng.sample(range(5), 3):
                    o = call_timed(lambda i=i: clients[i].jobs.runs.cancel(rid))
                    seq_times.append((round(o["t0"], 3), round(o["t1"], 3)))
                    if o["exc"] is not None:
                        exc_seq.append(repr(o["exc"])[:200])
            first_cancelled = wait_run(reader(), rid, lambda j: j["state"] == "cancelled", 30) if sequential else None
            who5 = rng.sample(range(5), 5)
            out, order = concurrent_calls([(lambda i=i: clients[i].jobs.runs.cancel(rid)) for i in who5], rng)
            exc_con = [repr(o["exc"])[:200] for o in out if o["exc"] is not None]
            if not sequential:
                first_cancelled = wait_run(reader(), rid, lambda j: j["state"] == "cancelled", 30)
            time.sleep(4)
            finals = {m: strip(get_run(m, rid)) for m in CONTROLLERS}
            conc_t0 = min(o["t0"] for o in out)
            with LOCK:
                cancels = [e for e in PROXY_LOG if rid in e["path"] and e["path"].endswith(":cancel")]
            conc = [e for e in cancels if e["t_in"] >= conc_t0 - 0.001]
            info.update(sequential_exceptions=exc_seq, concurrent_exceptions=exc_con, calls_ok=(3 if sequential else 0) + 5 - len(exc_seq) - len(exc_con),
                        sequential_times=seq_times, concurrent_times=[(round(o["t0"], 3), round(o["t1"], 3)) for o in out],
                        thread_start_order=order, cancel_requests=len(cancels), cancel_statuses=sorted({e["status"] for e in cancels}),
                        answer_states=[e["state"] for e in sorted(cancels, key=lambda e: e["t_in"])],
                        max_in_flight_proxy=inflight([(e["t_in"], e["t_out"]) for e in conc]),
                        max_in_flight_client=inflight([(o["t0"], o["t1"]) for o in out]),
                        first_cancelled=strip(first_cancelled), finals=finals)
            want = (8 if sequential else 5)
            expect(seed, f"3a {label}: every cancel call succeeds", not exc_seq and not exc_con and info["calls_ok"] == want,
                   f"{info['calls_ok']} of {want} returned without exception {exc_seq + exc_con}")
            states = {m: (f["state"] if f else None) for m, f in finals.items()}
            expect(seed, f"3b {label}: final state cancelled on each controller",
                   first_cancelled is not None and all(s == "cancelled" for s in states.values()), f"{states}")
            expect(seed, f"3c {label}: no change after the first cancelled reading",
                   first_cancelled is not None and all(f == strip(first_cancelled) for f in finals.values()),
                   "equal" if first_cancelled and all(f == strip(first_cancelled) for f in finals.values()) else "differs")
            return info

        rid_c, js_c = start_long("C")
        rid_b, js_b = start_long("B")
        data["case3"] = {}
        expect(seed, "3 runs seen running before the first cancel", js_c is not None and js_b is not None,
               f"C {js_c and js_c['state']}, B {js_b and js_b['state']}")
        if js_c and js_b:
            data["case3"]["C"] = cancel_phase("C 3 sequential + 5 concurrent", rid_c, js_c, True)
            data["case3"]["B"] = cancel_phase("B 5 concurrent", rid_b, js_b, False)

        # ---- case 4: finished runs
        data["case4"] = {}
        for kind, want_state, want_exit in (("ok", "succeeded", 0), ("bad", "failed", 3)):
            r = clients[rng.randrange(5)].jobs.run(jobs[kind])
            done = wait_run(reader(), r.id, lambda j: j["state"] in ("succeeded", "failed", "cancelled", "skipped"), 180)
            before = strip(done)
            who2 = rng.sample(range(5), 2)
            outs = [call_timed(lambda i=i: clients[i].jobs.runs.cancel(r.id)) for i in who2]
            exc4 = [repr(o["exc"])[:200] for o in outs if o["exc"] is not None]
            after = {m: strip(get_run(m, r.id)) for m in CONTROLLERS}
            data["case4"][kind] = dict(run=r.id, before=before, after_state={m: a and (a["state"], a["exit_code"]) for m, a in after.items()},
                                       exceptions=exc4)
            expect(seed, f"4a {kind}: both cancels on the {want_state} run succeed", before is not None and not exc4,
                   f"state before {before and before['state']}, exceptions {exc4}")
            expect(seed, f"4b {kind}: run unchanged on each controller (state {want_state}, exit code {want_exit})",
                   before is not None and before["state"] == want_state and before["exit_code"] == want_exit
                   and all(a == before for a in after.values()),
                   f"before {before and (before['state'], before['exit_code'])}, after {[(a['state'], a['exit_code']) if a else None for a in after.values()]}")

        # ---- case 5: unknown run
        o = call_timed(lambda: clients[rng.randrange(5)].jobs.runs.cancel("r-0000000000000000"))
        st, js = rcall(reader(), "POST", "/v3/runs/r-0000000000000000:cancel", {})
        data["case5"] = dict(sdk=type(o["exc"]).__name__ if o["exc"] else None, raw_status=st, raw_code=(js or {}).get("error", {}).get("code"))
        expect(seed, "5 an unknown run id is not_found", type(o["exc"]) is errors.NotFoundError and st == 404 and data["case5"]["raw_code"] == "not_found",
               f"SDK {data['case5']['sdk']}, raw {st} {data['case5']['raw_code']}")

        # ---- case 6: cancel the 30 pending runs (direct)
        pend = [r["id"] for j in (jobs["drop"], jobs["conc"]) for r in runs_of(reader(), j)]
        bad = 0
        for rid in pend:
            st, _ = rcall(ctl_order[rng.randrange(3)], "POST", f"/v3/runs/{rid}:cancel", {})
            bad += st != 200
        data["case6"] = dict(runs=pend, non200=bad)
        data["runs"] = dict(drop=listed[CONTROLLERS[0]], conc=sorted(ids2), long=[rid_c, rid_b],
                            ok=data["case4"]["ok"]["run"], bad=data["case4"]["bad"]["run"])
        expect(seed, "6 the 30 pending runs cancelled with status 200", len(pend) == 30 and bad == 0, f"{len(pend)} runs, {bad} non-200")
    except Exception as e:  # noqa: BLE001
        import traceback
        expect(seed, "seed ran to the end", False, f"{type(e).__name__}: {e}")
        say("TRACE", seed=seed, trace=traceback.format_exc()[-1500:])
    finally:
        for c in clients:
            c.close()
        admin.close()


# ------------------------------------------------------------------------------------------- after all seeds
def fetch_events():
    return [ev for ev in list_all("m1", "/v3/events?types=run.*")]


def verify_events(events):
    by_run: dict[str, list] = {}
    for ev in events:
        rid = (ev.get("data") or {}).get("run_id")
        if rid:
            by_run.setdefault(rid, []).append(ev["type"])
    by_container: dict[str, list] = {}
    for d in DOCKER:
        by_container.setdefault(d["name"], []).append(d)
    for seed, data in sorted(SEEDS.items()):
        if "runs" not in data:
            continue
        c3 = data.get("case3", {})
        for label in ("C", "B"):
            info = c3.get(label)
            if not info:
                continue
            rid = info["run"]
            types = sorted(by_run.get(rid, []))
            expect(seed, f"3d {label}: one run.cancelled event, one run.started, nothing else", types == ["run.cancelled", "run.started"],
                   f"events {types}")
            ev = [d for n, v in by_container.items() if rid in n for d in v]
            acts = sorted(d["action"] for d in ev)
            sig15 = sum(d["action"] == "kill" and d["signal"] == "15" for d in ev)
            othersig = sum(d["action"] == "kill" and d["signal"] != "15" for d in ev)
            machines = sorted({d["m"] for d in ev})
            info["docker"] = dict(actions=acts, machines=machines)
            expect(seed, f"3e {label}: one container stop on the run's machine only",
                   acts.count("stop") == 1 and acts.count("die") == 1 and acts.count("start") == 1 and sig15 == 1 and othersig == 0
                   and machines == [info["machine"]] and acts.count("destroy") <= 1,
                   f"container events {acts} on {machines} (run machine {info['machine']}), kill signal 15: {sig15}, other signals {othersig}")
        for kind, want in (("ok", ["run.started", "run.succeeded"]), ("bad", ["run.failed", "run.started"])):
            info = data["case4"].get(kind)
            if not info:
                continue
            rid = info["run"]
            types = sorted(by_run.get(rid, []))
            expect(seed, f"4c {kind}: only the run's own events, no run.cancelled", types == sorted(want), f"events {types}")
            ev = [d for n, v in by_container.items() if rid in n for d in v]
            acts = sorted(d["action"] for d in ev)
            expect(seed, f"4d {kind}: no kill or stop of the container", "kill" not in acts and "stop" not in acts, f"container events {acts}")
        pend = data["case6"]["runs"]
        wrong = [r for r in pend if sorted(by_run.get(r, [])) != ["run.cancelled"]]
        expect(seed, "6 each of the 30 pending runs has exactly one run.cancelled event", len(pend) == 30 and not wrong,
               f"{len(pend) - len(wrong)} of {len(pend)}, first wrong {[(r, by_run.get(r)) for r in wrong[:2]]}")
    # state once more on each controller, long after the cancels
    for seed, data in sorted(SEEDS.items()):
        if "runs" not in data:
            continue
        for kind in ("ok", "bad"):
            info = data["case4"][kind]
            now = {m: strip(get_run(m, info["run"])) for m in CONTROLLERS}
            expect(seed, f"4b' {kind}: still unchanged at the end of the campaign", all(a == info["before"] for a in now.values()), "equal" if all(a == info["before"] for a in now.values()) else "differs")
        for label in ("C", "B"):
            info = data["case3"].get(label)
            if info:
                now = {m: strip(get_run(m, info["run"])) for m in CONTROLLERS}
                expect(seed, f"3c' {label}: still unchanged at the end of the campaign", all(a == info["first_cancelled"] for a in now.values()),
                       "equal" if all(a == info["first_cancelled"] for a in now.values()) else "differs")


def main():
    global CLUSTER_ID, LEADER
    from_status = nca.Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=KEY)
    st = from_status.status()
    CLUSTER_ID = rcall("m1", "GET", "/v3/cluster/status")[1]["id"]
    LEADER = "m" + str(int(st.leader_id, 16))
    voters = ["m" + str(int(v, 16)) for v in st.voter_ids]
    from_status.close()
    seeds = [int(s) for s in ARGS.seed_list.split(",")] if ARGS.seed_list else list(range(1, ARGS.seeds + 1))
    binary = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    say("START", seeds=seeds, wave=ARGS.wave, leader=LEADER, voters=voters, quorum=st.quorum_available, binary_sha256_prefix=binary[:16],
        version=live.mx("m1", "nca", "--version").strip(), sdk=nca.__version__, python=sys.version.split()[0],
        uptime=os.popen("uptime").read().strip())
    expect(0, "preflight: 3 voters, quorum", sorted(voters) == CONTROLLERS and st.quorum_available, f"voters {voters}")
    docker = DockerWatch()
    docker.start()
    time.sleep(2)
    proxies = {m: Proxy(m) for m in CONTROLLERS}
    for p in proxies.values():
        p.ep.start()
    try:
        for i in range(0, len(seeds), ARGS.wave):
            wave = seeds[i:i + ARGS.wave]
            say("WAVE", seeds=wave, uptime=os.popen("uptime").read().strip())
            with cf.ThreadPoolExecutor(max_workers=len(wave)) as pool:
                list(pool.map(lambda s: run_seed(s, proxies), wave))
        time.sleep(6)  # the last container events
        events = fetch_events()
        verify_events(events)
        st2 = nca.Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=KEY)
        end = st2.status()
        st2.close()
        expect(0, "the leader did not change during the run", end.leader_id == st.leader_id and end.quorum_available,
               f"leader {st.leader_id} -> {end.leader_id}")
    finally:
        for p in proxies.values():
            p.ep.stop()
        docker.stop()
    # ---- raw data
    with gzip.open(OUT / "proxy-log.jsonl.gz", "wt") as f:
        for e in sorted(PROXY_LOG, key=lambda e: e["t_in"]):
            f.write(json.dumps(e) + "\n")
    with gzip.open(OUT / "docker-events.jsonl.gz", "wt") as f:
        for e in sorted(DOCKER, key=lambda e: e["t"]):
            f.write(json.dumps(e) + "\n")
    with gzip.open(OUT / "run-events.jsonl.gz", "wt") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")
    with gzip.open(OUT / "seeds.jsonl.gz", "wt") as f:
        for s in sorted(SEEDS):
            f.write(json.dumps(SEEDS[s], default=str) + "\n")
    with open(OUT / "cases.tsv", "w") as f:
        f.write("seed\texpectation\tok\tdetail\n")
        for r in ROWS:
            f.write(f"{r['seed']}\t{r['name']}\t{int(r['ok'])}\t{r['detail']}\n".replace("\r", ""))
    fails = [r for r in ROWS if not r["ok"]]
    names = sorted({r["name"] for r in ROWS})
    summary = {n: (sum(r["ok"] for r in ROWS if r["name"] == n), sum(1 for r in ROWS if r["name"] == n)) for n in names}
    say("SUMMARY", per_expectation={n: f"{a} of {b}" for n, (a, b) in summary.items()}, uptime=os.popen("uptime").read().strip())
    print(f"{'PASS' if not fails else 'FAIL'}: {len(fails)} failures of {len(ROWS)} expectations over {len(seeds)} seeds")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
