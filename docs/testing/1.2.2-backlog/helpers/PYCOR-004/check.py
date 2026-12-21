#!/usr/bin/env python3
"""PYCOR-004: one `Cluster` is safe to share between threads (Python SDK, 1.2.2).

    python3 check.py --part scripted|live|both [--out DIR] [--seeds 20] [--calls 500]
                     [--duration 300] [--threads 16] [--resets 100,200]

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone. The expectations are in expectations.md, written
before the first run. The scripted part needs nothing but this machine; the live part needs the cluster of
LIVE_PREFIX / LIVE_SUBNET_PREFIX (see run.sh) and starts relay.py.

Scripted: per seed a fresh scripted HTTPS endpoint (helpers/shared/endpoint.py) answers after 0 to 50 ms and echoes a
marker of the request; 16 threads share one Cluster. Live: 16 threads share one Cluster for --duration seconds in front
of a TCP relay that resets every connection at the instants of --resets, while a jobs.runs thread, a Watch and a log
follow use the same Cluster. A monitor thread dumps the stacks of all threads when a call passes its bound.
No key is printed or written.
"""

import argparse
import base64
import collections
import faulthandler
import gzip
import hashlib
import json
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, unquote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402

nca = E.use_sdk()
CAE = nca.errors.ContainerAppsError
ARGS = None
OUT = None
FAILS: list[str] = []
LOGFILE = None


def say(text: str) -> None:
    print(text, flush=True)


def check(passed, what: str) -> bool:
    if not passed:
        FAILS.append(what)
    say(f"{'ok  ' if passed else 'FAIL'} {what}")
    return bool(passed)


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


def sanitize(text: str) -> str:
    return text.replace(str(Path.home()), "~")


# -- the deadlock watch ----------------------------------------------------------------------------------------------
class DeadlockWatch:
    """What is in flight, with a bound each. A call past its bound makes the monitor write the stacks of all threads."""

    def __init__(self, prefix: str, out: Path) -> None:
        self.prefix, self.out = prefix, out
        self.lock = threading.Lock()
        self.open: dict = {}
        self.exceeded: list[dict] = []
        self.files: list[str] = []
        self.stop = threading.Event()
        threading.Thread(target=self._run, name="deadlock-watch", daemon=True).start()

    def begin(self, what: str, bound: float):
        token = object()
        with self.lock:
            self.open[token] = {"thread": threading.current_thread().name, "what": what, "start": time.monotonic(),
                                "bound": bound, "flagged": False}
        return token

    def end(self, token) -> None:
        with self.lock:
            self.open.pop(token, None)

    def inflight(self) -> list[dict]:
        now = time.monotonic()
        with self.lock:
            return [{"thread": e["thread"], "what": e["what"], "age": round(now - e["start"], 3)} for e in self.open.values()]

    def dump(self, why: str) -> str:
        with self.lock:
            number = len(self.files) + 1
            name = f"{self.prefix}-stacks-{number}.txt"
            self.files.append(name)
        path = self.out / name
        with open(path, "w") as f:
            f.write(f"{why}\n")
            f.flush()
            faulthandler.dump_traceback(file=f, all_threads=True)
        path.write_text(sanitize(path.read_text()))
        return name

    def _run(self) -> None:
        while not self.stop.wait(0.25):
            now = time.monotonic()
            late = []
            with self.lock:
                for entry in self.open.values():
                    if not entry["flagged"] and now - entry["start"] > entry["bound"]:
                        entry["flagged"] = True
                        late.append(dict(entry))
            for entry in late:
                why = f"{entry['what']} of {entry['thread']} still running after {now - entry['start']:.1f} s (bound {entry['bound']} s)"
                name = self.dump(why)
                with self.lock:
                    self.exceeded.append({"what": entry["what"], "thread": entry["thread"], "bound": entry["bound"], "dump": name})


# -- scripted part ---------------------------------------------------------------------------------------------------
KINDS = ("get", "deploy", "list", "status")
WEIGHTS = (40, 20, 20, 20)
IMG = "registry.test/x:1"


