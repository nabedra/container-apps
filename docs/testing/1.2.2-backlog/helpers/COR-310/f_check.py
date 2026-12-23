#!/usr/bin/env python3
"""COR-310 fixture (f): a worker whose only pod is arm64-only, while the others are amd64. See f_expectations.md.

Run by f_run.sh after the fleet is up. The cluster work is check.py's (sampler, placement by labels, events); this
file holds the fixture, the observation windows and the checks.

    python3 f_check.py --out DIR --from 1 --to 10

Writes samples.jsonl.gz, events.jsonl.gz, seeds.jsonl, meta.json and checks.txt. Exit 0 when every check holds in
every seed. No key is printed or written outside the fixture's work folder.
"""
import argparse
import gzip
import json
import random
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check as C  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

AMD = ["m5", "m6"]
ZONES = {f"m{n}": "a" for n in range(1, 8)}
ARM_IMG = f"{C.live.SUBNET}.29:5000/live/c47r2:arm"
CHECKS = ["premise", "ready", "quiet", "empty", "long", "counter"]
MIB = 1024 * 1024


def arm_app(app_id, cpu, requires):
    C.APPS[app_id] = {"requires": requires, "disk": False}
    return App(app_id, image=ARM_IMG, command=C.STAY, port=None, reserved_cpu=cpu, reserved_memory="32Mi",
               max_cpu=max(1.0, cpu), max_memory="64Mi", stop_timeout="1s", requires=requires)


def join_worker(m):
    def again():
        C.join(m, "worker")
        return True
    C.wait_for(f"{m} joins", again, 120, 3)
    C.wait_members(ZONES)
    C.label_all()


def remove_worker(m):
    C.machines()
    old = C.IDS[m]
    C.retry("drain", lambda: C.CLIENT.machines.drain(old, timeout="3m"))
    C.retry("machines.remove", lambda: C.CLIENT.machines.remove(old))
    C.MEMBERS.remove(m)
    C.wait_for(f"{m} removed", lambda: sorted(C.machines()) == sorted(C.MEMBERS), 90, 0.5)


def leader():
    status = C.nca("m1", "cluster", "status")
    C.machines()
    return C.NAMES.get(status["leader_id"], str(status["leader_id"]))


def containers(m):
    """One line per container of the machine's inner Docker: name, and the platform its image's config names."""
    script = ('for c in $(docker ps -q); do n=$(docker inspect -f "{{.Name}}" $c); '
              'i=$(docker inspect -f "{{.Image}}" $c); echo "$n $(docker image inspect -f "{{.Os}}/{{.Architecture}}" $i)"; done')
    return C.live.mx(m, "sh", "-c", script).split("\n")


def observe(min_s, max_s, until=None):
    """Samples from 2 s after now (the idle pass runs every 1.25 s and 1 s after a change)."""
    time.sleep(2.0)
    t0, got = time.time(), []
    while True:
        sample = C.SAMPLER.fresh()
        C.poll_events()
        got.append(sample)
        age = sample["t"] - t0
        if age >= max_s or (age >= min_s and (until is None or until(sample))):
            return t0, got


def pod_ready_on(sample, app_id, machine):
    rows = [p for p in sample["p"] if p[1] == app_id]
    return len(rows) == 1 and rows[0][0] == machine and rows[0][5] == "ready" and bool(rows[0][6])


def idle(sample, m):
    return sample["m"].get(m, {}).get("idle_since")


def reported(sample, m):
    since = idle(sample, m)
    return bool(since) and C.emitted(m, since)


def events_of(m, after):
    return [e for e in C.idle_events() if e["id"] > after and C.NAMES.get(e["data"]["machine_id"]) == m]


def last_event():
    C.poll_events()
    return max(C.EVENTS, default=0)


