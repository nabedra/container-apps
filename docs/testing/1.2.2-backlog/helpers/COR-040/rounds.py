#!/usr/bin/env python3
"""Driver of COR-040 on a live cluster made by ``~/nca123/bin/live`` (``LIVE_PREFIX``, ``LIVE_SUBNET_PREFIX``, ``LIVE_CLONE``).

    PYTHONPATH=sdk/python/src python3 rounds.py OUT_DIR [--phases A,B,C] [--seeds 1-50] [--width 5] [--budget-min 45]

Phases (the expectations are in EXPECTATIONS.md, written before the run):
  A  the named rounds: ``canon`` (3 pods, absent image, health 10 s after start, SIGTERM exit 5 s later, scale to 0), ``ignore``
     (a process that ignores SIGTERM: draining ends at the stop deadline), ``f1`` (a tag that does not exist), and the failures
     ``fpull`` (a layer missing from the registry), ``fstart`` (a command that does not exist), ``fcrash`` (exit 3 after 2 s).
  B  seeded rounds, several at once (``--width``): each seed chooses the number of pods, the time to readiness, the stop time,
     whether the image is cached on every machine, a job run beside the app and a scale-down while pods still start.
  C  ``unknown``: a worker is paused until its pods read ``unknown``, then resumed.

Every round is watched by a leader and a follower raw poller (200 ms) and by ``nca --json app pods`` every 2 s (see observe.py);
the pods of job runs are read through the machines' pod lists. Output: polls.jsonl.gz, rounds.jsonl, stats.json, meta.json,
load.tsv. ``check.py OUT_DIR`` judges them.
"""
import argparse
import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import fixture  # noqa: E402
import live  # noqa: E402
import observe  # noqa: E402
from nabedra_container_apps import App, Cluster, Job  # noqa: E402

MACHINES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
RATE = "24mbit"  # registry egress limit during the run
TERMINAL_RUN = ("succeeded", "failed", "cancelled", "skipped")


def plan(seed):
    """Everything a seed decides. ``random.Random`` with a str seed is deterministic."""
    r = random.Random(f"COR-040/{seed}")
    n = r.randint(1, 4)
    shrink = r.random() < 0.4
    return {
        "seed": seed, "id": f"c40s{seed:02d}", "img": f"c40s{seed:02d}", "n": n,
        "ready_after": r.choice([0, 1, 2, 3, 4, 6, 8]), "term": r.choice([0, 1, 2, 3, 5]),
        "cached": r.random() < 1 / 3, "ballast": r.choice([4, 5, 6, 8]),
        "job": r.random() < 0.4, "run_for": r.choice([2, 3, 4, 6]), "job_delay": r.choice([0.0, 0.5, 1.0, 2.0, 4.0]),
        "shrink": shrink, "shrink_delay": r.choice([0.3, 0.8, 1.5, 2.5, 4.0]), "shrink_to": r.randint(0, n - 1),
        "stop": r.random() < 0.25,  # the last step is apps.stop instead of a deploy with scale 0
    }


class Ctx:
    def __init__(self, out):
        self.out = out
        self.leader, self.follower, self.cli = self.pick_machines()
        self.obs = observe.Observers(out, self.leader, self.follower, self.cli, MACHINES)
        self.lock = threading.Lock()
        self.rounds = open(os.path.join(out, "rounds.jsonl"), "w")

    @staticmethod
    def pick_machines():
        st = live.cli("m1", "cluster", "status")
        leader = f"m{int(st['leader_id'])}"
        rest = [m for m in CONTROLLERS if m != leader]
        return leader, rest[0], rest[1]

    def cluster(self):
        return Cluster(f"https://{live.ip_of('m4')}:7400", api_key=live.api_key(), timeout="8s")

    def save(self, res):
        with self.lock:
            self.rounds.write(json.dumps(res, default=str) + "\n")
            self.rounds.flush()


