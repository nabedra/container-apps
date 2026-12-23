#!/usr/bin/env python3
"""COR-047, live part: a pod only runs on a machine whose architecture its image supports.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Every machine of the fixture is amd64.
``images.py`` puts four images into the fixture registry (repository ``live/c47r3``): ``amd`` (linux/amd64), ``arm`` and
``arms2`` (the same layers, config linux/arm64, one OCI and one Docker schema 2 manifest) and ``multi`` (an index of
amd64 and arm64). Four apps, all port-less workers on ``sh -c`` loops that exit 0 on SIGTERM, 0.1 CPU and 32 Mi per
pod, one per image. The expectations below were written for one arm64-only app, ``arm``; see D1 for ``arms2``.

Phases (one action each; after each the apps get their time, ``OBSERVE`` seconds with every read running):
  1 deploy      ``cluster.deploy`` of the three apps: amd 3, multi 3, arm 2 pods.
  2 scale up    deploy again with amd 5, multi 5, arm 4.
  3 rollout     deploy again with the environment changed (V=2): a new generation of every app, rolled out by the daemon
                (the rollout puts new pods beside old ones).
  4 restart     ``apps.restart`` of each of the three (a new rolling generation).
  5 stop/start  ``apps.stop`` of each, held ``OBSERVE`` seconds, then ``apps.start`` of each.

Expectations, fixed before the first run (REQUIRED ones decide the exit status; INFO ones are reported):
  R1  the registry manifests read back are: amd = [linux/amd64], arm = [linux/arm64], multi = both (images.py).
  R2  all 4 machines report architecture amd64 through the API and ``uname -m`` x86_64.
  R3  after each phase amd and multi reach their scale, every pod ready, every pod of the current generation, within
      READY_WITHIN seconds of the action; the pod's machine is a machine of the cluster with architecture amd64.
  R4  during every phase, in every successful read of ``arm`` (status and pods, every 1 s) no pod is placed: every pod
      listed has state ``pending`` (or ``stopped``, for a pod being removed by a stop; it was never placed) with
      no ``machine_id`` and ``ready`` false, ``ready_pods`` and ``running_pods`` are 0; and
      the number of successful reads with at least one pod is at least 10 in each phase (not vacuous), also in
      the phases where the action is a stop (the reads then see the stopped state).
  R5  no sample of ``docker ps -a`` (every 0.3 s + its own run time, on each of the 4 machines, from before the first deploy to the end) lists
      a container of ``arm``, no ``docker events`` of any machine names one (create, start, die, ... of a container
      labelled with app ``arm``), and the event log of the cluster (``nca events``) holds no ``pod.scheduled``,
      ``pod.started`` or ``pod.ready`` of ``arm``. The same sources do show containers and these events for amd and
      multi (so the sampler and the filter can see containers).
  R6  every container of amd and multi seen by the samplers sits on a machine of architecture amd64 (all 4 are).
  INFO: the pending message of the arm pods (expected to name arm64), the largest number of pods of amd/multi listed at
      one time in the rollout (surge), whether a machine holds an image by the arm manifest digest (no pull),
      what ``apps.restart`` of the pending app answered, the deployment states.
  Negative control: the same check on a build of the daemon that ignores the architecture
  (``ignore-architecture.patch``): R4 and R5 must fail (arm pods get a machine, a container of ``arm`` appears).

Changes of the second attempt (on 73ec2a73, after the fix of the image platform), each made before the run, with its
reason; R1 to R6 and the INFO items above stand as they were written for the first attempt, also where the fixer's
observation says they will not hold on the first deploy (R4 and R5 of the arm app: its pods are placed for about 1.5 s
on a first deploy of an image nobody pulled):
  C1  repository ``live/c47r2`` (was ``live/c47``) and another layer text: reason, the brief: "a fresh registry name
      or tag so that no machine has seen the arm64 digest before the first deploy". New check R0 (required): before the
      first deploy no machine's Docker holds an image of the arm manifest digest, and none holds the repository.
  C2  the sampler sleeps 0.3 s between ``docker ps -a`` samples (was 0.8 s): reason, the brief: "sample every machine at
      least once a second". The largest gap between the starts of two samples of each machine, and the number of gaps
      over 1 s, are reported (INFO, not required: the samplers share a loaded laptop).
  C3  separate facts about the arm app, reported and judged by nothing (INFO ``FACT`` lines and ``results.json``
      ``arm_facts``): for how long and in how many reads of how many a pod of arm showed a machine (per phase and in
      all), the events committed for arm (type, count, time after the call, with its pod), whether any container of
      arm existed in any sample of any machine (also by the labels of the container, and by the image of the
      container), Docker's own events about arm (container and image events) per machine, the state and message of the
      arm pods once settled, and the time of the first deploy to that settled state.

Changes of the round of 2026-12-23 (product c73230df, PR #724: the daemon reads a single manifest's platform from its
registry), made before the counted run, each with its reason:
  D1  two arm64-only apps instead of one: ``arm`` (single OCI image manifest, the case that failed) and ``arms2``
      (single Docker schema 2 manifest). Reason: the task of this round. R4, R5 and the facts are judged for each.
  D2  images in a new repository ``live/c47r3`` with explicit media types (images.py), and ``multi`` an OCI index.
      Reason: the docker of another host may push schema 2, which would silently lose the OCI case. R1 checks the
      media types; R0 also checks that the event log holds no app before the first deploy.
  D3  R4 now also requires, in every read, that a pending pod of an arm64-only app carries the reason (it was INFO:
      "names arm64"), and a new required check R4all covers every read from the first deploy call to the end, also the
      reads between two phases. Reason: the task's sentence "from the first read after the first deploy".
  D4  four apps, four pollers. Everything else (phases, bounds, counts, sampler) is as before. COR047_OBSERVE shortens
      the holds for the uncounted shake-out only.
  D5  INFO after the last phase, read only: the Docker version of a machine, what its Docker names for each of the four
      tags (``/distribution``), and how long the first deploy call took.

Usage: check.py OUT_DIR IMAGES_JSON   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Writes OUT_DIR/results.json and OUT_DIR/raw/*.log.gz, prints one CHECK line per judged fact. Exit status 1 when a
required check fails. The admin key is read by live.py and never printed.
"""
import concurrent.futures
import gzip
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError  # noqa: E402

