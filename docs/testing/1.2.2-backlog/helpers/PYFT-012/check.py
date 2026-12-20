#!/usr/bin/env python3
"""PYFT-012: closing the client never interrupts convergence.

    python check.py TAG OUTDIR [--reps N] [--only CASE,...]      (run.sh sets the environment; Python 3.11 on the WSL host)

Cluster: 3 controllers (m1, m2, m4) and a worker (m3) of the live fixture, binary nca-468cc045. The client under test, ``A``,
talks to controller m2 through a proxy on this host (``proxy.py``; it holds a deploy request or its answer on demand and
relays Watch and log streams). The judge, ``D``, is a second ``Cluster`` made by the same SDK on controller m4 and never goes
through the proxy. The machines' containers are read with ``docker events`` and ``docker inspect`` in the inner Docker of
each machine.

The app: 3 pods, ``scale=3``, ``health="/"``, command ``echo boot; sleep 20; <web server>``: the container answers its health
check only after 20 s (the start check runs until it passes once, and a failure of it restarts nothing). A new app is ready
about 24 s after the commit. An update of a running app (env ``V`` v1 -> v2) replaces its pods one at a time, each new pod
again 20 s late: about 100 s in all.

Points (a close is ``Cluster.close()`` of the client under test, called by the main thread; in every close case a sync
``Watch(pod.*, app.*)`` is open in a thread ``w-watch``):
  P1a  the deploy request is held by the proxy and has not reached the daemon; the proxy forwards it 0.5 s after close()
       returned, so the daemon commits after the client has gone. Thread ``w-deploy`` is blocked in ``deploy()``.
  P1b  the daemon has committed, and the proxy holds its answer (the client has none); close(); the proxy drops the answer.
  P1x  like P1a, but the proxy drops the request: it never reaches the daemon (nothing is committed).
  P2   close() 1.0 s after ``deploy()`` returned.
  P3   close() 3.0 s after ``deploy()`` returned; ``w-wait`` is blocked in ``Deployment.wait_ready(timeout="5m")``.
  P4   ``w-follow`` runs ``apps.logs(app, follow=True, tail=0)``, opened once the judge sees every pod of the app running (not
       before 2.0 s after ``deploy()`` returned; the first run opened it at 2.0 s and the daemon ended it by itself in 2 of
       5 cases, a fault of the harness, see the rerun); close() 2.5 s after that, and not before 5.0 s after ``deploy()``.
  P5   no close: the client is a separate process (``child.py``: Watch, deploy, ``wait_ready`` and a log follow in threads);
       the parent sends SIGKILL 1.0 s after the daemon's answer to the deploy reached the proxy.
Each point on a new app 5 times (``--reps``), and on an update of a running app once (the app is made ready by the judge
first). One reference of each kind (client stays: ``deploy`` then ``wait_ready`` to the end) comes first.

Expectations, written before the first run. A case passes when every sentence that applies to it holds.

 B1  Blocked. At the close (the instant before ``close()``; for P5 the last report of the child, at most 0.5 s before the
     kill) every worker thread of the case is alive and the top Python frame of each is a blocking one
     (``_transport._ready``, the poll on the socket, or ``_common.pause``, the sleep between two polls of ``wait_ready``):
     ``w-watch`` always; ``w-deploy`` (P1); ``w-wait`` (P3, P5); ``w-follow`` (P4, P5). For P5 the follow thread is only
     required to be alive or ended, because a follow that opens before a pod exists may end by itself.
 S1  Situation at the close, read by the judge just before and, for P2 to P5, also just after it. P1a and P1x: cluster
     revision still the one before the case, and the proxy has not forwarded the request. P1b: the proxy holds the
     daemon's answer (status 2xx, deployment id known) and has delivered nothing; the revision is the one before plus 1.
     P2 to P5: the committed deployment is ``pending`` or ``rolling_out`` (not ready) both times, and for a new app the
     app has fewer than 3 ready pods.
 T1  Prompt end. ``close()`` returns within 2.0 s. Every worker thread has ended within 2.0 s of the call: ``w-deploy`` and
     ``w-wait`` by raising exactly ``TransportError`` whose message says the client is closed; ``w-watch`` by raising that
     error or by running out of items; ``w-follow`` by either of those. For P5 the process is gone (exit status -9) within
     2.0 s of the kill.
 N1  Nothing sent. No request of the client reaches the proxy at or after the call of ``close()`` (the held deploy request
     of P1a and P1x arrived before it and is not counted), and no request of the case in the proxy log has a path ending
     ``:stop`` or the method DELETE.
 C1  Commit. P1x: the proxy forwarded nothing and no deployment id was returned by the daemon; every other point (and the
     references): the daemon's answer to the deploy is in the proxy log (status 2xx, deployment id, revision). The judge
     does not use the client's own result, which is lost in P1 and P5.
 K1  Convergence (committed cases), read by the judge on m4: within 90 s of the close (new app; 180 s for an update, which
     replaces three pods one after the other, about 100 s in the reference) the deployment of the daemon's answer reads
     ``ready``, and the app reads ``ready`` with ``desired_pods`` 3, ``ready_pods`` 3 and the generation of that
     deployment. The judge stops waiting early only on a deployment state ``failed``, ``superseded`` or ``stopped``, from
     which a deployment never comes back to ``ready`` (docs/api/v3.md "Deploy"). Not committed (P1x): the app reads as
     before the case (absent for a new app; for an update the same generation, version and pods).
 K2  After a further 12 s the deployment is still ``ready``, the app still ``ready`` with 3 ready pods of that generation,
     and the 3 pods of the app of that generation are the pods of K5.
 K3  Revision. After the 12 s ``status().revision`` equals the revision of the daemon's answer and is the revision before
     the case plus 1 (plus 0 for P1x): the close created no revision.
 K4  History. ``apps.history`` grew by 1 (by 0 for P1x), so by at most 1, and its newest entry is the committed revision.
 K5  Pod ids. In the event log (``GET /v3/events?types=pod.*,app.*&cursor=<last id before the case>``, every page, page size
     20) the pods of the app: each pod id has exactly one ``pod.scheduled``; the pods of the committed generation are 3,
     each with exactly one ``pod.started`` and one ``pod.ready`` and no ``pod.failed``, ``pod.draining`` or
     ``pod.stopped``; on an update the only other pod events are ``pod.draining`` and ``pod.stopped`` of pods that existed
     before the case; the 3 pods listed by ``apps.pods`` of that generation are those pods and are ready. P1x: no event of
     the app at all (for an update the 3 old pods listed are the same ids, ready).
 K6  Containers, from ``docker events`` of the 4 machines over the case and ``docker inspect``: the containers of the app
     (label ``nca.alloc`` ``<app>/...``) of the committed generation are 3, each with exactly one ``create`` and one
     ``start`` and none of ``die``, ``kill``, ``stop``, ``restart``, ``destroy``, ``oom``; on inspect each is running with
     ``RestartCount`` 0. Containers of an older generation (update) have no ``create``, ``start`` or ``restart``. P1x: no
     lifecycle event of the app at all.
 K7  Events as if the client had stayed. The count of each event type of the app (``app.created``, ``app.updated``,
     ``app.ready``, ``app.stopped``, ``app.degraded``, ``pod.scheduled``, ``pod.started``, ``pod.ready``, ``pod.draining``,
     ``pod.stopped``, ``pod.failed``) equals the reference of its kind (new / update); P1x: all zero. The prediction for the
     references, made from two exploratory runs before this check was written: new ``app.created`` 1, ``app.ready`` 1,
     ``pod.scheduled`` 3, ``pod.started`` 3, ``pod.ready`` 3, the rest 0; update ``app.updated`` 1,
     ``pod.scheduled`` 3, ``pod.started`` 3, ``pod.ready`` 3, ``pod.draining`` 3, ``pod.stopped`` 3, the rest 0 (the first
     version of this prediction said ``app.ready`` 1 for an update too; a pilot of the harness on one update showed that
     only a new app gets ``app.ready``, and the prediction was corrected before the full run). The reference is judged
     against the prediction (sentence KR); a reference that differs is reported and is then the basis of K7 as measured.

Changes of the harness made after an earlier run that was cut off (binary nca-99c364ed, SDK before 468cc045; not counted),
listed before the counted run on nca-468cc045. No expectation above was loosened:
  (1) P4 opens the log follow once the judge sees every pod running (above): the first design opened it 2.0 s after the answer,
      and in 2 of 5 cases the daemon ended it by itself (it reads the container of each pod and skips a pod that has none
      yet, best effort, daemon/src/api/v2/apps_read.rs ``logs``), so B1 failed before any close. A fault of the harness.
  (2) The judge's read before the close (S1, "just before") runs in a thread started 0.6 s before the close, for P2 to P5, so
      a slow read of the judge can no longer delay the close: in the earlier run the read took 5.3 s on one update, and the
      close of ``update-P2`` came 5.9 s after the answer instead of 1.0 s. The read still starts before the close; the
      case file records when it started and whether it was done before the close.
  (3) The binary and the SDK are those of 468cc045.

Negative control (run.sh control): an SDK copy whose ``Cluster.close()`` also sends ``apps.stop`` for every app that this
``Cluster`` deployed (``deploy`` records the ids; ``close`` stops them, errors swallowed, then closes the transport). Run
with ``--reps 1``. Predicted before it ran: where ``close()`` runs and the app exists with a committed deployment still
rolling (P1b, P2, P3, P4, on a new app and on an update) the stop reaches the cluster, the pods stop, and K1 (and with it
K2, K5, K6, K7, N1) fail; P1a on a new app: the stop finds no app (404, swallowed) and the late deploy then converges, so it
passes; P1a on an update: the stop lands first and K1 or K7 fail; P1x on a new app: nothing exists, it passes; P5: no
``close()`` runs, it passes.
"""