class Round:
    """Events and helpers of one round."""

    def __init__(self, ctx, spec):
        self.ctx, self.spec = ctx, spec
        self.events = []
        self.c = ctx.cluster()
        self.id = spec["id"]

    def mark(self, name, **kw):
        self.events.append({"t": round(observe.now(), 3), "e": name, **kw})

    def leader_rows(self):
        ps = self.ctx.obs.pollers.get(self.id)
        return ps[0].last_rows if ps else None

    def wait_rows(self, what, pred, timeout):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            rows = self.leader_rows()
            if pred(rows):
                return True
            time.sleep(0.1)
        self.mark("timeout", what=what, after=timeout)
        return False

    def app(self, scale, **extra):
        s = self.spec
        env = {"READY_AFTER": str(s["ready_after"]), "TERM_DELAY": str(s["term"])}
        kw = dict(image=extra.pop("image", None) or self.image, port=8080, health="/health", env=env, reserved_cpu=0.1,
                  reserved_memory="32Mi", scale=scale)
        kw.update(extra)
        return App(self.id, **kw)

    def prepare_image(self, ballast=None):
        s = self.spec
        self.image = fixture.build_push(s["img"], ballast_mib=ballast or s["ballast"])
        before = {m: fixture.machine_has(m, s["img"]) for m in MACHINES}
        if s.get("cached"):
            for m in MACHINES:
                fixture.machine_pull(m, self.image)
        after = {m: fixture.machine_has(m, s["img"]) for m in MACHINES}
        self.mark("image", ref=self.image, cached=bool(s.get("cached")), on_machines_before_pull=before, on_machines_at_deploy=after)

    def remove_image(self):
        for m in MACHINES:
            fixture.machine_rmi(m, self.spec["img"])

    def remove_app(self):
        for attempt in range(30):
            try:
                self.c.apps.remove(self.id)
                self.mark("removed")
                return
            except Exception as e:  # noqa: BLE001
                if attempt == 29:
                    self.mark("remove_failed", error=f"{type(e).__name__}: {e}"[:200])
                time.sleep(1)

    def finish_watch(self):
        time.sleep(0.8)
        self.ctx.obs.stop(self.id)


def run_round(ctx, spec):
    """One seeded round or the named round ``canon`` / ``ignore``."""
    rd = Round(ctx, spec)
    res = {"kind": spec.get("kind", "seed"), "spec": spec, "events": rd.events, "error": None}
    jid = spec["id"] + "j"
    run = None
    try:
        rd.prepare_image()
        ctx.obs.watch_app(rd.id)
        time.sleep(0.6)
        objs = [rd.app(spec["n"])]
        if spec.get("job"):
            objs.append(Job(jid, image=rd.image, env={"RUN_FOR": str(spec["run_for"])}, reserved_cpu=0.1, reserved_memory="32Mi"))
        rd.mark("deploy", scale=spec["n"], job=bool(spec.get("job")))
        t_dep = time.monotonic()
        d = rd.c.deploy(*objs)
        rd.mark("deployed", deployment=getattr(d, "id", None))
        sched = []
        if spec.get("job"):
            sched.append((spec["job_delay"], "run"))
        if spec.get("shrink"):
            sched.append((spec["shrink_delay"], "shrink"))
        target = spec["n"]
        for delay, kind in sorted(sched):
            wait = t_dep + delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            if kind == "run":
                run = rd.c.jobs.run(jid)
                rd.mark("run", run=run.id)
            else:
                rd.mark("scale", to=spec["shrink_to"], rows=[r[2] for r in (rd.leader_rows() or [])])
                rd.c.deploy(rd.app(spec["shrink_to"]))
                target = spec["shrink_to"]
        if target:
            ok = rd.wait_rows("ready", lambda rows: rows is not None and len(rows) == target and all(r[2] == "ready" for r in rows), 150)
        else:
            ok = rd.wait_rows("empty", lambda rows: rows == [], 90)
        rd.mark("settled", ok=ok, target=target, rows=[[r[2], r[4]] for r in (rd.leader_rows() or [])])
        time.sleep(1.5)
        if target:
            if spec.get("stop"):
                rd.mark("stop", pods=len(rd.leader_rows() or []))
                rd.c.apps.stop(rd.id)
            else:
                rd.mark("scale0", pods=len(rd.leader_rows() or []))
                rd.c.deploy(rd.app(0))
            limit = 90 if spec["term"] == "ignore" else 60
            rd.mark("emptied", ok=rd.wait_rows("empty", lambda rows: rows == [], limit))
        time.sleep(1.0)
        if run is not None:
            t0 = time.monotonic()
            state = None
            while time.monotonic() - t0 < 60:
                state = rd.c.jobs.runs.get(run.id).state
                if state in TERMINAL_RUN:
                    break
                time.sleep(0.5)
            rd.mark("run_done", state=state)
            for attempt in range(40):
                try:
                    rd.c.jobs.remove(jid)
                    break
                except Exception as e:  # noqa: BLE001
                    if attempt == 39:
                        rd.mark("job_remove_failed", error=f"{type(e).__name__}: {e}"[:200])
                    time.sleep(1)
        elif spec.get("job"):
            try:
                rd.c.jobs.remove(jid)
            except Exception:  # noqa: BLE001
                pass
        rd.remove_app()
    except Exception as e:  # noqa: BLE001
        res["error"] = "".join(traceback.format_exception(e))[-1500:]
        try:
            rd.remove_app()
        except Exception:  # noqa: BLE001
            pass
    finally:
        rd.finish_watch()
        try:
            rd.remove_image()
        except Exception:  # noqa: BLE001
            pass
    ctx.save(res)
    return res