class Scripted:
    """The server's answers for one seed."""

    def __init__(self, seed: int, ep) -> None:
        self.seed, self.ep = seed, ep
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        self.lists = 0
        self.statuses = 0
        self.minted_marks: list[str] = []
        self.minted_status: list[str] = []
        self.bad: list[str] = []
        ep.on("GET", "/v3/apps/*", self.get)
        ep.on("POST", "/v3/deploy", self.deploy)
        ep.on("GET", "/v3/secrets", self.secrets)
        ep.on("GET", "/v3/cluster/status", self.status)

    def delayed(self, reply):
        with self.lock:
            seconds = self.rng.uniform(0.0, 0.05)
        return E.stall(seconds, reply)

    def refuse(self, request, why):
        with self.lock:
            self.bad.append(f"{request.method} {request.path}: {why}")
        return E.error(400, "invalid", why)

    def get(self, request):
        try:
            app_id = unquote(request.path.rsplit("/", 1)[1])
            n = int(app_id.rsplit("-", 1)[1])
            body = nca.App(app_id, image=IMG, env={"MARK": "mk-" + app_id}, scale=0, port=None).to_dict()
            body["version"] = n
        except Exception as error:  # noqa: BLE001
            return self.refuse(request, f"{type(error).__name__}")
        return self.delayed(E.ok(body))

    def deploy(self, request):
        try:
            spec = request.json()["resources"][0]["spec"]
            app_id, mark = spec["id"], spec["env"]["MARK"]
            n = int(app_id.rsplit("-", 1)[1])
        except Exception as error:  # noqa: BLE001
            return self.refuse(request, f"a request that does not parse: {type(error).__name__}")
        change = {"action": "update", "kind": "app", "resource_id": app_id, "diff": {}, "requires_rollout": False}
        return self.delayed(E.ok({"id": "d-" + mark, "kind": "app", "resource_id": app_id, "app_id": app_id,
                                  "revision": 1000 + n, "action": "updated", "changes": [change]}))

    def secrets(self, request):
        token = parse_qs(request.query).get("page_token", [None])[0]
        if token is None:
            with self.lock:
                self.lists += 1
                mark = f"L{self.seed:02d}x{self.lists:05d}"
                self.minted_marks.append(mark)
            offset = 0
        else:
            mark, _, offset_text = token.rpartition(".")
            try:
                offset = int(offset_text)
            except ValueError:
                return self.refuse(request, "page token")
        end = min(offset + 100, 250)
        items = [{"name": f"{mark}-{i:03d}", "version": 1, "updated_at": 1797400000000} for i in range(offset, end)]
        return self.delayed(E.ok({"items": items, "next_page_token": None if end >= 250 else f"{mark}.{end}"}))

    def status(self, request):
        with self.lock:
            self.statuses += 1
            name = f"st-{self.seed:02d}-{self.statuses}"
            self.minted_status.append(name)
        return self.delayed(E.ok({"id": self.ep.cluster_id, "name": name, "revision": self.statuses, "leader_id": None,
                                  "voter_ids": [], "quorum_available": True, "machine_count": 0, "app_count": 0,
                                  "pod_count": 0}))


def scripted_call(cluster, ep, kind: str, seed: int, n: int, seen: dict):
    """One call of the plan. Returns (verdict, note). Raises what the call raises."""
    if kind == "get":
        app_id = f"a{seed:02d}-{n:05d}"
        app = cluster.apps.get(app_id)
        good = app.id == app_id and dict(app.env) == {"MARK": "mk-" + app_id} and app.version == n
        return ("ok" if good else "mismatch"), f"wanted {app_id} got id={app.id} env={dict(app.env)} version={app.version}"
    if kind == "deploy":
        app_id = f"d{seed:02d}-{n:05d}"
        dep = cluster.deploy(nca.App(app_id, image=IMG, env={"MARK": "mk-" + app_id}, scale=0, port=None))
        good = (dep.id == "d-mk-" + app_id and dep.resource_id == app_id and dep.app_id == app_id and dep.revision == 1000 + n
                and dep.action == "updated" and len(dep.changes) == 1 and dep.changes[0].resource_id == app_id)
        return ("ok" if good else "mismatch"), f"wanted {app_id} got id={dep.id} resource={dep.resource_id} revision={dep.revision}"
    if kind == "list":
        names = [s.id for s in cluster.secrets.list()]
        marks = {name.rsplit("-", 1)[0] for name in names}
        mark = next(iter(marks)) if len(marks) == 1 else None
        good = mark is not None and names == [f"{mark}-{i:03d}" for i in range(250)]
        if mark is not None:
            with seen["lock"]:
                seen["marks"].append(mark)
        return ("ok" if good else "mismatch"), f"{len(names)} names, {len(set(names))} distinct, {len(marks)} marks"
    status = cluster.status()
    good = status.id == ep.cluster_id and status.name.startswith(f"st-{seed:02d}-")
    with seen["lock"]:
        seen["status"].append(status.name)
    return ("ok" if good else "mismatch"), f"id={status.id} name={status.name}"