OUT = sys.argv[1]
IMAGES = json.load(open(sys.argv[2]))
MACHINES = ["m1", "m2", "m4", "m3"]
ENDPOINTS = ["m2", "m4", "m1"]
REG = f"{live.SUBNET}.29:5000"
REPO = IMAGES["repository"]
TAGS = ["amd", "arm", "arms2", "multi"]
IMG = {t: f"{REG}/{REPO}:{t}" for t in TAGS}
ARMS = ["arm", "arms2"]
APPS = ["amd", "multi", *ARMS]
ARM_DIGESTS = {a: IMAGES[f"{a}_manifest"] for a in ARMS}
REASON = "no machine has an architecture its image supports (arm64)"
OCI_M = "application/vnd.oci.image.manifest.v1+json"
EXPECT_PLATFORMS = {"amd": ["linux/amd64"], "arm": ["linux/arm64"], "arms2": ["linux/arm64"], "multi": ["linux/amd64", "linux/arm64"]}
EXPECT_TYPES = {"amd": OCI_M, "arm": OCI_M, "arms2": "application/vnd.docker.distribution.manifest.v2+json",
                "multi": "application/vnd.oci.image.index.v1+json"}
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
READY_WITHIN = 180.0
GONE_WITHIN = 60.0
OBSERVE = float(os.environ.get("COR047_OBSERVE", "30"))
MIN_ARM_READS = 10
RESULTS = {"checks": [], "timeline": [], "phases": {}}
T0 = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(v):
    return str(v)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault), flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:500]}")


def sh(*cmd, input=None, timeout=120):
    r = subprocess.run(list(cmd), capture_output=True, text=True, input=input, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


KEY = None
CLIENTS = {}


def client(m):
    k = (threading.get_ident(), m)
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="8s")
    return CLIENTS[k]


def api(fn, order=None):
    err = None
    for m in list(order or ENDPOINTS):
        try:
            return fn(client(m))
        except NotFoundError:
            raise
        except Exception as e:  # noqa: BLE001
            err = e
    raise err