FAIL_KINDS = {
    "fpull": {"id": "c40fpull", "n": 1, "limit": 150, "hold": 3},
    "fstart": {"id": "c40fstart", "n": 1, "limit": 60, "hold": 15},
    "fcrash": {"id": "c40fcrash", "n": 2, "limit": 60, "hold": 25},
}


def run_fail(ctx, kind):
    """A pod whose pull, start or run fails: it must show ``failed`` (order judged up to the first ``failed``)."""
    k = FAIL_KINDS[kind]
    spec = {"kind": kind, "id": k["id"], "img": k["id"], "n": k["n"], "ready_after": 0, "term": 0, "cached": False, "ballast": 6}
    rd = Round(ctx, spec)
    res = {"kind": kind, "spec": spec, "events": rd.events, "error": None}
    try:
        rd.prepare_image()
        if kind == "fpull":
            digest, size = fixture.registry_drop_layer(spec["img"])
            rd.mark("layer_dropped", digest=digest, size=size)
        ctx.obs.watch_app(rd.id)
        time.sleep(0.6)
        if kind == "fpull":
            app = rd.app(k["n"])
        else:  # a command that does not exist, or one that exits 3 after 2 s: no port, no health path
            cmd = ["/nonexistent"] if kind == "fstart" else ["sh", "-c", "sleep 2; exit 3"]
            app = App(rd.id, image=rd.image, command=cmd, reserved_cpu=0.1, reserved_memory="32Mi", scale=k["n"])
        rd.mark("deploy", scale=k["n"])
        rd.c.deploy(app)
        rd.mark("deployed")
        ok = rd.wait_rows("failed", lambda rows: bool(rows) and any(r[2] == "failed" for r in rows), k["limit"])
        rd.mark("failed_seen", ok=ok, rows=[[r[2], r[5][:80]] for r in (rd.leader_rows() or [])])
        time.sleep(k["hold"])
        rd.mark("hold_end", rows=[[r[2], r[5][:80]] for r in (rd.leader_rows() or [])])
        rd.remove_app()
        rd.wait_rows("gone", lambda rows: rows is None or rows == [], 90)
        rd.mark("gone", rows=rd.leader_rows())
    except Exception as e:  # noqa: BLE001
        res["error"] = "".join(traceback.format_exception(e))[-1500:]
    finally:
        rd.finish_watch()
        try:
            rd.remove_image()
        except Exception:  # noqa: BLE001
            pass
    ctx.save(res)
    return res