from __future__ import annotations

import argparse
import base64
import collections
import gzip
import json
import os
import signal
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))

import common  # noqa: E402
import live  # noqa: E402  (helpers/shared/live.py: LIVE_PREFIX, LIVE_SUBNET_PREFIX, the admin key)
import proxy as P  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import Cluster  # noqa: E402
from nabedra_container_apps._key import ApiKey  # noqa: E402
from nabedra_container_apps.errors import NotFoundError, TransportError  # noqa: E402
from nabedra_container_apps.status import DeploymentStatus  # noqa: E402

CLI = argparse.ArgumentParser()
CLI.add_argument("tag")
CLI.add_argument("out")
CLI.add_argument("--reps", type=int, default=5)
CLI.add_argument("--only", default="")
CLI.add_argument("--no-ref", action="store_true")
ARGS = CLI.parse_args()
TAG = ARGS.tag
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
(OUT / "cases").mkdir(exist_ok=True)

T00 = time.monotonic()
RUN = "p12" + os.urandom(2).hex()
PREFIX = live.PREFIX
BOUND = {"new": 90.0, "update": 180.0}
END_BOUND = 2.0
SETTLE = 12.0
POINTS = ["P1a", "P1b", "P1x", "P2", "P3", "P4", "P5"]
LIFECYCLE = {"create", "start", "die", "kill", "stop", "restart", "destroy", "oom", "pause", "unpause", "rename", "update"}
EVENT_TYPES = ["app.created", "app.updated", "app.ready", "app.stopped", "app.degraded", "pod.scheduled", "pod.started",
               "pod.ready", "pod.draining", "pod.stopped", "pod.failed"]
