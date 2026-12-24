#!/usr/bin/env python3
"""COR-310 fixture (f): a worker whose only pod is arm64-only, while the others are amd64. See f_expectations.md.

Run by f_run.sh after the fleet is up. The cluster work is check.py's (sampler, placement by labels, events); this
file holds the fixture, the observation windows and the checks. Nothing offers the arm64-only image to the cluster
before the first seed's own deploy.

    python3 f_check.py --out DIR --from 1 --to 10

Writes samples.jsonl.gz, events.jsonl.gz, seeds.jsonl, meta.json, refusals.json and checks.txt. Exit 0 when every check holds in
every seed. No key is printed or written outside the fixture's work folder.
"""
import argparse
import gzip
import io
import json
import random
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import check as C  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

AMD = ["m5", "m6"]
ZONES = {f"m{n}": "a" for n in range(1, 8)}
ARM_IMG = f"{C.live.SUBNET}.29:5000/live/c47r2:arm"
CHECKS = ["premise", "ready", "quiet", "empty", "long", "counter", "known"]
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


def stored(leader_name, app_id="f-arm"):
    """What the leader's state holds, read from a copy of its state.db (only read, never written): the app's
    image pins as the deploy stored them, and every platform learned from a machine's refusal. The daemon may
    write while the files are copied: an unreadable copy is taken again."""
    for attempt in range(5):
        try:
            with tempfile.TemporaryDirectory(dir=C.live.WORK) as tmp:
                copy = subprocess.run(["docker", "exec", C.live.container(leader_name), "sh", "-c",
                                       "cd /var/lib/nca && tar cf - state.db*"], capture_output=True, timeout=60)
                if copy.returncode > 1:  # 1: a file changed while it was read
                    raise RuntimeError(f"tar exit {copy.returncode}: {copy.stderr[-200:]!r}")
                with tarfile.open(fileobj=io.BytesIO(copy.stdout)) as tar:
                    tar.extractall(tmp, filter="data")
                db = sqlite3.connect(Path(tmp) / "state.db")
                try:
                    row = db.execute("SELECT resolved_images FROM app_decl WHERE app = ?", (app_id,)).fetchone()
                    learned = db.execute("SELECT digest, platform FROM image_platform").fetchall()
                finally:
                    db.close()
            return {"pins": None if row is None else json.loads(row[0]), "learned": [list(r) for r in learned]}
        except (sqlite3.DatabaseError, tarfile.TarError):
            if attempt == 4:
                raise
            time.sleep(0.5)


def pinned_architectures(state):
    pins = list((state["pins"] or {}).values())
    if len(pins) != 1 or not isinstance(pins[0], dict):
        return None
    platforms = pins[0].get("platforms")
    return None if platforms is None else sorted({p.split("/")[1] if "/" in p else p for p in platforms})


def registry_answer():
    """What a controller's Docker answers about the image's platforms (it asks the registry; the daemon is not
    involved)."""
    repo = ARM_IMG.rsplit(":", 1)
    out = C.live.mx("m1", "curl", "-s", "--unix-socket", "/var/run/docker.sock",
                    f"http://localhost/distribution/{repo[0]}:{repo[1]}/json")
    d = json.loads(out)
    return {"media_type": d["Descriptor"]["mediaType"], "digest": d["Descriptor"]["digest"],
            "platforms": d.get("Platforms")}


def refusals():
    """Lines of each machine's whole daemon journal that are a refusal to start an image of another platform."""
    out = {}
    for n in range(1, 8):
        m = f"m{n}"
        out[m] = C.live.mx(m, "sh", "-c", "journalctl -u nca --no-pager | grep 'image platform' || true").split("\n")
        out[m] = [line[:200] for line in out[m] if line.strip()]
    return out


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
    before = stored(leader())
    C.place(w, [arm_app("f-arm", 1.0, {"pool": "work"})])
    after = stored(leader())
    row["stored"] = {"before_deploy": before, "after_deploy": after}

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

    row["stored"]["end"] = stored(leader(), "f-arm")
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
        # The platform comes from the deploy itself: nothing learned from a machine, before, after or at the end.
        "known": (before["pins"] is None and pinned_architectures(after) == ["arm64"]
                  and not any(row["stored"][k]["learned"] for k in ("before_deploy", "after_deploy", "end"))),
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
    seeds, rows = list(range(args.first, args.last + 1)), []
    answer = registry_answer()
    C.say("registry answer for the arm64-only image:", json.dumps(answer))
    try:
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
        refused = refusals()
        (C.OUT / "refusals.json").write_text(json.dumps(refused, indent=1))
        C.META.update(samples=C.SAMPLER.count, seeds=seeds, registry_answer=answer)
        (C.OUT / "meta.json").write_text(json.dumps(C.META, indent=1))
        form = answer["media_type"] == "application/vnd.oci.image.manifest.v1+json" and not answer["platforms"]
        unrefused = not any(refused.values())
        first = rows[0]["stored"]["after_deploy"] if rows else {"pins": None, "learned": []}
        lines = [f"CHECK form: {answer['media_type']}, Docker's platforms {answer['platforms']}: "
                 f"{'HOLDS' if form else 'DOES NOT HOLD'}",
                 f"CHECK unrefused: refusal lines in the journals of m1 to m7: "
                 f"{ {m: len(v) for m, v in refused.items()} }: {'HOLDS' if unrefused else 'DOES NOT HOLD'}",
                 f"first deploy: stored platforms {pinned_architectures(first)}, learned rows {len(first['learned'])}"]
        good = form and unrefused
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