def run_f1(ctx):
    """A tag that does not exist: what the deploy answers, and that nothing is left."""
    spec = {"kind": "f1", "id": "c40f1"}
    rd = Round(ctx, spec)
    res = {"kind": "f1", "spec": spec, "events": rd.events, "error": None}
    ref = f"{fixture.REG}/live/c40nosuch:nope"
    try:
        fixture.build_push("c40nosuch")  # the repository exists, the tag `nope` does not
        raw = observe.RawClient(ctx.leader)
        try:
            rd.c.deploy(App(rd.id, image=ref, port=8080, scale=1, reserved_cpu=0.1, reserved_memory="32Mi"))
            rd.mark("deploy_accepted")
        except Exception as e:  # noqa: BLE001
            rd.mark("deploy_refused", type=type(e).__name__, text=str(e)[:300],
                    code=getattr(e, "code", None), field=getattr(e, "field", None))
        time.sleep(3)
        st_app, _ = raw.get(f"/v3/apps/{rd.id}")
        st_pods, _ = raw.get(f"/v3/apps/{rd.id}/pods")
        rd.mark("after", app_http=st_app, pods_http=st_pods, apps=[a.id for a in rd.c.apps.list()])
        raw.close()
    except Exception as e:  # noqa: BLE001
        res["error"] = "".join(traceback.format_exception(e))[-1500:]
    finally:
        try:
            for m in MACHINES:
                fixture.machine_rmi(m, "c40nosuch")
        except Exception:  # noqa: BLE001
            pass
    ctx.save(res)
    return res


def run_unknown(ctx):
    """Pause the worker m3 until a pod reads ``unknown``, resume it, watch what the pods read."""
    spec = {"kind": "unknown", "id": "c40unk", "img": "c40unk", "n": 4, "ready_after": 1, "term": 1, "cached": False, "ballast": 4}
    rd = Round(ctx, spec)
    res = {"kind": "unknown", "spec": spec, "events": rd.events, "error": None}
    paused = False
    try:
        rd.prepare_image()
        ctx.obs.watch_app(rd.id)
        ctx.obs.watch_machines()
        time.sleep(0.6)
        rd.mark("deploy", scale=4)
        rd.c.deploy(rd.app(4))
        ok = rd.wait_rows("ready", lambda rows: rows is not None and len(rows) == 4 and all(r[2] == "ready" for r in rows), 120)
        time.sleep(3)
        rows = rd.leader_rows() or []
        rd.mark("ready", ok=ok, machines=sorted(r[4] for r in rows))
        subprocess.run(["docker", "pause", live.container("m3")], check=True, capture_output=True)
        paused = True
        rd.mark("pause", machine="m3")
        seen = rd.wait_rows("unknown", lambda rows: bool(rows) and any(r[2] == "unknown" for r in rows), 150)
        rd.mark("unknown_seen", ok=seen, rows=[[r[0], r[2], r[4], r[5][:60]] for r in (rd.leader_rows() or [])])
        time.sleep(20)
        rd.mark("hold_end", rows=[[r[0], r[2], r[4], r[5][:60]] for r in (rd.leader_rows() or [])])
        subprocess.run(["docker", "unpause", live.container("m3")], check=True, capture_output=True)
        paused = False
        rd.mark("resume", machine="m3")
        ok = rd.wait_rows("ready_again", lambda rows: rows is not None and len(rows) == 4 and all(r[2] == "ready" for r in rows), 120)
        rd.mark("ready_again", ok=ok, rows=[[r[0], r[2], r[4], r[5][:60]] for r in (rd.leader_rows() or [])])
        time.sleep(8)
        rd.mark("after_resume", rows=[[r[0], r[2], r[4], r[5][:60]] for r in (rd.leader_rows() or [])])
        rd.remove_app()
        rd.wait_rows("gone", lambda rows: rows is None or rows == [], 60)
    except Exception as e:  # noqa: BLE001
        res["error"] = "".join(traceback.format_exception(e))[-1500:]
    finally:
        if paused:
            subprocess.run(["docker", "unpause", live.container("m3")], capture_output=True)
        rd.finish_watch()
        ctx.obs.stop("machines")
        try:
            rd.remove_image()
        except Exception:  # noqa: BLE001
            pass
    ctx.save(res)
    return res