PREDICTED = {
    "new": {"app.created": 1, "app.ready": 1, "pod.scheduled": 3, "pod.started": 3, "pod.ready": 3},
    "update": {"app.updated": 1, "pod.scheduled": 3, "pod.started": 3, "pod.ready": 3, "pod.draining": 3,
               "pod.stopped": 3},
}
NOT_READY = ("pending", "rolling_out")


def log(message: str) -> None:
    print(f"[{time.monotonic() - T00:7.1f}s] {message}", flush=True)


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


# ---------------------------------------------------------------------------------------------------- cluster, judge
ADMIN_KEY = live.api_key()
ADMIN_BEARER = ApiKey.parse(ADMIN_KEY).bearer()
_META = ADMIN_KEY.split(".")[1]
CLUSTER_ID = json.loads(base64.urlsafe_b64decode(_META + "=" * (-len(_META) % 4)))["cluster_id"]
JUDGE = Cluster(f"https://{live.ip_of('m4')}:{live.ADMIN_PORT}", api_key=ADMIN_KEY, timeout="30s")
PROXY = P.Proxy(live.ca_pem(), CLUSTER_ID, live.ip_of("m2"), ADMIN_BEARER)
PROXY.start()
LAST_EVENT = [0]


def dstatus(app_id: str):
    try:
        return JUDGE.apps.status(app_id)
    except NotFoundError:
        return None


def dep_status(dep_id: str) -> DeploymentStatus:
    return DeploymentStatus._from_wire(JUDGE._transport.request("GET", f"/v3/deployments/{dep_id}"))


def app_row(st) -> dict | None:
    if st is None:
        return None
    return {"state": st.state, "generation": st.generation, "desired": st.desired_pods, "ready": st.ready_pods,
            "running": st.running_pods, "pending": st.pending_pods}


def pod_rows(app_id: str) -> list[dict]:
    try:
        pods = JUDGE.apps.pods(app_id)
    except NotFoundError:
        return []
    return sorted(({"id": p.id, "slot": p.slot, "generation": p.generation, "state": p.state, "ready": p.ready,
                    "machine": p.machine_id} for p in pods), key=lambda r: r["id"])


def history_ids(app_id: str) -> list[int]:
    try:
        return [r.id for r in JUDGE.apps.history(app_id)]
    except NotFoundError:
        return []


def read_events(cursor: int, types: str | None, page: int = 20) -> tuple[list[dict], int]:
    items: list[dict] = []
    pages = 0
    token = None
    seen: set[str] = set()
    while True:
        query = [("cursor", cursor), ("limit", page)]
        if types:
            query.append(("types", types))
        if token:
            query.append(("page_token", token))
        answer = JUDGE._transport.request("GET", "/v3/events", query=query)
        pages += 1
        items += answer["items"]
        token = answer.get("next_page_token")
        if not token:
            return items, pages
        if token in seen:
            raise RuntimeError("repeated page token")
        seen.add(token)


def last_event_id() -> int:
    items, _ = read_events(LAST_EVENT[0], None, page=1000)
    if items:
        LAST_EVENT[0] = max(LAST_EVENT[0], max(e["id"] for e in items))
    return LAST_EVENT[0]