def nca(*args):
    last = None
    for m in ("m1", "m2", "m4"):
        r = subprocess.run(["docker", "exec", live.container(m), "nca", *args], capture_output=True, text=True, timeout=120)
        last = (r.returncode, r.stdout, r.stderr)
        if r.returncode == 0:
            return last
    return last


def events_after(cursor):
    out = []
    while True:
        rc, so, se = nca("--json", "events", "--cursor", str(cursor), "--limit", "500")
        if rc:
            raise RuntimeError(f"nca events: {se}")
        items = json.loads(so)["items"]
        out += items
        if len(items) < 500:
            return out
        cursor = items[-1]["id"]


def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


def parse_ps(text):
    blocks, rows = [], {}
    for line in text.splitlines():
        parts = line.split(" ", 3)
        if len(parts) < 3:
            continue
        t = parts[0]
        if parts[1] == "END":
            try:
                blocks.append((float(t), float(parts[2]), rows.pop(t, [])))
            except ValueError:
                pass
            continue
        alloc, _, image = (parts[3].strip() if len(parts) > 3 else "").partition("|")
        rows.setdefault(t, []).append((parts[1], parts[2], alloc.split("/")[0] if alloc else None, image))
    return sorted(blocks)


def parse_events(text):
    out = []
    for line in text.splitlines():
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("Type") == "image":
            out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e["Actor"]["ID"],
                        "app": None, "name": e.get("Actor", {}).get("Attributes", {}).get("name"), "kind": "image"})
            continue
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        alloc = a.get("nca.alloc", "")
        out.append({"t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0], "id": e["Actor"]["ID"],
                    "app": alloc.split("/")[0] if alloc else None, "name": a.get("name"), "kind": "container",
                    "image": a.get("image")})
    return sorted(out, key=lambda x: x["t"])


def start_samplers():
    src = open(os.path.join(HERE, "sampler.sh")).read()
    for m in MACHINES:
        live.mx(m, "sh", "-c", "cat > /tmp/c47-sampler.sh", input=src)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c47-sampler.sh"], check=True)


def stop_samplers():
    for m in MACHINES:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c47.pid) $(cat /tmp/c47-ev.pid)", check=False)


def pod_row(p):
    return {"id": p.id, "state": p.state, "ready": p.ready, "machine": p.machine_id, "generation": p.generation,
            "message": p.message}


def status_row(st):
    return {"stopped": st.stopped, "running_pods": st.running_pods, "desired_pods": st.desired_pods, "ready_pods": st.ready_pods,
            "pending_pods": st.pending_pods, "generation": st.generation, "revision": st.revision, "state": st.state,
            "message": st.message}


class Poller(threading.Thread):
    """Reads ``apps.status`` and ``apps.pods`` of one app every second; keeps every answer with its times."""

    def __init__(self, app, every=1.0):
        super().__init__(daemon=True)
        self.app, self.every, self.samples, self.halt = app, every, [], threading.Event()

    def run(self):
        while not self.halt.is_set():
            t = time.time()
            rec = {"t0": t}
            try:
                def read(c):
                    return c.apps.status(self.app), c.apps.pods(self.app)
                st, ps = api(read)
                rec.update(status=status_row(st), pods=[pod_row(p) for p in ps])
            except Exception as e:  # noqa: BLE001
                rec["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            rec["t1"] = time.time()
            self.samples.append(rec)
            self.halt.wait(max(0.05, self.every - (time.time() - t)))


def declare(scales, v):
    return [App(a, image=IMG[a], port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi",
                scale=scales[a], env={"V": str(v)}) for a in APPS]


MACHINE_ARCH = {}


def wait_ready(app, scale, t_from, limit=READY_WITHIN, generation_above=None):
    """Poll (own reads, 1 s) until ``scale`` pods, all ready and of the app's current generation. Returns
    (seconds after t_from, status, pods) or None."""
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            st = api(lambda c: c.apps.status(app))
            ps = api(lambda c: c.apps.pods(app))
            if (len(ps) == scale and all(p.ready and p.state == "ready" for p in ps)
                    and all(p.generation == st.generation for p in ps) and st.ready_pods == scale and not st.stopped
                    and (generation_above is None or st.generation > generation_above)):
                return round(time.time() - t_from, 2), status_row(st), [pod_row(p) for p in ps]
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    return None


def wait_no_pods(app, t_from, limit=GONE_WITHIN):
    deadline = time.time() + limit
    while time.time() < deadline:
        try:
            ps = api(lambda c: c.apps.pods(app))
            st = api(lambda c: c.apps.status(app))
            if not ps and st.stopped:
                return round(time.time() - t_from, 2)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1)
    return None