def load_sampler(path, stop):
    t0 = time.monotonic()
    with open(path, "w") as f:
        f.write("t\tload1\tload5\tload15\n")
        while not stop.is_set():
            with open("/proc/loadavg") as g:
                a = g.read().split()[:3]
            f.write(f"{time.monotonic() - t0:.0f}\t" + "\t".join(a) + "\n")
            f.flush()
            stop.wait(15)


def parse_seeds(text):
    a, _, b = text.partition("-")
    return list(range(int(a), int(b or a) + 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--phases", default="A,B,C")
    ap.add_argument("--seeds", default="1-50")
    ap.add_argument("--width", type=int, default=5)
    ap.add_argument("--budget-min", type=float, default=45)
    a = ap.parse_args()
    os.makedirs(a.out, exist_ok=True)
    ctx = Ctx(a.out)
    stop = threading.Event()
    threading.Thread(target=load_sampler, args=(os.path.join(a.out, "load.tsv"), stop), daemon=True).start()
    meta = {"leader": ctx.leader, "follower": ctx.follower, "cli": ctx.cli, "nca_bin": os.environ.get("NCA_BIN"),
            "rate": RATE, "phases": a.phases, "seeds": a.seeds, "width": a.width, "budget_min": a.budget_min,
            "load_at_start": open("/proc/loadavg").read().split()[:3], "started_utc": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())}
    print("throttle", fixture.throttle(RATE), flush=True)
    phases = a.phases.split(",")
    try:
        if "A" in phases:
            t = time.monotonic()
            ctx.obs.watch_machines()
            print("A canon", flush=True)
            canon = {"kind": "canon", "id": "c40canon", "img": "c40canon", "n": 3, "ready_after": 10, "term": 5, "cached": False,
                     "ballast": 6, "job": False, "shrink": False}
            run_round(ctx, canon)
            print("A ignore, f1, fpull, fstart, fcrash", flush=True)
            ign = {"kind": "ignore", "id": "c40ignore", "img": "c40ignore", "n": 1, "ready_after": 1, "term": "ignore", "cached": False,
                   "ballast": 4, "job": False, "shrink": False}
            jobs = [threading.Thread(target=run_round, args=(ctx, ign)), threading.Thread(target=run_f1, args=(ctx,))]
            jobs += [threading.Thread(target=run_fail, args=(ctx, k)) for k in FAIL_KINDS]
            for j in jobs:
                j.start()
            for j in jobs:
                j.join()
            meta["phase_A_s"] = round(time.monotonic() - t, 1)
            ctx.obs.stop("machines")
        if "B" in phases:
            t0 = time.monotonic()
            todo = queue.Queue()
            for s in parse_seeds(a.seeds):
                todo.put(s)
            done, lock = [], threading.Lock()
            ctx.obs.watch_machines()

            def worker():
                while time.monotonic() - t0 < a.budget_min * 60:
                    try:
                        s = todo.get_nowait()
                    except queue.Empty:
                        return
                    r = run_round(ctx, plan(s))
                    with lock:
                        done.append(s)
                        print(f"seed {s} done at {time.monotonic() - t0:.0f} s error={bool(r['error'])}", flush=True)

            ws = [threading.Thread(target=worker) for _ in range(a.width)]
            for w in ws:
                w.start()
            for w in ws:
                w.join()
            meta["phase_B_s"] = round(time.monotonic() - t0, 1)
            meta["seeds_run"] = sorted(done)
            ctx.obs.stop("machines")
        if "C" in phases:
            print("C unknown", flush=True)
            run_unknown(ctx)
    finally:
        meta["load_at_end"] = open("/proc/loadavg").read().split()[:3]
        meta["ended_utc"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        print("throttle off", fixture.throttle(None), flush=True)
        ctx.obs.close()
        stop.set()
        ctx.rounds.close()
        meta["observer_stats"] = ctx.obs.stats
        with open(os.path.join(a.out, "meta.json"), "w") as f:
            json.dump(meta, f, indent=1)
    print("done", flush=True)


if __name__ == "__main__":
    main()