def docker_events(app_id: str, t0: float, t1: float) -> list[dict]:
    out: list[dict] = []
    lock = threading.Lock()

    def one(number: int) -> None:
        done = subprocess.run(
            ["docker", "exec", f"{PREFIX}-m{number}", "docker", "events", "--since", str(int(t0)), "--until", str(int(t1)),
             "--filter", "type=container", "--format", "{{json .}}"], capture_output=True, text=True, timeout=120)
        rows = []
        for line in done.stdout.splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            attrs = e.get("Actor", {}).get("Attributes", {})
            alloc = attrs.get("nca.alloc", "")
            if not alloc.startswith(app_id + "/"):
                continue
            rows.append({"machine": f"m{number}", "time": e.get("timeNano", 0) / 1e9, "action": e.get("Action", ""),
                         "id": e.get("id", "")[:12], "name": attrs.get("name"), "alloc": alloc,
                         "generation": int(attrs.get("nca.generation", "0")), "exit": attrs.get("exitCode")})
        with lock:
            out.extend(rows)

    threads = [threading.Thread(target=one, args=(n,)) for n in (1, 2, 3, 4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return sorted(out, key=lambda r: r["time"])


def inspect_container(machine: str, cid: str) -> dict:
    done = subprocess.run(
        ["docker", "exec", f"{PREFIX}-{machine}", "docker", "inspect", "--format",
         "{{.State.Running}} {{.RestartCount}} {{.State.StartedAt}}", cid], capture_output=True, text=True, timeout=60)
    parts = done.stdout.split()
    if done.returncode or len(parts) < 3:
        return {"error": done.stderr.strip()[:100]}
    return {"running": parts[0] == "true", "restart_count": int(parts[1]), "started_at": parts[2]}


# ---------------------------------------------------------------------------------------------------------- workers
class Worker(threading.Thread):
    def __init__(self, name: str, fn) -> None:
        super().__init__(name=name, daemon=True)
        self.fn = fn
        self.items: list[tuple[float, str]] = []
        self.result = None
        self.exc: BaseException | None = None
        self.start_at: float | None = None
        self.end_at: float | None = None
        self.opened = threading.Event()

    def run(self) -> None:
        self.start_at = time.monotonic()
        try:
            self.result = self.fn(self)
        except BaseException as error:  # noqa: BLE001
            self.exc = error
        finally:
            self.end_at = time.monotonic()
            self.opened.set()

    def note(self, brief: str) -> None:
        self.items.append((time.monotonic(), brief))

    def outcome(self) -> str:
        if self.exc is not None:
            return f"raised {type(self.exc).__name__}: {str(self.exc)[:100]}"
        return "returned" if self.end_at is not None else "running"


def watch_fn(cluster: Cluster, w: Worker):
    stream = cluster.watch(events=["pod.*", "app.*"])
    w.opened.set()
    for event in stream:
        w.note(event.type)


def follow_fn(cluster: Cluster, app_id: str, w: Worker):
    stream = cluster.apps.logs(app_id, follow=True, tail=0)
    w.opened.set()
    for line in stream:
        w.note(getattr(line, "message", "?")[:20])


def sleep_until(t: float) -> None:
    time.sleep(max(0.0, t - time.monotonic()))


def wait_running(app_id: str, seconds: float) -> None:
    """Until the judge lists every pod of the app as running or ready (at most ``seconds``)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        pods = pod_rows(app_id)
        if len(pods) >= common.PODS and all(p["state"] in ("running", "ready") for p in pods):
            return
        time.sleep(0.1)


# ------------------------------------------------------------------------------------------------------------- a case
class Harness(Exception):
    pass


def view(app_id: str, plan, with_dep: bool = True) -> dict:
    rec = plan.rec
    out = {"t": time.monotonic(), "revision": JUDGE.status().revision, "app": app_row(dstatus(app_id)),
           "proxy": {"forwarded": rec.get("forwarded_at") is not None, "answer": rec.get("answer_at") is not None,
                     "status": rec.get("status"), "delivered": rec.get("delivered_at") is not None,
                     "deployment_id": rec.get("deployment_id")}}
    dep_id = rec.get("deployment_id")
    if with_dep and dep_id:
        ds = dep_status(dep_id)
        out["deployment"] = {"id": dep_id, "state": ds.state, "revision": ds.revision}
    return out


def run_child(app_id: str, version: str, plan) -> dict:
    env = dict(os.environ, PYFT12_ENDPOINT=PROXY.url, PYFT12_KEY=PROXY.api_key, PYFT12_APP=app_id,
               PYFT12_VERSION=version, PYFT12_RUN=RUN, PYTHONUNBUFFERED="1")
    child = subprocess.Popen([sys.executable, "-u", str(HERE / "child.py")], env=env, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, bufsize=1)
    lines: list[tuple[float, str]] = []

    def pump() -> None:
        for line in child.stdout:
            lines.append((time.monotonic(), line.rstrip("\n")))

    threading.Thread(target=pump, daemon=True).start()
    deadline = time.monotonic() + 40
    while plan.rec.get("answer_at") is None:
        if time.monotonic() > deadline or child.poll() is not None:
            child.kill()
            raise Harness("the child's deploy never reached the proxy answer: " + " | ".join(l for _, l in lines[-5:]))
        time.sleep(0.02)
    kill_at = plan.rec["answer_at"] + 1.0
    pre_w = Worker("v-pre", lambda w: view(app_id, plan))
    sleep_until(kill_at - 0.6)
    pre_w.start()
    sleep_until(kill_at)
    t_close = time.monotonic()
    wall = time.time()
    child.send_signal(signal.SIGKILL)
    t_killed = time.monotonic()
    try:
        status = child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        status = None
    t_gone = time.monotonic()
    post = view(app_id, plan)
    pre_w.join(60)
    if pre_w.exc is not None or pre_w.result is None:
        raise Harness(f"the judge's read before the kill failed: {pre_w.outcome()}")
    pre = pre_w.result
    frames = [(t, json.loads(l.split(" ", 1)[1])) for t, l in lines if l.startswith("FRAMES ")]
    before = [(t, f) for t, f in frames if t <= t_close]
    last_t, last_frames = before[-1] if before else (None, {})
    return {"t_close": t_close, "wall": wall, "pre": pre, "post": post, "exit": status, "gone_after": t_gone - t_close,
            "pre_read_started_before_close_s": t_close - pre["t"], "pre_read_done_before_close": pre_w.end_at <= t_close,
            "frames": last_frames.get("frames", {}), "frames_age": None if last_t is None else t_close - last_t,
            "child_lines": [l for _, l in lines if not l.startswith("FRAMES ")][:20]}


def run_case(kind: str, point: str, rep: int, seq: int, refs: dict) -> dict:
    update = kind.endswith("update")
    ref = kind.startswith("ref")
    base = "update" if update else "new"
    case = kind if ref else f"{kind}-{point}-{rep}"
    app_id = f"pyft12-{RUN}-{seq}"
    row: dict = {"case": case, "kind": kind, "point": point, "rep": rep, "app": app_id, "load_start": os.getloadavg(),
                 "harness_error": None}
    log(f"== {case} ({app_id}) load {os.getloadavg()[0]:.1f}")
    v1, v2 = common.make_app(app_id, "v1", RUN), common.make_app(app_id, "v2", RUN)
    app = v2 if update else v1
    workers: dict[str, Worker] = {}
    A: Cluster | None = None
    try:
        if update:
            JUDGE.deploy(v1).wait_ready(timeout="3m")
            time.sleep(3)
        pre_status = dstatus(app_id)
        pre = {"revision": JUDGE.status().revision, "app": app_row(pre_status), "pods": pod_rows(app_id),
               "history": history_ids(app_id), "cursor": last_event_id(), "t0": time.time() - 2.0,
               "version": JUDGE.apps.get(app_id).version if update else None}
        row["pre"] = pre
        mode = {"P1a": "hold_request_forward", "P1b": "hold_answer_drop", "P1x": "hold_request_drop"}.get(point, "pass")
        plan = PROXY.arm("pass" if ref else mode, app_id)
        requests_before = len(PROXY.requests)
        A = Cluster(PROXY.url, api_key=PROXY.api_key, timeout="30s")
        t_close = close_wall = None
        close = {}
        if ref:
            dep = A.deploy(app)
            t_deployed = time.monotonic()
            dep.wait_ready(timeout="5m")
            row["ref_ready_after"] = time.monotonic() - t_deployed
            t_close = time.monotonic()
            close_wall = time.time()
        elif point == "P5":
            r = run_child(app_id, "v2" if update else "v1", plan)
            t_close, close_wall = r["t_close"], r["wall"]
            close = {"pre": r["pre"], "post": r["post"], "pre_read_started_before_close_s": r["pre_read_started_before_close_s"],
                     "pre_read_done_before_close": r["pre_read_done_before_close"],
                     "child": {k: r[k] for k in ("exit", "gone_after", "frames", "frames_age", "child_lines")}}
        else:
            w = Worker("w-watch", lambda w: watch_fn(A, w))
            workers["w-watch"] = w
            w.start()
            if not w.opened.wait(15) or w.exc is not None:
                raise Harness(f"the watch did not open: {w.outcome()}")
            time.sleep(0.4)
            if point in ("P1a", "P1b", "P1x"):
                d = Worker("w-deploy", lambda w: A.deploy(app))
                workers["w-deploy"] = d
                d.start()
                if not plan.held.wait(20):
                    raise Harness("the proxy never held the deploy")
                time.sleep(0.3)
                t_ref = time.monotonic()
            else:
                dep = A.deploy(app)
                t_ref = time.monotonic()
                row["deploy_returned_after_s"] = None
                if point == "P3":
                    wait = Worker("w-wait", lambda w: dep.wait_ready(timeout="5m"))
                    workers["w-wait"] = wait
                    wait.start()
                if point == "P4":
                    sleep_until(t_ref + 2.0)
                    # The daemon ends a log follow by itself when it is opened on a pod whose container has not started
                    # (2 of the 5 first runs): open it when the judge sees every pod of the app running.
                    wait_running(app_id, 10.0)
                    f = Worker("w-follow", lambda w: follow_fn(A, app_id, w))
                    workers["w-follow"] = f
                    f.start()
                    f.opened.wait(10)
                    row["follow_opened_after_answer_s"] = time.monotonic() - t_ref
            target = {"P1a": 0.0, "P1b": 0.0, "P1x": 0.0, "P2": 1.0, "P3": 3.0, "P4": max(
                5.0, row.get("follow_opened_after_answer_s", 0.0) + 2.5)}[point]
            pre_w = None
            if point in ("P1a", "P1b", "P1x"):
                pre_view = view(app_id, plan)
            else:
                # The judge can be slow during a rollout (5 s once on an update): it must not move the close.
                pre_w = Worker("v-pre", lambda w: view(app_id, plan))
                sleep_until(t_ref + target - 0.6)
                pre_w.start()
            sleep_until(t_ref + target)
            frames = common.thread_frames()
            row["watch_items_before_close"] = len(workers["w-watch"].items)
            t_close = time.monotonic()
            close_wall = time.time()
            A.close()
            t_returned = time.monotonic()
            post_view = view(app_id, plan) if point not in ("P1a", "P1x") else view(app_id, plan, with_dep=False)
            if pre_w is not None:
                pre_w.join(60)
                if pre_w.exc is not None or pre_w.result is None:
                    raise Harness(f"the judge's read before the close failed: {pre_w.outcome()}")
                pre_view = pre_w.result
            close = {"pre": pre_view, "post": post_view, "frames": frames, "close_returned_after": t_returned - t_close,
                     "after_answer_s": t_close - t_ref if point not in ("P1a", "P1b", "P1x") else None,
                     "pre_read_started_before_close_s": t_close - pre_view["t"],
                     "pre_read_done_before_close": None if pre_w is None else pre_w.end_at <= t_close}
            for w in workers.values():
                w.join(max(0.0, t_close + END_BOUND + 1.0 - time.monotonic()))
            close["workers"] = {name: {"alive": w.is_alive(), "ended_after": None if w.end_at is None else w.end_at - t_close,
                                       "outcome": w.outcome(), "items": len(w.items)} for name, w in workers.items()}
            if point == "P1a":
                time.sleep(0.5)
            plan.release.set()
        row["close"] = close
        # ---- what reached the proxy, and what the daemon answered
        t_wait_end = time.monotonic() + 20
        if point == "P1a":
            while plan.rec.get("answer_at") is None and time.monotonic() < t_wait_end:
                time.sleep(0.1)
        rec = plan.rec
        committed = rec.get("deployment_id") is not None
        row["proxy"] = {k: (None if v is None else round(v - t_close, 3)) if k.endswith("_at") else v for k, v in rec.items()}
        mine = PROXY.requests[requests_before:]
        row["requests"] = [{"dt": round(r["t"] - t_close, 3), "m": r["method"], "p": r["path"]} for r in mine][-60:]
        row["requests_total"] = len(mine)
        row["requests_after_close"] = [{"dt": round(r["t"] - t_close, 3), "m": r["method"], "p": r["path"]} for r in mine
                                       if r["t"] >= t_close and r.get("deploy") is None]
        row["stop_requests"] = [{"m": r["method"], "p": r["path"]} for r in mine
                                if r["path"].endswith(":stop") or r["method"] == "DELETE"]
        # ---- convergence
        bound = BOUND[base]
        dep_id, rev_c = rec.get("deployment_id"), rec.get("revision")
        gen_c = None
        converged = None
        last = {}
        if committed:
            deadline = t_close + bound
            while True:
                ds = dep_status(dep_id)
                st = dstatus(app_id)
                mine_app = next((a for a in ds.apps if a.id == app_id), None)
                gen_c = mine_app.generation if mine_app else gen_c
                last = {"deployment": ds.state, "app": app_row(st)}
                if (ds.state == "ready" and st is not None and st.state == "ready" and st.ready_pods == common.PODS
                        and st.desired_pods == common.PODS and gen_c is not None and st.generation == gen_c):
                    converged = time.monotonic() - t_close
                    break
                if ds.state in ("failed", "superseded", "stopped") or time.monotonic() > deadline:
                    break
                time.sleep(1.0)
            row["converged_after_close_s"] = converged
            row["last_poll"] = last
        time.sleep(SETTLE)
        # ---- the end state
        t1 = time.time()
        final = {"revision": JUDGE.status().revision, "app": app_row(dstatus(app_id)), "pods": pod_rows(app_id),
                 "history": history_ids(app_id)}
        if committed:
            ds = dep_status(dep_id)
            final["deployment"] = {"state": ds.state, "revision": ds.revision, "message": ds.message}
            mine_app = next((a for a in ds.apps if a.id == app_id), None)
            gen_c = mine_app.generation if mine_app else gen_c
        events, pages = read_events(pre["cursor"], "pod.*,app.*")
        events = [e for e in events if e.get("app_id") == app_id]
        final["event_pages"] = pages
        dock = docker_events(app_id, pre["t0"], t1)
        containers: dict[str, dict] = {}
        for e in dock:
            c = containers.setdefault(e["id"], {"machine": e["machine"], "name": e["name"], "generation": e["generation"],
                                                "alloc": e["alloc"], "actions": []})
            if e["action"] in LIFECYCLE:
                c["actions"].append(e["action"])
        for cid, c in containers.items():
            if gen_c is not None and c["generation"] == gen_c:
                c["inspect"] = inspect_container(c["machine"], cid)
        row.update(committed=committed, gen_c=gen_c, final=final, containers=containers)
        row["events"] = [{"id": e["id"], "type": e["type"], "dt": round(e["timestamp"] / 1000 - close_wall, 2),
                          "pod": e.get("data", {}).get("pod_id"), "gen": e.get("data", {}).get("generation"),
                          "machine": e.get("data", {}).get("machine_id")} for e in events]
        row["docker"] = [{"dt": round(e["time"] - close_wall, 2), "m": e["machine"], "a": e["action"], "c": e["id"],
                          "name": e["name"], "exit": e["exit"]} for e in dock if e["action"] in LIFECYCLE]
        row["verdicts"] = judge(row, refs)
    except BaseException as error:  # noqa: BLE001
        row["harness_error"] = "".join(traceback.format_exception_only(type(error), error)).strip()
        row["trace"] = traceback.format_exc()[-1500:]
        log(f"HARNESS ERROR {row['harness_error']}")
    finally:
        for w in workers.values():
            w.join(1.0)
        PROXY.disarm()
        if A is not None:
            try:
                A.close()
            except Exception:  # noqa: BLE001
                pass
        teardown(app_id)
    row["load_end"] = os.getloadavg()
    return row


def teardown(app_id: str) -> None:
    try:
        JUDGE.apps.remove(app_id)
    except Exception as error:  # noqa: BLE001
        log(f"remove {app_id}: {type(error).__name__}")
        return
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if not pod_rows(app_id):
            return
        time.sleep(1.0)
    log(f"teardown: pods of {app_id} still listed after 90 s")


# ------------------------------------------------------------------------------------------------------------ verdict
def counts(row: dict) -> dict[str, int]:
    c = collections.Counter(e["type"] for e in row["events"])
    return {t: c.get(t, 0) for t in EVENT_TYPES}


def judge(row: dict, refs: dict) -> dict:
    """Every sentence that applies to the case: {id: [ok, detail]}."""
    v: dict[str, list] = {}
    kind, point = row["kind"], row["point"]
    ref = kind.startswith("ref")
    base = "update" if kind.endswith("update") else "new"
    pre, final, rec = row["pre"], row["final"], row["proxy"]
    close = row["close"]
    committed = row["committed"]
    gen_c = row["gen_c"]

    def put(sid: str, ok: bool, detail: str) -> None:
        v[sid] = [bool(ok), detail]

    if not ref:
        # B1
        if point == "P5":
            frames = close["child"]["frames"]
            need = ["w-watch", "w-wait"]
            ok = (close["child"]["frames_age"] is not None and close["child"]["frames_age"] <= 0.5
                  and all(n in frames and frames[n]["blocked"] for n in need))
            put("B1", ok, f"frames {json.dumps({n: (f['func'], f['blocked']) for n, f in frames.items()})} age {close['child']['frames_age']}")
        else:
            frames = close["frames"]
            need = ["w-watch"] + {"P1a": ["w-deploy"], "P1b": ["w-deploy"], "P1x": ["w-deploy"], "P3": ["w-wait"],
                                  "P4": ["w-follow"], "P2": []}[point]
            ok = all(n in frames and frames[n]["blocked"] for n in need)
            put("B1", ok, f"frames {json.dumps({n: (f['func'], f['blocked']) for n, f in frames.items()})}")
        # S1
        pre_v, post_v = close["pre"], close["post"]
        if point in ("P1a", "P1x"):
            ok = pre_v["revision"] == pre["revision"] and not pre_v["proxy"]["forwarded"]
            put("S1", ok, f"revision {pre_v['revision']} (before {pre['revision']}), forwarded {pre_v['proxy']['forwarded']}")
        elif point == "P1b":
            ok = (pre_v["proxy"]["answer"] and (pre_v["proxy"]["status"] or 0) // 100 == 2 and not pre_v["proxy"]["delivered"]
                  and pre_v["revision"] == pre["revision"] + 1 and pre_v.get("deployment", {}).get("state") in NOT_READY)
            put("S1", ok, f"answer held {pre_v['proxy']}, revision {pre_v['revision']} (before {pre['revision']}), "
                          f"deployment {pre_v.get('deployment')}")
        else:
            states = [pre_v.get("deployment", {}).get("state"), post_v.get("deployment", {}).get("state")]
            ready_pods = [(x.get("app") or {}).get("ready") for x in (pre_v, post_v)]
            ok = all(s in NOT_READY for s in states) and (base == "update" or all(r is not None and r < common.PODS for r in ready_pods))
            put("S1", ok, f"deployment {states}, ready pods {ready_pods}, close at {close.get('after_answer_s') and round(close['after_answer_s'], 2)} s after the answer")
        # T1
        if point == "P5":
            put("T1", close["child"]["exit"] == -9 and close["child"]["gone_after"] <= END_BOUND,
                f"exit {close['child']['exit']}, gone {close['child']['gone_after']:.3f} s after the kill")
        else:
            w = close["workers"]
            bad = []
            for name, info in w.items():
                obj_ok = (not info["alive"] and info["ended_after"] is not None and info["ended_after"] <= END_BOUND)
                kinds = info["outcome"]
                if name in ("w-deploy", "w-wait"):
                    obj_ok = obj_ok and kinds.startswith("raised TransportError") and "closed" in kinds
                else:
                    obj_ok = obj_ok and (kinds == "returned" or (kinds.startswith("raised TransportError") and "closed" in kinds))
                if not obj_ok:
                    bad.append(name)
            put("T1", not bad and close["close_returned_after"] <= END_BOUND,
                f"close() returned in {close['close_returned_after']:.4f} s; " +
                "; ".join(f"{n}: {i['outcome'][:40]} after {i['ended_after'] if i['ended_after'] is None else round(i['ended_after'], 3)} s"
                          for n, i in w.items()) + (f"; BAD {bad}" if bad else ""))
        # N1
        after = row["requests_after_close"]
        put("N1", not after and not row["stop_requests"], f"requests at or after close {after}, stop/delete {row['stop_requests']}")
    # C1
    expect_commit = point != "P1x"
    if point == "P1x":
        put("C1", not committed and rec.get("forwarded_at") is None, f"proxy {rec}")
    else:
        put("C1", committed and (rec.get("status") or 0) // 100 == 2 and rec.get("revision") is not None, f"proxy {rec}")
    # K1
    if committed:
        conv = row.get("converged_after_close_s")
        bound = BOUND[base]
        put("K1", conv is not None and conv <= bound,
            f"converged {None if conv is None else round(conv, 1)} s after the close (bound {bound:.0f} s); last poll {row.get('last_poll')}")
    else:
        same = final["app"] == pre["app"] and [p["id"] for p in final["pods"]] == [p["id"] for p in pre["pods"]]
        put("K1", same, f"app before {pre['app']} after {final['app']}; pods {len(pre['pods'])} -> {len(final['pods'])}")
    # K2
    if committed:
        fa = final["app"] or {}
        pods_c = [p for p in final["pods"] if p["generation"] == gen_c]
        put("K2", final["deployment"]["state"] == "ready" and fa.get("state") == "ready" and fa.get("ready") == common.PODS
            and fa.get("generation") == gen_c and len(pods_c) == common.PODS and all(p["ready"] for p in pods_c),
            f"deployment {final['deployment']}, app {fa}, pods of generation {gen_c}: {[(p['id'], p['state'], p['ready']) for p in pods_c]}")
    else:
        put("K2", True, "nothing committed")
    # K3
    want_rev = pre["revision"] + (1 if committed else 0)
    put("K3", final["revision"] == want_rev and (not committed or final["revision"] == rec.get("revision")),
        f"revision {final['revision']}; before {pre['revision']}; the daemon's answer {rec.get('revision')}")
    # K4
    grew = len(final["history"]) - len(pre["history"])
    newest = final["history"][0] if final["history"] else None
    put("K4", grew == (1 if committed else 0) and (not committed or newest == rec.get("revision")),
        f"history {len(pre['history'])} -> {len(final['history'])} (newest {newest}); committed revision {rec.get('revision')}")
    # K5
    per_pod: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    gens: dict[str, set] = collections.defaultdict(set)
    for e in row["events"]:
        if e["type"].startswith("pod."):
            per_pod[e["pod"]][e["type"]] += 1
            gens[e["pod"]].add(e["gen"])
    old_ids = {p["id"] for p in pre["pods"]}
    if committed:
        new_ids = {p for p, g in gens.items() if gen_c in g}
        once = all(c["pod.scheduled"] <= 1 for c in per_pod.values())
        good = len(new_ids) == common.PODS and all(
            per_pod[p]["pod.scheduled"] == 1 and per_pod[p]["pod.started"] == 1 and per_pod[p]["pod.ready"] == 1
            and per_pod[p]["pod.failed"] == 0 and per_pod[p]["pod.draining"] == 0 and per_pod[p]["pod.stopped"] == 0
            for p in new_ids)
        others = {p: dict(c) for p, c in per_pod.items() if p not in new_ids}
        others_ok = all(p in old_ids and set(c) <= {"pod.draining", "pod.stopped"} for p, c in others.items())
        listed = {p["id"] for p in final["pods"] if p["generation"] == gen_c}
        put("K5", once and good and others_ok and listed == new_ids,
            f"pods of generation {gen_c}: {sorted(new_ids)}; each scheduled once {once}; others {others}; listed {sorted(listed)}; "
            f"{final['event_pages']} event pages")
    else:
        same = [p["id"] for p in final["pods"]] == [p["id"] for p in pre["pods"]] and all(p["ready"] for p in final["pods"])
        put("K5", not row["events"] and same, f"events of the app {len(row['events'])}; pods {len(pre['pods'])} -> {len(final['pods'])} same ids {same}")
    # K6
    cont = row["containers"]
    if committed:
        newc = {c: i for c, i in cont.items() if i["generation"] == gen_c}
        oldc = {c: i for c, i in cont.items() if i["generation"] != gen_c}
        bad = {"die", "kill", "stop", "restart", "destroy", "oom"}
        good = len(newc) == common.PODS and all(
            i["actions"].count("create") == 1 and i["actions"].count("start") == 1 and not (set(i["actions"]) & bad)
            and i.get("inspect", {}).get("running") is True and i.get("inspect", {}).get("restart_count") == 0
            for i in newc.values())
        old_ok = all(not ({"create", "start", "restart"} & set(i["actions"])) for i in oldc.values())
        put("K6", good and old_ok, f"generation {gen_c}: " + "; ".join(
            f"{i['name']}@{i['machine']} {i['actions']} {i.get('inspect')}" for i in newc.values()) +
            f"; older: {[(i['name'], i['actions']) for i in oldc.values()]}")
    else:
        put("K6", all(not i["actions"] for i in cont.values()), f"containers with events {[(i['name'], i['actions']) for i in cont.values()]}")
    # K7
    got = counts(row)
    if not committed:
        want = {t: 0 for t in EVENT_TYPES}
    elif ref:
        want = {t: PREDICTED[base].get(t, 0) for t in EVENT_TYPES}
    else:
        want = refs.get(base) or {t: PREDICTED[base].get(t, 0) for t in EVENT_TYPES}
    put("K7" if not ref else "KR", got == want, f"{ {t: n for t, n in got.items() if n} } vs {'prediction' if ref else 'reference'} { {t: n for t, n in want.items() if n} }")
    return v


# --------------------------------------------------------------------------------------------------------------- main
def main() -> int:
    log(f"tag {TAG}; python {sys.version.split()[0]}; sdk {nca.__file__}; run {RUN}")
    log(f"uptime {uptime()}")
    st = JUDGE.status()
    log(f"cluster {st.name}: voters {len(st.voter_ids)}, machines {st.machine_count}, revision {st.revision}; judge on {JUDGE.endpoint}; client under test through the proxy to {live.ip_of('m2')}")
    LAST_EVENT[0] = 0
    last_event_id()
    only = {s for s in ARGS.only.split(",") if s}
    plan: list[tuple[str, str, int]] = []
    if not ARGS.no_ref:
        plan += [("ref-new", "ref", 0), ("ref-update", "ref", 0)]
    for rep in range(1, ARGS.reps + 1):
        plan += [("new", p, rep) for p in POINTS]
        if rep == 1:
            plan += [("update", p, 1) for p in POINTS]
    if only:
        plan = [t for t in plan if (t[0] if t[1] == "ref" else f"{t[0]}-{t[1]}-{t[2]}") in only]
    rows: list[dict] = []
    refs: dict[str, dict] = {}
    for seq, (kind, point, rep) in enumerate(plan, 1):
        row = run_case(kind, point, rep, seq, refs)
        rows.append(row)
        if kind.startswith("ref") and row.get("verdicts"):
            refs["update" if kind.endswith("update") else "new"] = counts(row)
        (OUT / "cases" / f"{row['case']}.json").write_text(json.dumps(row, indent=1, default=str))
        if row["harness_error"]:
            log(f"RESULT {row['case']}: HARNESS ERROR")
        else:
            bad = [k for k, (ok, _) in row["verdicts"].items() if not ok]
            log(f"RESULT {row['case']}: {'PASS' if not bad else 'FAIL ' + ','.join(bad)} converged {row.get('converged_after_close_s')}")
            for k, (ok, detail) in row["verdicts"].items():
                if not ok:
                    log(f"   {k} FAIL: {detail[:600]}")
        with gzip.open(OUT / "rows.json.gz", "wt") as f:
            json.dump(rows, f, default=str)
    # summary
    summary: dict = {"tag": TAG, "run": RUN, "cases": len(rows), "by_group": {}}
    for row in rows:
        key = f"{row['kind']}/{row['point']}"
        g = summary["by_group"].setdefault(key, {"cases": 0, "pass": 0, "harness_errors": 0, "fails": collections.Counter()})
        g["cases"] += 1
        if row["harness_error"]:
            g["harness_errors"] += 1
            continue
        bad = [k for k, (ok, _) in row["verdicts"].items() if not ok]
        g["pass"] += not bad
        g["fails"].update(bad)
    for g in summary["by_group"].values():
        g["fails"] = dict(g["fails"])
    log("SUMMARY " + json.dumps(summary["by_group"], sort_keys=True))
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
    ok_all = all(g["pass"] == g["cases"] for g in summary["by_group"].values())
    log(f"uptime {uptime()}")
    PROXY.stop()
    try:
        JUDGE.close()
    except Exception:  # noqa: BLE001
        pass
    return 0 if ok_all else 1


if __name__ == "__main__":
    sys.exit(main())