def run_seed(seed: int, rows: list, threads: int, calls: int) -> dict:
    rng = random.Random(1000 + seed)
    plan = [rng.choices(KINDS, WEIGHTS)[0] for _ in range(calls)]
    expected = collections.Counter(plan)
    dw = DeadlockWatch(f"scripted-seed{seed:02d}", OUT)
    result: dict = {"seed": seed, "calls": calls, "plan": dict(expected)}
    t_seed = time.monotonic()
    with E.Endpoint() as ep:
        script = Scripted(seed, ep)
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        lock = threading.Lock()
        seen = {"lock": threading.Lock(), "marks": [], "status": []}
        cursor = [0]
        done: list[tuple] = []
        abandoned = threading.Event()

        def worker() -> None:
            name = threading.current_thread().name
            while True:
                with lock:
                    n = cursor[0]
                    cursor[0] += 1
                if n >= len(plan):
                    return
                kind = plan[n]
                token = dw.begin(f"{kind}#{n}", 30.0)
                t0 = time.monotonic()
                verdict, note = "ok", ""
                try:
                    verdict, note = scripted_call(cluster, ep, kind, seed, n, seen)
                except CAE as error:
                    verdict, note = "exc-cae", f"{type(error).__name__}: {str(error)[:100]}"
                except BaseException as error:  # noqa: BLE001
                    verdict, note = "exc-other", f"{type(error).__name__}: {str(error)[:100]}"
                finally:
                    dw.end(token)
                if abandoned.is_set():
                    verdict, note = "missing", "ended after the seed was abandoned: " + note
                with lock:
                    done.append((seed, n, kind, name, round((time.monotonic() - t0) * 1000, 1), verdict, note))

        pool = [threading.Thread(target=worker, name=f"S{seed:02d}-T{i:02d}", daemon=True) for i in range(threads)]
        for t in pool:
            t.start()
        deadline = time.monotonic() + 120.0
        for t in pool:
            t.join(max(0.0, deadline - time.monotonic()))
        if any(t.is_alive() for t in pool):
            abandoned.set()
            result["abandoned_dump"] = dw.dump(f"seed {seed} abandoned after 120 s; in flight: {dw.inflight()}")
            cluster.close()
            for t in pool:
                t.join(10.0)
        else:
            cluster.close()
        result["seconds"] = round(time.monotonic() - t_seed, 2)
        with lock:
            done_rows = sorted(done, key=lambda r: r[1])
        rows.extend(done_rows)
        verdicts = collections.Counter(r[5] for r in done_rows)
        started = len(done_rows)
        result["verdicts"] = dict(verdicts)
        result["mismatches"] = verdicts.get("mismatch", 0)
        result["exceptions_cae"] = verdicts.get("exc-cae", 0)
        result["exceptions_other"] = verdicts.get("exc-other", 0)
        result["missing"] = (calls - started) + verdicts.get("missing", 0)
        result["bound_exceeded"] = len(dw.exceeded)
        by_path = collections.Counter(r.path for r in ep.log)
        result["requests"] = len(ep.log)
        result["by_path"] = dict(by_path)
        want = {"/v3/info": 1, "/v3/deploy": expected["deploy"], "/v3/secrets": 3 * expected["list"],
                "/v3/cluster/status": expected["status"]}
        got_apps = sum(n for p, n in by_path.items() if p.startswith("/v3/apps/"))
        result["requests_as_planned"] = (all(by_path.get(p, 0) == n for p, n in want.items()) and got_apps == expected["get"]
                                         and len(ep.log) == sum(want.values()) + expected["get"])
        result["connections"] = ep._conns
        result["failed_connections"] = len(ep.failed)
        result["malformed_requests"] = len(script.bad)
        result["bad_examples"] = script.bad[:3]
        marks = seen["marks"]
        result["list_marks_unique"] = len(marks) == len(set(marks)) and set(marks) <= set(script.minted_marks)
        names = seen["status"]
        result["status_names_unique"] = len(names) == len(set(names)) and set(names) <= set(script.minted_status)
    dw.stop.set()
    result["pass"] = (result["mismatches"] == 0 and result["missing"] == 0 and result["exceptions_cae"] == 0
                      and result["exceptions_other"] == 0 and result["bound_exceeded"] == 0 and result["requests_as_planned"]
                      and result["failed_connections"] == 0 and result["malformed_requests"] == 0
                      and result["list_marks_unique"] and result["status_names_unique"])
    return result


def scripted() -> None:
    say(f"scripted part at {time.strftime('%H:%M:%S')}  load {load()}  python {sys.version.split()[0]}")
    say(f"sdk {sanitize(os.path.dirname(os.path.realpath(nca.__file__)))}  tree sha256 {tree_hash()}")
    rows: list = []
    results = []
    total = collections.Counter()
    for seed in range(ARGS.seeds):
        r = run_seed(seed, rows, ARGS.threads, ARGS.calls)
        results.append(r)
        for key in ("calls", "mismatches", "missing", "exceptions_cae", "exceptions_other", "bound_exceeded"):
            total[key] += r[key]
        total["requests"] += r["requests"]
        total["seeds_passed"] += 1 if r["pass"] else 0
        say(f"seed {seed:2d}: calls {r['calls']}  mismatches {r['mismatches']}  missing {r['missing']}  exceptions "
            f"{r['exceptions_cae']}+{r['exceptions_other']}  requests {r['requests']}  connections {r['connections']}  "
            f"{r['seconds']} s  {'pass' if r['pass'] else 'FAIL ' + json.dumps({k: r[k] for k in ('verdicts', 'by_path', 'bad_examples')})}")
    with open(OUT / "scripted-seeds.json", "w") as f:
        json.dump(results, f, indent=1, sort_keys=True)
    with gzip.open(OUT / "scripted-calls.tsv.gz", "wt") as f:
        f.write("seed\tn\tkind\tthread\tms\tverdict\tnote\n")
        for row in rows:
            f.write("\t".join(str(x).replace("\t", " ") for x in row) + "\n")
    bad = [r for r in rows if r[5] != "ok"]
    with open(OUT / "scripted-not-ok.tsv", "w") as f:
        f.write("seed\tn\tkind\tthread\tms\tverdict\tnote\n")
        for row in bad[:200]:
            f.write("\t".join(str(x).replace("\t", " ") for x in row) + "\n")
    say(f"scripted total: seeds {ARGS.seeds}  calls {total['calls']}  requests {total['requests']}  mismatches {total['mismatches']}  "
        f"missing {total['missing']}  exceptions (ContainerAppsError) {total['exceptions_cae']}  exceptions (other) {total['exceptions_other']}  "
        f"past the bound {total['bound_exceeded']}  seeds passed {total['seeds_passed']}")
    check(total["calls"] == ARGS.seeds * ARGS.calls, f"S: {total['calls']} calls planned in {ARGS.seeds} seeds")
    check(total["mismatches"] == 0, f"S: 0 mismatches in {total['calls']} calls ({total['mismatches']})")
    check(total["missing"] == 0, f"S: 0 missing answers ({total['missing']})")
    check(total["exceptions_cae"] == 0 and total["exceptions_other"] == 0,
          f"S: 0 exceptions ({total['exceptions_cae']} ContainerAppsError, {total['exceptions_other']} other)")
    check(total["bound_exceeded"] == 0, f"S: 0 calls past their bound ({total['bound_exceeded']})")
    check(total["seeds_passed"] == ARGS.seeds, f"S: every seed passed its own checks ({total['seeds_passed']} of {ARGS.seeds})")