def probe():
    """With no arm64 worker joined, the arm64-only app has nowhere to go."""
    C.clear()
    C.retry("deploy", lambda: C.CLIENT.deploy(arm_app("f-probe", 0.25, {"pool": "work"})))
    time.sleep(10)
    pods = C.retry("pods", lambda: C.CLIENT.apps.pods("f-probe"))
    rows = [{"state": p.state, "message": p.message} for p in pods]
    arch = {n: m.architecture for n, m in C.machines().items()}
    holds = (len(rows) == 1 and rows[0]["state"] == "pending" and "arm64" in (rows[0]["message"] or "")
             and set(arch.values()) == {"amd64"})
    C.clear()
    return {"holds": holds, "pods": rows, "arch": arch}


def run_seed(seed):
    w, x = ("m4", "m7") if seed % 2 else ("m7", "m4")
    p, e = random.Random(f"COR-310/f/{seed}").sample(AMD, 2)
    row = {"seed": seed, "W": w, "X": x, "P": p, "E": e}
    C.clear()
    if x in C.MEMBERS:
        remove_worker(x)
    if w not in C.MEMBERS:
        join_worker(w)
    C.place(p, [C.app(f"f-pin-{p}", 0.25, requires={"pin": p})])
    C.place(w, [arm_app("f-arm", 1.0, {"pool": "work"})])

    base = last_event()
    row["containers"] = containers(w)
    t0, got = observe(30.0, 40.0)
    C.poll_events()
    row["leader"] = leader()
    arch = {n: m["arch"] for n, m in got[-1]["m"].items()}
    free = got[-1]["m"][p]
    row["f1"] = {
        "t0": round(t0, 3), "samples": len(got), "span_s": round(got[-1]["t"] - t0, 1), "arch": arch,
        "p_free_cpu_milli": free["cpu"] - free["used_cpu"], "p_free_mem": free["mem"] - free["used_mem"],
        "ready_samples": sum(pod_ready_on(s, "f-arm", w) for s in got),
        "w_idle_samples": sum(bool(idle(s, w)) for s in got),
        "w_events": len(events_of(w, base)),
        "e_reported_samples": sum(reported(s, e) for s in got),
        "p_idle_samples": sum(bool(idle(s, p)) for s in got),
        "controller_idle_samples": sum(any(idle(s, c) for c in C.CONTROLLERS) for s in got),
        "e_idle_since": idle(got[-1], e), "w_idle_since": idle(got[-1], w),
    }
    f1 = row["f1"]

    joined = time.time()
    join_worker(x)
    C.place(x, [arm_app(f"f-pin-{x}", 0.25, {"pin": x})])
    t1, got2 = observe(10.0, 30.0, until=lambda s: reported(s, w))
    last = got2[-1]
    first = next((s["t"] for s in got2 if reported(s, w)), None)
    row["f2"] = {
        "t0": round(t1, 3), "samples": len(got2), "span_s": round(last["t"] - t1, 1),
        "x_join_s": round(t1 - joined, 1), "arch_x": last["m"][x]["arch"],
        "w_reported": reported(last, w), "w_idle_since": idle(last, w),
        "w_reported_after_s": None if first is None else round(max(0.0, first - t1), 1),
        "w_pod_ready": pod_ready_on(last, "f-arm", w), "x_idle_since": idle(last, x),
        "x_pod_ready": pod_ready_on(last, f"f-pin-{x}", x), "e_reported": reported(last, e),
    }
    f2 = row["f2"]

    others = {a for n, a in f1["arch"].items() if n != w}
    row["checks"] = {
        "premise": (f1["arch"].get(w) == "arm64" and others == {"amd64"} and x not in f1["arch"]
                    and any("f-arm" in c and c.endswith("linux/arm64") for c in row["containers"])
                    and f1["p_free_cpu_milli"] >= 1000 and f1["p_free_mem"] >= 32 * MIB),
        "ready": f1["ready_samples"] == f1["samples"],
        "quiet": f1["w_idle_samples"] == 0 and f1["w_events"] == 0,
        "empty": f1["e_reported_samples"] == f1["samples"],
        "long": f1["span_s"] >= 30.0,
        "counter": (f2["w_reported"] and f2["w_pod_ready"] and f2["x_pod_ready"] and f2["arch_x"] == "arm64"
                    and f2["x_idle_since"] is None),
    }
    failed = [k for k, v in row["checks"].items() if not v]
    C.say(f"seed {seed} f1 W={w} P={p} E={e} leader={row['leader']}: pod ready {f1['ready_samples']}/{f1['samples']}, "
          f"W idle_since {f1['w_idle_samples']} events {f1['w_events']}, E reported {f1['e_reported_samples']}/"
          f"{f1['samples']} over {f1['span_s']} s")
    C.say(f"seed {seed} f2 X={x}: W reported {f2['w_reported']} after {f2['w_reported_after_s']} s, X idle_since "
          f"{f2['x_idle_since']}; failed checks {failed}")
    return row


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--from", dest="first", type=int, required=True)
    ap.add_argument("--to", dest="last", type=int, required=True)
    args = ap.parse_args()
    C.OUT = Path(args.out)
    C.OUT.mkdir(parents=True, exist_ok=True)
    C.uptime("start")
    C.set_zones(ZONES)
    C.init()
    C.join("m2", "controller")
    C.join("m3", "controller")
    for m in AMD:
        C.join(m, "worker")
    endpoint = f"https://{C.live.ip_of('m1')}:7400"
    C.CLIENT = Cluster(endpoint, api_key=C.live.api_key())
    C.wait_members(ZONES)
    C.label_all()
    status = C.wait_for("three voters", lambda: (lambda s: len(s["voter_ids"]) == 3 and s)(
        C.nca("m1", "cluster", "status")), 120, 1.0)
    C.META["voters"] = sorted(C.NAMES.get(i, str(i)) for i in status["voter_ids"])
    C.SAMPLER = C.Sampler(Cluster(endpoint, api_key=C.live.api_key()))
    C.SAMPLER.start()
    seeds, rows, arm = list(range(args.first, args.last + 1)), [], None
    try:
        arm = probe()
        C.say("arm64-only app with amd64 workers only:", arm["pods"])
        for seed in seeds:
            try:
                rows.append(run_seed(seed))
                with open(C.OUT / "seeds.jsonl", "a") as f:
                    f.write(json.dumps(rows[-1]) + "\n")
            except Exception as error:  # noqa: BLE001 - recorded, the seed counts as not holding
                C.say(f"seed {seed}: ERROR {error!r}"[:600])
                C.META["errors"].append({"seed": seed, "error": repr(error)[:600]})
                if len(C.META["errors"]) > 2:
                    raise
    finally:
        C.uptime("end")
        C.SAMPLER.close()
        C.poll_events()
        with gzip.open(C.OUT / "events.jsonl.gz", "wt") as f:
            for event in C.idle_events():
                f.write(json.dumps({**event, "machine": C.NAMES.get(event["data"]["machine_id"], "?")}) + "\n")
        C.META.update(samples=C.SAMPLER.count, probe=arm, seeds=seeds)
        (C.OUT / "meta.json").write_text(json.dumps(C.META, indent=1))
        lines = [f"probe arm64-only app pending while only amd64 workers: {'HOLDS' if arm and arm['holds'] else 'DOES NOT HOLD'}"]
        good = bool(arm and arm["holds"])
        for name in CHECKS:
            n = sum(bool(r["checks"][name]) for r in rows)
            holds = n == len(seeds)
            good = good and holds
            lines.append(f"CHECK {name}: {n} of {len(seeds)} seeds: {'HOLDS' if holds else 'DOES NOT HOLD'}")
        lines.append(f"seeds {args.first} to {args.last}; samples {C.SAMPLER.count}; election retries "
                     f"{len(C.META['retries'])}; errors {len(C.META['errors'])}; sampler errors "
                     f"{len(C.META['sampler_errors'])}")
        (C.OUT / "checks.txt").write_text("\n".join(lines) + "\n")
        print("\n".join(lines), flush=True)
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