def judge_ready(phase, results, t_from):
    """R3 for amd and multi after a phase's action."""
    for a, scale in results.items():
        got = wait_ready(a, scale, t_from)
        ok = got is not None
        pods = got[2] if got else []
        placed_on_amd64 = ok and all(MACHINE_ARCH.get(p["machine"]) == "amd64" for p in pods)
        check(f"phase {phase}: {a} reaches {scale} ready pods of its current generation within {READY_WITHIN:.0f} s",
              ok, seconds=got[0] if got else None, status=got[1] if got else None,
              pods=[(p["id"], p["machine"], p["generation"]) for p in pods])
        check(f"phase {phase}: every pod of {a} is on an amd64 machine", placed_on_amd64,
              machines=sorted({p["machine"] for p in pods}))


def phase_end(name, t0):
    RESULTS["phases"][name] = {"t0": t0, "t1": time.time(), "load_end": loadavg()}


def main():
    global KEY
    os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
    KEY = live.api_key()
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "load_start": open("/proc/loadavg").read().strip(),
                       "start_wall": time.time(), "images": IMG, "registry": IMAGES}

    # R1 and R2
    seen = {t: IMAGES["images"][t]["platforms"] for t in TAGS}
    types = {t: IMAGES["images"][t]["content_type"] for t in TAGS}
    check("R1: the registry manifests say amd=[linux/amd64] (OCI manifest), arm=[linux/arm64] (OCI manifest), "
          "arms2=[linux/arm64] (Docker schema 2 manifest), multi=[linux/amd64, linux/arm64] (OCI index)",
          all(sorted(seen[t]) == EXPECT_PLATFORMS[t] and types[t] == EXPECT_TYPES[t] for t in TAGS), seen=seen, types=types,
          digests={t: IMAGES["images"][t]["digest"] for t in TAGS})
    RESULTS["meta"]["machine_docker"] = live.mx("m1", "docker", "version", "--format", "{{.Server.Version}}", check=False).strip()
    machines = api(lambda c: c._transport.request("GET", "/v3/machines"))
    items = machines["items"] if isinstance(machines, dict) else machines
    for m in items:
        MACHINE_ARCH[m["id"]] = m.get("architecture")
    uname = {m: live.mx(m, "uname", "-m").strip() for m in MACHINES}
    check("R2: 4 machines, all architecture amd64 in the API and x86_64 by uname", len(items) == 4
          and all(v == "amd64" for v in MACHINE_ARCH.values()) and all(v == "x86_64" for v in uname.values()),
          api={k: v for k, v in MACHINE_ARCH.items()}, uname=uname)

    # C1, R0: before the first deploy no machine holds the arm manifest digest or the repository
    held = parallel(lambda m: live.mx(m, "docker", "images", "--digests", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}}@{{.Digest}}", check=False), MACHINES)
    holding = [m for m, v in held.items() if REPO in v or any(d in v for d in ARM_DIGESTS.values())]
    head_ev = events_after(0)
    app_events = [e for e in head_ev if e.get("app_id")]
    check("R0: before the first deploy no machine's Docker holds an arm64 manifest digest or any image of the repository, "
          "and the event log names no app", not holding and not app_events, holding=holding, app_events=len(app_events))
    cursor = head_ev[-1]["id"] if head_ev else 0
    start_samplers()
    time.sleep(3)
    pollers = {a: Poller(a) for a in APPS}
    for p in pollers.values():
        p.start()
    note("samplers and pollers running", cursor=cursor)
    save()
    c = client("m1")
    t_phase = {}

    # phase 1: deploy
    t_phase[1] = time.time()
    d = c.deploy(*declare({"amd": 3, "multi": 3, "arm": 2, "arms2": 2}, 1))
    RESULTS["first_deploy_call"] = {"t0": t_phase[1], "seconds": round(time.time() - t_phase[1], 2)}
    note("phase 1 deployed", deployment=d.id, call_seconds=RESULTS["first_deploy_call"]["seconds"])
    judge_ready("1 deploy", {"amd": 3, "multi": 3}, t_phase[1])
    time.sleep(OBSERVE)
    phase_end("1 deploy", t_phase[1])
    gen = {a: api(lambda cl: cl.apps.status(a)).generation for a in APPS}

    # phase 2: scale up
    t_phase[2] = time.time()
    d = c.deploy(*declare({"amd": 5, "multi": 5, "arm": 4, "arms2": 4}, 1))
    note("phase 2 deployed (scale up)", deployment=d.id)
    judge_ready("2 scale up", {"amd": 5, "multi": 5}, t_phase[2])
    time.sleep(OBSERVE)
    phase_end("2 scale up", t_phase[2])
    gen = {a: api(lambda cl: cl.apps.status(a)).generation for a in APPS}

    # phase 3: rollout (environment change)
    t_phase[3] = time.time()
    d = c.deploy(*declare({"amd": 5, "multi": 5, "arm": 4, "arms2": 4}, 2))
    note("phase 3 deployed (rollout)", deployment=d.id, generation_before=gen)
    for a in ("amd", "multi"):
        got = wait_ready(a, 5, t_phase[3], generation_above=gen[a])
        check(f"phase 3 rollout: {a} reaches 5 ready pods of a newer generation within {READY_WITHIN:.0f} s", got is not None,
              seconds=got[0] if got else None, status=got[1] if got else None,
              pods=[(p["id"], p["machine"], p["generation"]) for p in (got[2] if got else [])])
        check(f"phase 3 rollout: every pod of {a} is on an amd64 machine", got is not None
              and all(MACHINE_ARCH.get(p["machine"]) == "amd64" for p in got[2]))
    time.sleep(OBSERVE)
    phase_end("3 rollout", t_phase[3])
    gen = {a: api(lambda cl: cl.apps.status(a)).generation for a in APPS}

    # phase 4: restart
    t_phase[4] = time.time()
    answers = {}
    for a in APPS:
        try:
            r = c.apps.restart(a)
            answers[a] = {"ok": True, "deployment": getattr(r, "id", str(r))}
        except Exception as e:  # noqa: BLE001
            answers[a] = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    note("phase 4 restart", answers=answers, generation_before=gen)
    for a in ("amd", "multi"):
        got = wait_ready(a, 5, t_phase[4], generation_above=gen[a])
        check(f"phase 4 restart: {a} reaches 5 ready pods of a newer generation within {READY_WITHIN:.0f} s", got is not None,
              seconds=got[0] if got else None, status=got[1] if got else None,
              pods=[(p["id"], p["machine"], p["generation"]) for p in (got[2] if got else [])])
        check(f"phase 4 restart: every pod of {a} is on an amd64 machine", got is not None
              and all(MACHINE_ARCH.get(p["machine"]) == "amd64" for p in got[2]))
    check("phase 4 restart: apps.restart of the pending apps", all(answers[a]["ok"] for a in ARMS), required=False, answers=answers)
    time.sleep(OBSERVE)
    phase_end("4 restart", t_phase[4])

    # phase 5: stop, hold, start
    t_phase[5] = time.time()
    for a in APPS:
        api(lambda cl: cl.apps.stop(a))
    note("phase 5 stopped all four")
    for a in ("amd", "multi"):
        g = wait_no_pods(a, t_phase[5])
        check(f"phase 5 stop: {a} has no pod listed and reads stopped within {GONE_WITHIN:.0f} s", g is not None, seconds=g)
    time.sleep(OBSERVE)
    t_start = time.time()
    for a in APPS:
        api(lambda cl: cl.apps.start(a))
    note("phase 5 started all four")
    for a in ("amd", "multi"):
        got = wait_ready(a, 5, t_start)
        check(f"phase 5 start: {a} reaches 5 ready pods within {READY_WITHIN:.0f} s", got is not None,
              seconds=got[0] if got else None, status=got[1] if got else None,
              pods=[(p["id"], p["machine"], p["generation"]) for p in (got[2] if got else [])])
        check(f"phase 5 start: every pod of {a} is on an amd64 machine", got is not None
              and all(MACHINE_ARCH.get(p["machine"]) == "amd64" for p in got[2]))
    time.sleep(OBSERVE)
    phase_end("5 stop/start", t_phase[5])
    RESULTS["phases"]["5 stop/start"]["t_start_call"] = t_start

    # collect
    for p in pollers.values():
        p.halt.set()
    time.sleep(2)
    ps_logs = parallel(lambda m: live.mx(m, "cat", "/tmp/c47-ps.log", timeout=60), MACHINES)
    ev_logs = parallel(lambda m: live.mx(m, "cat", "/tmp/c47-events.log", timeout=60), MACHINES)
    stop_samplers()
    for m in MACHINES:
        for kind, text in (("ps", ps_logs[m]), ("events", ev_logs[m])):
            with gzip.open(os.path.join(OUT, "raw", f"{m}-{kind}.log.gz"), "wt") as f:
                f.write(text)
    for a, p in pollers.items():
        with gzip.open(os.path.join(OUT, "raw", f"poll-{a}.json.gz"), "wt") as f:
            json.dump(p.samples, f)
    finals = {a: nca("--json", "app", "pods", a) for a in ARMS}
    RESULTS["cli_arm_pods"] = {a: {"exit": r[0], "stdout": r[1][:1500], "stderr": r[2][:300]} for a, r in finals.items()}

    def placed(s):
        st = s["status"]
        return bool(st["ready_pods"] or st["running_pods"]
                    or any(p["state"] not in ("pending", "stopped") or p["machine"] is not None or p["ready"] for p in s["pods"]))

    def unexplained(s):
        return not s["status"]["stopped"] and any(p["state"] == "pending" and p["message"] != REASON for p in s["pods"])

    # R4: each arm64-only app, phase by phase, then every read from the first deploy call on
    summary = {}
    t_first = t_phase[1]
    for app in ARMS:
        samples = pollers[app].samples
        summary[app] = {}
        for name, ph in RESULTS["phases"].items():
            ok_reads = [s for s in samples if "error" not in s and s["t0"] >= ph["t0"] and s["t1"] <= ph["t1"]]
            bad = [s for s in ok_reads if placed(s)]
            silent = [s for s in ok_reads if unexplained(s)]
            with_pods = sum(1 for s in ok_reads if s["pods"])
            counts, states, msgs = {}, {}, set()
            for s in ok_reads:
                counts[len(s["pods"])] = counts.get(len(s["pods"]), 0) + 1
                for p in s["pods"]:
                    states[p["state"]] = states.get(p["state"], 0) + 1
                    if p["message"]:
                        msgs.add(p["message"])
            errors = sum(1 for s in samples if "error" in s and s["t0"] >= ph["t0"] and s["t1"] <= ph["t1"])
            summary[app][name] = {"reads": len(ok_reads), "read_errors": errors, "reads_with_pods": with_pods,
                                  "pod_count_histogram": counts, "pod_states": states, "reads_placed": len(bad),
                                  "reads_pending_without_reason": len(silent), "messages": sorted(msgs)}
            check(f"R4 {name}: {app}: {len(ok_reads)} reads, none shows a placed pod", not bad and with_pods >= MIN_ARM_READS,
                  reads=len(ok_reads), reads_with_pods=with_pods, reads_placed=len(bad), violations=bad[:3])
            check(f"R4 {name}: {app}: every pending pod carries the reason", not silent and with_pods >= MIN_ARM_READS,
                  reads_without_reason=len(silent), violations=silent[:3], messages=sorted(msgs))
        after = [s for s in samples if "error" not in s and s["t0"] >= t_first]
        bad = [s for s in after if placed(s)]
        silent = [s for s in after if unexplained(s)]
        with_pods = [s for s in after if s["pods"]]
        errs = [(round(s["t0"] - t_first, 2), s["error"]) for s in samples if "error" in s and s["t0"] >= t_first]
        summary[app]["all"] = {
            "reads": len(after), "reads_with_pods": len(with_pods), "pod_reads": sum(len(s["pods"]) for s in after),
            "pod_reads_with_machine": sum(1 for s in after for p in s["pods"] if p["machine"]),
            "reads_placed": len(bad), "reads_pending_without_reason": len(silent),
            "first_read_with_pods_s": round(with_pods[0]["t0"] - t_first, 2) if with_pods else None,
            "first_read_with_pods": with_pods[0] if with_pods else None, "last_read": after[-1] if after else None,
            "read_errors": errs[:10]}
        check(f"R4all: {app}: from the first deploy call to the end every read shows no placed pod and every pending pod "
              "with the reason", bool(with_pods) and not bad and not silent, reads=len(after), reads_placed=len(bad),
              reads_without_reason=len(silent), first=(bad + silent)[:3])
    RESULTS["arm_reads"] = summary

    # R5
    per = {}
    facts_docker = {}
    sampler_gaps = {}
    for m in MACHINES:
        blocks = parse_ps(ps_logs[m])
        evs_m = parse_events(ev_logs[m])
        row = {"samples": len(blocks),
               "amd_listed": sum(1 for b in blocks if any(r[2] == "amd" for r in b[2])),
               "multi_listed": sum(1 for b in blocks if any(r[2] == "multi" for r in b[2])),
               "amd_multi_events": sum(1 for e in evs_m if e["app"] in ("amd", "multi")),
               "container_events_of_any_app": sum(1 for e in evs_m if e.get("kind") == "container")}
        facts_docker[m] = {}
        for app in ARMS:
            digest, tag = ARM_DIGESTS[app], f"{REPO}:{app}"

            def of_app(image):
                image = image or ""
                return digest in image or image.endswith(tag)

            listed = [r for b in blocks for r in b[2] if r[2] == app or of_app(r[3])]
            row[f"{app}_listed"] = sum(1 for b in blocks if any(r[2] == app or of_app(r[3]) for r in b[2]))
            row[f"{app}_events"] = sum(1 for e in evs_m if e.get("kind") == "container" and (e["app"] == app or of_app(e.get("image"))))
            row[f"{app}_containers_ever"] = sorted({r[0][:12] for r in listed})
            image_events = [e for e in evs_m if e.get("kind") == "image" and (digest in (e["id"] or "") or digest in (e.get("name") or "")
                                                                             or (e["id"] or "").endswith(tag))]
            facts_docker[m][app] = [(round(e["t"] - t_first, 2), e["action"]) for e in image_events][:20]
        per[m] = row
        starts = [b[0] for b in blocks]
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        sampler_gaps[m] = {"samples": len(blocks), "max_gap_s": round(max(gaps), 3) if gaps else None,
                           "gaps_over_1s": sum(1 for g in gaps if g > 1.0),
                           "first_sample_before_first_deploy_s": round(t_first - starts[0], 1) if starts else None,
                           "last_sample_after_last_phase_s": round(starts[-1] - RESULTS["phases"]["5 stop/start"]["t1"], 1) if starts else None}
    RESULTS["per_machine"] = per
    RESULTS["sampler_gaps"] = sampler_gaps
    evs = events_after(cursor)
    by = {}
    for e in evs:
        by[(e.get("app_id"), e.get("type"))] = by.get((e.get("app_id"), e.get("type")), 0) + 1
    RESULTS["event_counts"] = {f"{a}|{t}": n for (a, t), n in sorted(by.items(), key=lambda x: str(x))}
    other = {f"{a}|{t}": n for (a, t), n in by.items() if a in ("amd", "multi") and t in ("pod.scheduled", "pod.started", "pod.ready")}
    for app in ARMS:
        check(f"R5: {app}: no sample of any machine lists a container of it and no docker event of any machine names one",
              all(v[f"{app}_listed"] == 0 and v[f"{app}_events"] == 0 and v["samples"] >= 100 for v in per.values()),
              per_machine={m: (v["samples"], v[f"{app}_listed"], v[f"{app}_events"]) for m, v in per.items()})
        pod_events = {t: n for (a, t), n in by.items() if a == app and t in ("pod.scheduled", "pod.started", "pod.ready")}
        check(f"R5: {app}: the cluster event log holds no pod.scheduled, pod.started or pod.ready of it, and some of amd and multi",
              not pod_events and sum(other.values()) > 0, app_events=pod_events, amd_multi=other, events=len(evs))
    check("R5: the samplers do see containers and events of amd and multi (not vacuous)",
          sum(v["amd_listed"] for v in per.values()) > 0 and sum(v["multi_listed"] for v in per.values()) > 0
          and sum(v["amd_multi_events"] for v in per.values()) > 0,
          per_machine={m: (v["amd_listed"], v["multi_listed"], v["amd_multi_events"]) for m, v in per.items()})

    # R6 by machine of each container seen
    seen_machines = {}
    for m in MACHINES:
        for b in parse_ps(ps_logs[m]):
            for r in b[2]:
                if r[2] in ("amd", "multi"):
                    seen_machines.setdefault(m, set()).add(r[2])
    check("R6: every machine that held a container of amd or multi has architecture amd64",
          bool(seen_machines) and all(MACHINE_ARCH.get(f"{int(m[1:]):016d}") == "amd64" for m in seen_machines),
          machines={m: sorted(v) for m, v in seen_machines.items()})

    # facts about the arm64-only apps (INFO)
    facts = {"docker_image_events_of_the_arm_images": facts_docker, "apps": {}}
    for app in ARMS:
        mine = [e for e in evs if e.get("app_id") == app]
        facts["apps"][app] = {"events_by_type": {t: sum(1 for e in mine if e.get("type") == t) for t in sorted({e.get("type") for e in mine})},
                              "events": mine[:100]}
    RESULTS["arm_facts"] = facts
    check("FACT arm images pulled (docker image events per machine, seconds after the first deploy call)", True, required=False, data=facts_docker)
    check("FACT arm events", True, required=False, data={a: f["events_by_type"] for a, f in facts["apps"].items()})
    for app in ARMS:
        check(f"FACT {app} all reads", True, required=False,
              data={k: v for k, v in summary[app]["all"].items() if k != "last_read"})
    check("FACT sampler gaps", True, required=False, data=sampler_gaps)
    named = {}
    for tag in TAGS:
        out = live.mx("m1", "sh", "-c", f"curl -s --unix-socket /var/run/docker.sock http://localhost/distribution/{IMG[tag]}/json", check=False)
        try:
            d = json.loads(out)
            named[tag] = {"media_type": d["Descriptor"]["mediaType"], "platforms": d.get("Platforms")}
        except (ValueError, KeyError):
            named[tag] = {"answer": out[:200]}
    check("FACT what the machine's Docker names per tag (read after the last phase)", True, required=False,
          docker=RESULTS["meta"]["machine_docker"], data=named)

    # INFO
    surge = {}
    for a in ("amd", "multi"):
        rec = [len(s["pods"]) for s in pollers[a].samples if "error" not in s and RESULTS["phases"]["3 rollout"]["t0"] <= s["t0"] <= RESULTS["phases"]["3 rollout"]["t1"]]
        surge[a] = max(rec) if rec else None
    check("INFO: largest number of pods of amd/multi listed in one read during the rollout (scale 5)", True, required=False, max_listed=surge)
    pulled = parallel(lambda m: live.mx(m, "docker", "images", "--digests", "--no-trunc", "--format", "{{.Repository}}@{{.Digest}}", check=False), MACHINES)
    holders = {a: [m for m, v in pulled.items() if d in v] for a, d in ARM_DIGESTS.items()}
    check("INFO: no machine holds an image by an arm64-only manifest digest", not any(holders.values()), required=False,
          machines_holding=holders)
    RESULTS["meta"]["load_end"] = open("/proc/loadavg").read().strip()
    bad = [x for x in RESULTS["checks"] if x["required"] and not x["ok"]]
    n = sum(1 for x in RESULTS["checks"] if x["required"])
    print(f"SUMMARY required checks failing {len(bad)} of {n}")
    for x in bad:
        print("FAILED " + x["check"])
    RESULTS["summary"] = {"failing_required": len(bad), "required": n}
    save()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