# -- live part -------------------------------------------------------------------------------------------------------
def percentile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


class Relay:
    def __init__(self, host: str, port: int, delay_ms: int) -> None:
        self.proc = subprocess.Popen([sys.executable, str(HERE / "relay.py"), host, str(port), "--delay-ms", str(delay_ms)],
                                     stdout=subprocess.PIPE, text=True)
        info = json.loads(self.proc.stdout.readline())
        self.listen, self.control = info["listen"], info["control"]
        self.sock = socket.create_connection(("127.0.0.1", self.control))
        self.file = self.sock.makefile("rw", encoding="utf-8", newline="\n")

    def ask(self, line: str) -> dict:
        self.file.write(line + "\n")
        self.file.flush()
        return json.loads(self.file.readline())

    def close(self) -> None:
        try:
            self.ask("quit")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.proc.wait(5)
        except Exception:  # noqa: BLE001
            self.proc.kill()


def live() -> None:
    import live as L

    tag = os.urandom(3).hex()
    say(f"live part at {time.strftime('%H:%M:%S')}  load {load()}  python {sys.version.split()[0]}  tag {tag}")
    say(f"sdk {sanitize(os.path.dirname(os.path.realpath(nca.__file__)))}  tree sha256 {tree_hash()}")
    key = L.api_key()
    meta = key.split(".")[1]
    cluster_id = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["cluster_id"]
    ip2, ip4 = L.ip_of("m2"), L.ip_of("m4")
    shared_url, direct_url = f"https://{ip2}:{L.ADMIN_PORT}", f"https://{ip4}:{L.ADMIN_PORT}"
    image = f"{L.SUBNET}.29:5000/live/busybox:stable"
    small = {"reserved_cpu": 0.05, "reserved_memory": "32Mi"}
    D = nca.Cluster(direct_url, api_key=key, timeout="60s")
    st = D.status()
    say(f"cluster {st.name}  voters {len(st.voter_ids)}  machines {st.machine_count}  quorum {st.quorum_available}")
    check(len(st.voter_ids) == 3 and st.machine_count == 4 and st.quorum_available,
          f"L: the cluster has 3 voters, 4 machines and a quorum ({len(st.voter_ids)}, {st.machine_count}, {st.quorum_available})")
    threads_n, duration = ARGS.threads, ARGS.duration
    reset_at = [float(x) for x in ARGS.resets.split(",") if x]

    # -- setup, straight to m4
    t_setup = time.monotonic()
    secrets = [f"pycor004-s{i:03d}" for i in range(250)]
    for i, name in enumerate(secrets):
        D.secrets.set(name, f"value-{tag}-{i}")
    mark_apps = [f"pycor004-m{k}" for k in range(4)]
    marks = {a: f"{tag}-m{k}" for k, a in enumerate(mark_apps)}
    jobs = [f"pycor004-j{k}" for k in range(2)]
    log_app = "pycor004-log"
    D.deploy(
        *[nca.App(a, image=image, command=["sleep", "3600"], env={"MARK": marks[a]}, port=None, scale=0, **small) for a in mark_apps],
        *[nca.Job(j, image=image, command=["sh", "-c", f"echo {tag}-job-{k}"], **small) for k, j in enumerate(jobs)],
        nca.App(log_app, image=image, port=None, scale=1, **small,
                command=["sh", "-c", 'i=0; while true; do echo "pycor004-log $i"; i=$((i+1)); sleep 1; done']),
    ).wait_ready(timeout="5m")
    run_ids = []
    for k, j in enumerate(jobs):
        run = D.jobs.run(j)
        done = D.jobs.runs.wait(run.id, timeout="5m")
        run_ids.append(run.id)
        deadline = time.monotonic() + 90
        while True:
            lines = list(D.jobs.runs.logs(run.id))
            if [line.message for line in lines] == [f"{tag}-job-{k}"] or time.monotonic() > deadline:
                break
            time.sleep(2)
        check([line.message for line in lines] == [f"{tag}-job-{k}"] and done.state == "succeeded",
              f"L setup: run {k} succeeded and logged its marker once ({done.state}, {len(lines)} lines)")
    until = time.monotonic() + 120
    while time.monotonic() < until and not any(re.fullmatch(r"pycor004-log \d+", ln.message) for ln in D.apps.logs(log_app, tail=5)):
        time.sleep(2)
    say(f"setup done in {time.monotonic() - t_setup:.0f} s  load {load()}")

    # -- relay and the name map
    relay = Relay(ip2, L.ADMIN_PORT, 20)
    real_getaddrinfo = socket.getaddrinfo

    def mapped(host, port, *args, **kwargs):
        if host == ip2 and int(port) == L.ADMIN_PORT:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", relay.listen))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    socket.getaddrinfo = mapped
    C = nca.Cluster(shared_url, api_key=key)  # the one shared object; 30 s per attempt
    dw = DeadlockWatch("live", OUT)
    stop = threading.Event()
    lock = threading.Lock()
    rows: list[dict] = []
    receipts: dict[int, list[dict]] = collections.defaultdict(list)
    thread_state: dict[int, dict] = {i: {"deploy_calls": 0, "returned": 0, "raised": 0, "last_marker": None, "last_returned": None,
                                         "last_revision": -1, "first": True, "clean": True} for i in range(threads_n)}
    extras: dict = {"events": [], "ref_events": [], "watch_reopens": 0, "log_lines": 0, "log_gaps": 0, "log_breaks": 0,
                    "log_reopens": 0, "log_order_ok": True, "log_foreign": 0, "event_foreign": 0, "event_order_ok": True,
                    "watch_errors": []}
    thread_apps = {i: f"pycor004-t{i:02d}" for i in range(threads_n)}
    ours = set(thread_apps.values()) | set(mark_apps) | {log_app}

    def record(kind: str, detail: str, t0: float, m0: float, verdict: str, note: str, main: bool) -> None:
        with lock:
            rows.append({"n": len(rows), "thread": threading.current_thread().name, "kind": kind, "detail": detail, "t0": t0,
                         "t1": time.time(), "ms": round((time.monotonic() - m0) * 1000, 1), "verdict": verdict, "note": note,
                         "main": main})

    def timed(kind, detail, bound, fn, main=True):
        token = dw.begin(f"{kind} {detail}", bound)
        t0, m0 = time.time(), time.monotonic()
        verdict, note = "ok", ""
        try:
            verdict, note = fn()
        except CAE as error:
            verdict, note = f"exc-cae:{type(error).__name__}", f"{error.code}: {str(error)[:120]}"
        except BaseException as error:  # noqa: BLE001
            verdict, note = f"exc-other:{type(error).__name__}", str(error)[:120]
        finally:
            dw.end(token)
        record(kind, detail, t0, m0, verdict, note, main)
        return verdict

    expected_secrets = set(secrets)

    def c_status():
        s = C.status()
        good = s.id == cluster_id and len(s.voter_ids) == 3 and s.machine_count == 4
        return ("ok" if good else "mismatch"), f"id-ok={s.id == cluster_id} voters={len(s.voter_ids)} machines={s.machine_count}"

    def c_get(app_id):
        def run():
            a = C.apps.get(app_id)
            good = a.id == app_id and dict(a.env) == {"MARK": marks[app_id]}
            return ("ok" if good else "mismatch"), f"wanted {app_id} got {a.id} env={dict(a.env)}"
        return run

    def c_list():
        names = [s.id for s in C.secrets.list()]
        good = len(names) == 250 and len(set(names)) == 250 and set(names) == expected_secrets
        return ("ok" if good else "mismatch"), f"{len(names)} names, {len(set(names))} distinct, {len(set(names) - expected_secrets)} foreign"

    def c_deploy(i, rng):
        state = thread_state[i]
        app_id = thread_apps[i]
        state["deploy_calls"] += 1
        marker = f"{tag}-t{i:02d}-d{state['deploy_calls']:04d}"
        state["last_marker"] = marker
        expect_created = state["first"] and state["clean"]

        def run():
            dep = C.deploy(nca.App(app_id, image=image, command=["sleep", "3600"], env={"MARK": marker}, port=None, scale=0, **small))
            state["returned"] += 1
            state["last_returned"] = marker
            with lock:
                receipts[i].append({"id": dep.id, "revision": dep.revision, "action": dep.action, "marker": marker})
            # the daemon's receipt of a one-app deploy: resource_id "app/<id>", app_id None, one change with the bare id
            good = (dep.resource_id == f"app/{app_id}" and len(dep.changes) == 1
                    and all(c.kind == "app" and c.resource_id == app_id for c in dep.changes) and dep.revision > state["last_revision"]
                    and dep.action in (("created",) if expect_created else ("created", "updated") if state["first"] else ("updated",)))
            note = f"{app_id}: action={dep.action} revision={dep.revision} (after {state['last_revision']}) resource={dep.resource_id}"
            state["last_revision"] = max(state["last_revision"], dep.revision)
            state["first"] = False
            if not good:
                return "mismatch", note
            return "ok", note
        return run

    def c_readback(i, marker):
        def run():
            a = C.apps.get(thread_apps[i])
            good = a.id == thread_apps[i] and dict(a.env) == {"MARK": marker}
            return ("ok" if good else "mismatch"), f"{thread_apps[i]} stored {dict(a.env)} wanted {marker}"
        return run

    t_start = [0.0]
    m_start = [0.0]

    def worker(i: int) -> None:
        rng = random.Random(10000 + i)
        first = True
        while not stop.is_set():
            if not first:
                if stop.wait(rng.uniform(0.5, 2.5)):
                    break
            if time.monotonic() - m_start[0] >= duration:
                break
            kind = "deploy" if first else rng.choices(["status", "get", "list", "deploy"], [30, 35, 25, 10])[0]
            first = False
            if kind == "status":
                timed("status", "", 90, c_status)
            elif kind == "get":
                a = mark_apps[rng.randrange(4)]
                timed("apps.get", a, 90, c_get(a))
            elif kind == "list":
                timed("secrets.list", "", 90, c_list)
            else:
                fn = c_deploy(i, rng)
                verdict = timed("deploy", f"t{i:02d}-d{thread_state[i]['deploy_calls']:04d}", 90, fn)
                state = thread_state[i]
                if verdict.startswith("exc"):
                    state["raised"] += 1
                    state["clean"] = False
                if verdict == "ok" or verdict == "mismatch":
                    timed("apps.get(own)", f"t{i:02d}", 90, c_readback(i, state["last_marker"]), main=False)

    def x_runs() -> None:
        while not stop.is_set():
            for k, j in enumerate(jobs):
                def get():
                    r = C.jobs.runs.get(run_ids[k])
                    return ("ok" if (r.id == run_ids[k] and r.job_id == j and r.state == "succeeded") else "mismatch"), f"{r.id} {r.job_id} {r.state}"

                def lst():
                    ids = [r.id for r in C.jobs.runs.list(j)]
                    return ("ok" if ids == [run_ids[k]] else "mismatch"), f"{len(ids)} runs, wanted 1"

                def logs():
                    lines = list(C.jobs.runs.logs(run_ids[k]))
                    good = [ln.message for ln in lines] == [f"{tag}-job-{k}"] and all(ln.run_id == run_ids[k] for ln in lines)
                    return ("ok" if good else "mismatch"), f"{len(lines)} lines"
                timed("runs.get", j, 90, get, main=False)
                timed("runs.list", j, 90, lst, main=False)
                timed("runs.logs", j, 90, logs, main=False)
            stop.wait(1.0)

    watches: dict = {}

    def watch_loop(name: str, cluster, sink: list) -> None:
        last = None
        while not stop.is_set():
            try:
                w = cluster.watch(events=["app.*"], cursor=last)
                watches[name] = w
                while True:
                    token = dw.begin(f"{name}.next", 90)
                    try:
                        event = next(w)
                    finally:
                        dw.end(token)
                    sink.append((event.cursor, event.type, event.app_id, event.data.get("revision")))
                    last = event.cursor
            except StopIteration:
                if stop.is_set():
                    return
            except CAE as error:
                extras["watch_errors"].append(f"{name}: {type(error).__name__} {error.code}")
                if stop.is_set():
                    return
                extras["watch_reopens"] += 1 if name == "watch" else 0
                stop.wait(0.5)

    def x_logs() -> None:
        last = -1
        while not stop.is_set():
            try:
                stream = C.apps.logs(log_app, follow=True, tail=0)
            except CAE as error:
                extras["log_breaks"] += 1
                extras["watch_errors"].append(f"logs open: {type(error).__name__}")
                stop.wait(0.5)
                continue
            extras["log_reopens"] += 1
            previous = None
            try:
                it = iter(stream)
                while not stop.is_set():
                    token = dw.begin("logs.next", 30)
                    try:
                        line = next(it)
                    finally:
                        dw.end(token)
                    m = re.fullmatch(r"pycor004-log (\d+)", line.message)
                    if m is None or line.app_id != log_app:
                        extras["log_foreign"] += 1
                        continue
                    n = int(m.group(1))
                    if n <= last:
                        extras["log_order_ok"] = False
                    if previous is not None and n != previous + 1:
                        extras["log_gaps"] += 1
                    previous = last = n
                    extras["log_lines"] += 1
            except StopIteration:
                pass
            except CAE:
                extras["log_breaks"] += 1
            finally:
                stream.close()

    ref_thread = threading.Thread(target=watch_loop, args=("ref", D, extras["ref_events"]), name="X-ref-watch", daemon=True)
    ref_thread.start()
    time.sleep(1.0)
    pool = [threading.Thread(target=worker, args=(i,), name=f"T{i:02d}", daemon=True) for i in range(threads_n)]
    extra_threads = [threading.Thread(target=x_runs, name="X-runs", daemon=True),
                     threading.Thread(target=watch_loop, args=("watch", C, extras["events"]), name="X-watch", daemon=True),
                     threading.Thread(target=x_logs, name="X-logs", daemon=True)]
    resets: list[dict] = []

    def resetter() -> None:
        for at in reset_at:
            wait = at - (time.monotonic() - m_start[0])
            if wait > 0 and stop.wait(wait):
                return
            answer = relay.ask("reset 2 30")
            answer["planned_at"] = at
            answer["actual_at"] = round(time.monotonic() - m_start[0], 2)
            stop.wait(2.0)
            after = relay.ask("stats")
            answer["opened_2s_after"] = after["opened"]
            resets.append(answer)
            say(f"reset at {answer['actual_at']} s: {answer}")

    uptime_start = load()
    m_start[0], t_start[0] = time.monotonic(), time.time()
    say(f"main phase starts: {threads_n} threads, {duration} s, resets at {reset_at}  load {uptime_start}")
    for t in extra_threads + pool:
        t.start()
    threading.Thread(target=resetter, name="resetter", daemon=True).start()
    end_by = m_start[0] + duration + 150
    for t in pool:
        t.join(max(0.0, end_by - time.monotonic()))
    hung = [t.name for t in pool if t.is_alive()]
    if hung:
        dw.dump(f"threads still alive {150} s after the end of the phase: {hung}")
    time.sleep(10.0)  # events of the last deploys reach the watches
    stop.set()
    for w in list(watches.values()):
        try:
            w.close()
        except Exception:  # noqa: BLE001
            pass
    for t in extra_threads + [ref_thread]:
        t.join(40.0)
    stuck = [t.name for t in extra_threads + [ref_thread] if t.is_alive()]
    phase_seconds = time.monotonic() - m_start[0]
    say(f"main phase over after {phase_seconds:.0f} s  load {load()}")
    socket.getaddrinfo = real_getaddrinfo
    relay_stats = relay.ask("stats")
    relay.close()
    dw.stop.set()

    # -- analysis
    main_rows = [r for r in rows if r["main"]]
    with gzip.open(OUT / "live-calls.tsv.gz", "wt") as f:
        f.write("n\tthread\tkind\tdetail\tt0\tt1\tms\tverdict\tnote\tmain\n")
        for r in rows:
            f.write("\t".join(str(r[k]).replace("\t", " ") for k in ("n", "thread", "kind", "detail", "t0", "t1", "ms", "verdict", "note", "main")) + "\n")
    by_kind = collections.Counter(r["kind"] for r in main_rows)
    by_verdict = collections.Counter(r["verdict"].split(":")[0] for r in rows)
    say(f"calls: main mix {len(main_rows)} {dict(by_kind)}; all {len(rows)}; verdicts {dict(by_verdict)}")
    for kind in ("status", "apps.get", "secrets.list", "deploy"):
        ms = [r["ms"] for r in main_rows if r["kind"] == kind and r["verdict"] == "ok"]
        say(f"  {kind}: {len(ms)} ok, p50 {percentile(ms, 0.5)} ms, p95 {percentile(ms, 0.95)} ms, max {max(ms) if ms else None} ms")
    cae = collections.Counter(r["verdict"] for r in rows if r["verdict"].startswith("exc-cae"))
    other = [r for r in rows if r["verdict"].startswith("exc-other")]
    mism = [r for r in rows if r["verdict"] == "mismatch"]
    for r in (mism + other)[:10]:
        say(f"  not ok: {r['kind']} {r['detail']} {r['verdict']} {r['note']}")
    for r in [r for r in rows if r["verdict"].startswith("exc-cae")][:10]:
        say(f"  ContainerAppsError: {r['kind']} {r['detail']} {r['verdict']} {r['note']}")
    check(len(main_rows) >= 2000, f"L: at least 2,000 calls of the mix in {phase_seconds:.0f} s ({len(main_rows)})")
    check(phase_seconds >= duration, f"L: the phase lasted {duration} s ({phase_seconds:.0f} s)")
    check(not mism, f"L: 0 mismatches ({len(mism)})")
    check(not other, f"L: 0 exceptions other than ContainerAppsError ({len(other)}); ContainerAppsError raised {dict(cae)}")
    check(not dw.exceeded, f"L: 0 calls past their bound ({len(dw.exceeded)}); stack files {dw.files}")
    check(not hung and not stuck, f"L: every thread ended in time (hung {hung}, extras stuck {stuck})")
    # resets
    check(len(resets) == len(reset_at), f"L: {len(resets)} of {len(reset_at)} resets were made")
    for n, answer in enumerate(resets, 1):
        t = answer["t_reset"]
        flight = [r for r in rows if r["t0"] < t < r["t1"]]
        mainf = [r for r in flight if r["main"]]
        say(f"  reset {n}: {answer['n_reset']} connections reset, {answer['busy_at_reset']} waiting for an answer, waited {answer['waited']} s"
            f"{' (forced)' if answer['forced'] else ''}; in flight by the call table: {len(flight)} ({len(mainf)} of the mix): "
            + ", ".join(f"{r['kind']} {r['detail']} -> {r['verdict']} {r['ms']} ms" for r in flight))
        answer["in_flight"] = [{"kind": r["kind"], "detail": r["detail"], "verdict": r["verdict"], "ms": r["ms"]} for r in flight]
        check(answer["n_reset"] >= 1 and len(flight) >= 1,
              f"L: reset {n}: {answer['n_reset']} connections reset with {len(flight)} calls in flight ({len(mainf)} of the mix, {answer['busy_at_reset']} connections waiting)")
        check(answer["busy_at_reset"] >= 1,
              f"L: reset {n}: {answer['busy_at_reset']} connections had a request sent and no answer byte passed on when they were reset "
              f"({answer['dropped_chunks']} chunks dropped; {answer['opened_2s_after'] - answer['opened_before']} new connections within 2 s)")
    # the stored markers and the history, read straight from m4
    problems = []
    for i in range(threads_n):
        state = thread_state[i]
        app_id = thread_apps[i]
        try:
            stored = dict(D.apps.get(app_id).env)
            history = D.apps.history(app_id)
        except CAE as error:
            problems.append(f"{app_id}: {type(error).__name__}")
            continue
        wanted = {state["last_marker"]} if state["raised"] == 0 or state["last_marker"] == state["last_returned"] else {state["last_marker"], state["last_returned"]}
        if stored.get("MARK") not in wanted:
            problems.append(f"{app_id}: stored {stored} wanted one of {sorted(wanted)}")
        low, high = state["returned"], state["returned"] + state["raised"]
        if not low <= len(history) <= high:
            problems.append(f"{app_id}: {len(history)} revisions, {state['returned']} deploys returned, {state['raised']} raised")
    say(f"stored markers and history: {threads_n - len(problems)} of {threads_n} threads' apps agree" + (f"; {problems}" if problems else ""))
    check(not problems, f"L: stored marker and revision count of each of the {threads_n} thread apps (read through m4) agree with its calls")
    ids = [rc["id"] for lst in receipts.values() for rc in lst]
    check(len(ids) == len(set(ids)), f"L: {len(ids)} deployment receipts, {len(set(ids))} distinct ids")
    deploys = {i: thread_state[i] for i in thread_state}
    say("deploy calls per thread: " + " ".join(f"{i}:{s['returned']}/{s['deploy_calls']}" for i, s in deploys.items()))
    check(all(thread_state[i]["returned"] >= 1 for i in thread_state), "L: every thread got a receipt for its own deploy")
    direct = sorted(s.id for s in D.secrets.list())
    check(direct == sorted(secrets), f"L: the 250 secrets are unchanged ({len(direct)})")
    check(all(dict(D.apps.get(a).env) == {"MARK": marks[a]} for a in mark_apps), "L: the 4 marker apps are unchanged")
    # extras
    runs_rows = [r for r in rows if r["kind"].startswith("runs.")]
    runs_bad = [r for r in runs_rows if r["verdict"] != "ok"]
    say(f"jobs.runs thread: {len(runs_rows)} calls, {len(runs_bad)} not ok {[ (r['kind'], r['verdict'], r['note']) for r in runs_bad[:5]]}")
    check(len(runs_rows) > 0 and not [r for r in runs_bad if r["verdict"] == "mismatch" or r["verdict"].startswith("exc-other")],
          f"L extra: jobs.runs {len(runs_rows)} calls, 0 mismatches and 0 other exceptions ({len(runs_bad)} not ok, "
          f"{len([r for r in runs_bad if r['verdict'].startswith('exc-cae')])} ContainerAppsError)")
    ev, ref = extras["events"], extras["ref_events"]
    cursors = [e[0] for e in ev]
    increasing = all(b > a for a, b in zip(cursors, cursors[1:]))
    foreign = [e for e in ev if e[2] not in ours or not e[1].startswith("app.")]
    lo = max(cursors[0] if cursors else 0, ref[0][0] if ref else 0)
    hi = min(cursors[-1] if cursors else 0, ref[-1][0] if ref else 0)
    mine = [c for c in cursors if lo <= c <= hi]
    theirs = [e[0] for e in ref if lo <= e[0] <= hi]
    # each receipt of a thread's own deploy has its app event (same app, same cluster revision) in the shared Watch
    seen_events = {(e[2], e[3]) for e in ev if e[1] in ("app.created", "app.updated")}
    receipt_list = [(thread_apps[i], rc["revision"]) for i, lst in receipts.items() for rc in lst]
    unmatched = [r for r in receipt_list if r not in seen_events]
    say(f"watch: {len(ev)} events (reference {len(ref)}), cursors {cursors[0] if cursors else None}..{cursors[-1] if cursors else None}, "
        f"reopened {extras['watch_reopens']}, errors {extras['watch_errors']}, compared range {lo}..{hi}: {len(mine)} and {len(theirs)}")
    check(len(ev) > 0 and increasing, f"L extra: Watch yielded {len(ev)} events with strictly increasing cursors")
    check(not foreign, f"L extra: every Watch event is an app event of one of our apps ({len(foreign)} foreign)")
    check(not unmatched, f"L extra: each of the {len(receipt_list)} deploy receipts has its app event with the same revision in the shared Watch ({len(unmatched)} without)")
    check(mine == theirs and len(mine) > 0, f"L extra: the shared Watch and the reference Watch have the same cursors between {lo} and {hi} ({len(mine)} and {len(theirs)})")
    say(f"log follow: {extras['log_lines']} lines in {extras['log_reopens']} streams, {extras['log_breaks']} breaks, {extras['log_gaps']} gaps, foreign {extras['log_foreign']}")
    check(extras["log_lines"] > 0 and extras["log_order_ok"] and extras["log_foreign"] == 0,
          f"L extra: log follow {extras['log_lines']} lines, numbers strictly increasing ({extras['log_order_ok']}), {extras['log_foreign']} foreign")
    summary = {"calls_main": len(main_rows), "calls_all": len(rows), "by_kind": dict(by_kind), "verdicts": dict(by_verdict),
               "cae": dict(cae), "resets": resets, "relay": relay_stats, "extras": {k: v for k, v in extras.items() if k not in ("events", "ref_events")},
               "events": len(ev), "ref_events": len(ref), "deadlock_exceeded": dw.exceeded, "stack_files": dw.files,
               "phase_seconds": round(phase_seconds, 1), "load_start": uptime_start, "load_end": load(), "tag": tag,
               "threads": {str(i): {k: v for k, v in s.items() if k in ("deploy_calls", "returned", "raised")} for i, s in thread_state.items()}}
    with open(OUT / "live-summary.json", "w") as f:
        json.dump(summary, f, indent=1, sort_keys=True, default=str)
    C.close()
    D.close()


def main() -> int:
    global ARGS, OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--part", choices=("scripted", "live", "both"), default="both")
    ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-004"))
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--calls", type=int, default=500)
    ap.add_argument("--threads", type=int, default=16)
    ap.add_argument("--duration", type=float, default=300.0)
    ap.add_argument("--resets", default="100,200")
    ARGS = ap.parse_args()
    OUT = Path(ARGS.out)
    OUT.mkdir(parents=True, exist_ok=True)
    say(f"PYCOR-004 part={ARGS.part} at {time.strftime('%Y-%m-%d %H:%M:%S')}  uptime {load()}")
    if ARGS.part in ("scripted", "both"):
        scripted()
    if ARGS.part in ("live", "both"):
        live()
    say(f"{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failures" + ("" if not FAILS else ": " + "; ".join(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
