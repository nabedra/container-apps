#!/usr/bin/env python3
"""COR-047, live part: a pod only runs on a machine whose architecture its image supports.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). Every machine of the fixture is amd64.
``images.py`` has put three images into the fixture registry (repository ``live/c47r2``): ``amd`` (config linux/amd64),
``arm`` (the same layers, config linux/arm64) and ``multi`` (a manifest list of both). Three apps, all port-less
workers on ``sh -c`` loops that exit 0 on SIGTERM, 0.1 CPU and 32 Mi per pod, one per image:
``amd`` (image ``amd``), ``multi`` (image ``multi``), ``arm`` (image ``arm``).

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
IMG = {"amd": f"{REG}/live/c47r2:amd", "arm": f"{REG}/live/c47r2:arm", "multi": f"{REG}/live/c47r2:multi"}
APPS = ["amd", "multi", "arm"]
EXPECT_PLATFORMS = {"amd": ["linux/amd64"], "arm": ["linux/arm64"], "multi": ["linux/amd64", "linux/arm64"]}
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
READY_WITHIN = 180.0
GONE_WITHIN = 60.0
OBSERVE = 30.0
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
PH1_END_EVENT = 0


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
    seen = {t: IMAGES["images"][t]["platforms"] for t in ("amd", "arm", "multi")}
    check("R1: the registry manifests say amd=[linux/amd64], arm=[linux/arm64], multi=[linux/amd64, linux/arm64]",
          all(sorted(seen[t]) == EXPECT_PLATFORMS[t] for t in seen), seen=seen,
          digests={t: IMAGES["images"][t]["digest"] for t in seen})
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
    check("R0: before the first deploy no machine's Docker holds the arm manifest digest or any image of the repository",
          all(IMAGES["arm_manifest"] not in v and "live/c47r2" not in v for v in held.values()),
          holding=[m for m, v in held.items() if IMAGES["arm_manifest"] in v or "live/c47r2" in v])
    head_ev = events_after(0)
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
    d = c.deploy(*declare({"amd": 3, "multi": 3, "arm": 2}, 1))
    note("phase 1 deployed", deployment=d.id)
    judge_ready("1 deploy", {"amd": 3, "multi": 3}, t_phase[1])
    time.sleep(OBSERVE)
    phase_end("1 deploy", t_phase[1])
    global PH1_END_EVENT
    _e = events_after(cursor)
    PH1_END_EVENT = _e[-1]["id"] if _e else cursor
    gen = {a: api(lambda cl: cl.apps.status(a)).generation for a in APPS}

    # phase 2: scale up
    t_phase[2] = time.time()
    d = c.deploy(*declare({"amd": 5, "multi": 5, "arm": 4}, 1))
    note("phase 2 deployed (scale up)", deployment=d.id)
    judge_ready("2 scale up", {"amd": 5, "multi": 5}, t_phase[2])
    time.sleep(OBSERVE)
    phase_end("2 scale up", t_phase[2])
    gen = {a: api(lambda cl: cl.apps.status(a)).generation for a in APPS}

    # phase 3: rollout (environment change)
    t_phase[3] = time.time()
    d = c.deploy(*declare({"amd": 5, "multi": 5, "arm": 4}, 2))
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
    check("phase 4 restart: apps.restart of the pending app", answers["arm"]["ok"], required=False, answers=answers)
    time.sleep(OBSERVE)
    phase_end("4 restart", t_phase[4])

    # phase 5: stop, hold, start
    t_phase[5] = time.time()
    for a in APPS:
        api(lambda cl: cl.apps.stop(a))
    note("phase 5 stopped all three")
    for a in ("amd", "multi"):
        g = wait_no_pods(a, t_phase[5])
        check(f"phase 5 stop: {a} has no pod listed and reads stopped within {GONE_WITHIN:.0f} s", g is not None, seconds=g)
    time.sleep(OBSERVE)
    t_start = time.time()
    for a in APPS:
        api(lambda cl: cl.apps.start(a))
    note("phase 5 started all three")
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
    arm_final = nca("--json", "app", "pods", "arm")
    RESULTS["cli_arm_pods"] = {"exit": arm_final[0], "stdout": arm_final[1][:1500], "stderr": arm_final[2][:300]}

    # R4: the arm app, phase by phase
    summary = {}
    for name, ph in RESULTS["phases"].items():
        ok_reads = [s for s in pollers["arm"].samples if "error" not in s and s["t0"] >= ph["t0"] and s["t1"] <= ph["t1"]]
        bad = []
        with_pods = 0
        counts = {}
        states = {}
        msgs = set()
        for s in ok_reads:
            if s["pods"]:
                with_pods += 1
            counts[len(s["pods"])] = counts.get(len(s["pods"]), 0) + 1
            st = s["status"]
            for p in s["pods"]:
                states[p["state"]] = states.get(p["state"], 0) + 1
                if p["message"]:
                    msgs.add(p["message"])
            if (st["ready_pods"] or st["running_pods"]
                    or any(p["state"] not in ("pending", "stopped") or p["machine"] is not None or p["ready"] for p in s["pods"])):
                bad.append({"t": round(s["t0"] - ph["t0"], 1), "status": st, "pods": s["pods"]})
        errors = sum(1 for s in pollers["arm"].samples if "error" in s and s["t0"] >= ph["t0"] and s["t1"] <= ph["t1"])
        summary[name] = {"reads": len(ok_reads), "read_errors": errors, "reads_with_pods": with_pods, "pod_count_histogram": counts,
                         "pod_states": states, "violations": len(bad), "messages": sorted(msgs)}
        check(f"R4 {name}: arm: {len(ok_reads)} reads, none shows a placed pod", not bad and with_pods >= MIN_ARM_READS,
              reads=len(ok_reads), reads_with_pods=with_pods, violations=bad[:3])
        check(f"R4 {name}: arm pods say why (names arm64)", bool(msgs) and all("arm64" in m for m in msgs), required=False, messages=sorted(msgs))
    RESULTS["arm_reads"] = summary

    # R5
    per = {}
    for m in MACHINES:
        blocks = parse_ps(ps_logs[m])
        evs = parse_events(ev_logs[m])
        per[m] = {"samples": len(blocks),
                  "arm_listed": sum(1 for b in blocks if any(r[2] == "arm" for r in b[2])),
                  "arm_events": sum(1 for e in evs if e["app"] == "arm"),
                  "amd_listed": sum(1 for b in blocks if any(r[2] == "amd" for r in b[2])),
                  "multi_listed": sum(1 for b in blocks if any(r[2] == "multi" for r in b[2])),
                  "amd_multi_events": sum(1 for e in evs if e["app"] in ("amd", "multi")),
                  "arm_containers_ever": sorted({r[0][:12] for b in blocks for r in b[2] if r[2] == "arm"})}
    RESULTS["per_machine"] = per
    check("R5: no sample of any machine lists a container of arm and no docker event of any machine names one",
          all(v["arm_listed"] == 0 and v["arm_events"] == 0 for v in per.values()) and all(v["samples"] >= 100 for v in per.values()),
          per_machine=per)
    check("R5: the samplers do see containers and events of amd and multi (not vacuous)",
          sum(v["amd_listed"] for v in per.values()) > 0 and sum(v["multi_listed"] for v in per.values()) > 0
          and sum(v["amd_multi_events"] for v in per.values()) > 0, per_machine={m: (v["amd_listed"], v["multi_listed"], v["amd_multi_events"]) for m, v in per.items()})
    evs = events_after(cursor)
    by = {}
    for e in evs:
        by.setdefault((e.get("app_id"), e.get("type")), 0)
        by[(e.get("app_id"), e.get("type"))] += 1
    arm_pod_events = {t: n for (a, t), n in by.items() if a == "arm" and t in ("pod.scheduled", "pod.started", "pod.ready")}
    other = {t: n for (a, t), n in by.items() if a in ("amd", "multi") and t in ("pod.scheduled", "pod.started", "pod.ready")}
    RESULTS["event_counts"] = {f"{a}|{t}": n for (a, t), n in sorted(by.items(), key=lambda x: str(x))}
    check("R5: the cluster event log holds no pod.scheduled, pod.started or pod.ready of arm, and some of amd and multi",
          not arm_pod_events and sum(other.values()) > 0, arm=arm_pod_events, amd_multi=other, events=len(evs))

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

    # C3: separate facts about the arm app (INFO)
    ph1 = RESULTS["phases"]["1 deploy"]
    arm_facts = {"phases": {}}
    for name, ph in RESULTS["phases"].items():
        rd = [s for s in pollers["arm"].samples if "error" not in s and s["t0"] >= ph["t0"] and s["t1"] <= ph["t1"]]
        with_m = [s for s in rd if any(p["machine"] for p in s["pods"])]
        podreads = sum(len(s["pods"]) for s in rd)
        podreads_m = sum(1 for s in rd for p in s["pods"] if p["machine"])
        arm_facts["phases"][name] = {
            "reads": len(rd), "reads_with_a_pod_with_machine": len(with_m), "pod_reads": podreads, "pod_reads_with_machine": podreads_m,
            "first_read_with_machine_s": round(with_m[0]["t0"] - ph["t0"], 2) if with_m else None,
            "last_read_with_machine_s": round(with_m[-1]["t1"] - ph["t0"], 2) if with_m else None,
            "machines_shown": sorted({p["machine"] for s in with_m for p in s["pods"] if p["machine"]}),
            "states_seen_with_machine": sorted({p["state"] for s in with_m for p in s["pods"] if p["machine"]}),
            "max_pods_with_machine_in_one_read": max((sum(1 for p in s["pods"] if p["machine"]) for s in rd), default=0)}
    allr = [s for s in pollers["arm"].samples if "error" not in s]
    allm = [s for s in allr if any(p["machine"] for p in s["pods"])]
    arm_facts["all"] = {"reads": len(allr), "reads_with_machine": len(allm), "pod_reads": sum(len(s["pods"]) for s in allr),
                        "pod_reads_with_machine": sum(1 for s in allr for p in s["pods"] if p["machine"]),
                        "read_errors": sum(1 for s in pollers["arm"].samples if "error" in s)}
    # the settled state: the last read of phase 1 and the first read from which no later read of phase 1 shows a machine
    r1 = [s for s in allr if ph1["t0"] <= s["t0"] <= ph1["t1"]]
    settled_at = None
    for k in range(len(r1) - 1, -1, -1):
        if any(p["machine"] or p["state"] != "pending" for p in r1[k]["pods"]):
            settled_at = r1[k + 1] if k + 1 < len(r1) else None
            break
    else:
        settled_at = r1[0] if r1 else None
    arm_facts["first_deploy"] = {
        "call_wall": ph1["t0"],
        "settled_first_read_s": round(settled_at["t0"] - ph1["t0"], 2) if settled_at else None,
        "settled_read": settled_at,
        "last_read_of_phase": r1[-1] if r1 else None}
    arm_facts["last_read_overall"] = allr[-1] if allr else None
    arm_ev = [e for e in evs if e.get("app_id") == "arm"]
    arm_facts["events"] = {"count": len(arm_ev),
                           "by_type": {t: sum(1 for e in arm_ev if e.get("type") == t) for t in sorted({e.get("type") for e in arm_ev})},
                           "phase1_by_type": {t: sum(1 for e in arm_ev if e.get("type") == t and e["id"] <= PH1_END_EVENT) for t in sorted({e.get("type") for e in arm_ev if e["id"] <= PH1_END_EVENT})},
                           "all": arm_ev[:300]}
    docker_arm = {}
    sampler_gaps = {}
    for m in MACHINES:
        blocks = parse_ps(ps_logs[m])
        evs_m = parse_events(ev_logs[m])
        by_image = sorted({r[0][:12] for b in blocks for r in b[2] if r[2] == "arm" or IMAGES["arm_manifest"] in (r[3] or "") or "c47r2:arm" in (r[3] or "")})
        arm_container_events = [e for e in evs_m if e.get("kind") == "container" and (e["app"] == "arm" or IMAGES["arm_manifest"] in (e.get("image") or "") or "c47r2:arm" in (e.get("image") or ""))]
        arm_image_events = [e for e in evs_m if e.get("kind") == "image" and (IMAGES["arm_manifest"] in (e["id"] or "") or "c47r2:arm" in (e["id"] or "") or IMAGES["arm_manifest"] in (e.get("name") or ""))]
        docker_arm[m] = {"containers_in_samples_by_label_or_image": by_image,
                         "container_events_by_label_or_image": len(arm_container_events),
                         "image_events_of_the_arm_image": [(round(e["t"] - ph1["t0"], 2), e["action"]) for e in arm_image_events][:20],
                         "container_events_of_any_image": len([e for e in evs_m if e.get("kind") == "container"])}
        starts = [b[0] for b in blocks]
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        sampler_gaps[m] = {"samples": len(blocks), "max_gap_s": round(max(gaps), 3) if gaps else None, "gaps_over_1s": sum(1 for g in gaps if g > 1.0),
                           "first_sample_before_first_deploy_s": round(ph1["t0"] - starts[0], 1) if starts else None,
                           "last_sample_after_last_phase_s": round(starts[-1] - RESULTS["phases"]["5 stop/start"]["t1"], 1) if starts else None}
    arm_facts["docker"] = docker_arm
    RESULTS["arm_facts"] = arm_facts
    RESULTS["sampler_gaps"] = sampler_gaps
    for k, v in (("FACT arm reads and machines, all phases", arm_facts["all"]), ("FACT arm first deploy", {kk: vv for kk, vv in arm_facts["first_deploy"].items() if kk not in ("settled_read", "last_read_of_phase")}),
                 ("FACT arm events", {kk: vv for kk, vv in arm_facts["events"].items() if kk != "all"}), ("FACT arm docker", docker_arm), ("FACT sampler gaps", sampler_gaps)):
        check(k, True, required=False, **{"data": v})
    for name, v in arm_facts["phases"].items():
        check(f"FACT arm phase {name}", True, required=False, data=v)

    # INFO
    surge = {}
    for a in ("amd", "multi"):
        rec = [len(s["pods"]) for s in pollers[a].samples if "error" not in s and RESULTS["phases"]["3 rollout"]["t0"] <= s["t0"] <= RESULTS["phases"]["3 rollout"]["t1"]]
        surge[a] = max(rec) if rec else None
    check("INFO: largest number of pods of amd/multi listed in one read during the rollout (scale 5)", True, required=False, max_listed=surge)
    d_arm = IMAGES["arm_manifest"]
    pulled = parallel(lambda m: live.mx(m, "docker", "images", "--digests", "--no-trunc", "--format", "{{.Repository}}@{{.Digest}}", check=False), MACHINES)
    check("INFO: no machine holds an image by the arm manifest digest", all(d_arm not in v for v in pulled.values()), required=False,
          arm_manifest=d_arm, machines_holding=[m for m, v in pulled.items() if d_arm in v])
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
