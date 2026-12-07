#!/usr/bin/env python3
"""CON-014 live: 5-replica stateless pod mid-rollout, scaled 5 -> 2 -> 6, sampling committed allocations and Docker."""

import argparse
from collections import Counter
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared" / "laptop_review"))
from concurrency_live import emit  # noqa: E402
from workload_live import Workloads, wait  # noqa: E402

BLOCK = {"type": "exec", "command": ["test", "-e", "/review-release-ready"], "interval": "1s"}
SLEEPER = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]


class Run(Workloads):
    def committed(self):
        """Active allocation rows of the pod from the leader-independent state.db of machine 1."""
        sql = f"SELECT instance, generation, state, status FROM allocation WHERE instance LIKE '{self.name}/work/%'"
        rows = []
        for line in self.cli(1, "sqlite3", "-readonly", "/var/lib/nca/state.db", sql).splitlines():
            inst, gen, state, status = line.split("|")
            rows.append((int(inst.rsplit("/", 1)[1]), int(gen), state, status))
        return rows


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--prefix", required=True)
    p.add_argument("--hosts", nargs=3, required=True)
    p.add_argument("--ca", type=Path, required=True)
    p.add_argument("--admin-file", type=Path, required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--alt-image", required=True)
    a = p.parse_args()
    a.row = "con-014"
    f = Run(a)
    samples = []   # (t, replicas committed, docker count, active ordinals, max active per ordinal, rows)
    state = {"replicas": 5}
    stop = threading.Event()
    t0 = time.monotonic()

    def sampler():
        while not stop.is_set():
            try:
                rows = f.committed()
                active = [r for r in rows if r[2] == "active"]
                per = Counter(r[0] for r in active)
                docker = len(f.runtime())
                samples.append({"t": round(time.monotonic() - t0, 2), "replicas": state["replicas"],
                                "docker": docker, "active_rows": len(active), "active_ordinals": len(per),
                                "ordinals_with_two": sum(v > 1 for v in per.values()),
                                "max_ordinal": max(per) if per else None})
            except Exception as e:
                samples.append({"t": round(time.monotonic() - t0, 2), "error": repr(e)[:100]})
            time.sleep(0.15)

    out = {"row": "CON-014"}
    try:
        f.apply(f.model(f.image, 5, command=SLEEPER))
        f.ready(5, seconds=120)
        threading.Thread(target=sampler, daemon=True).start()
        f.request(1, "PUT", f.path, f.model(f.alt_image, 5, "rollout", readiness=BLOCK,
                                            command=SLEEPER)).require(200)
        gen = f.resource()["generation"]
        wait(f.runtime, lambda rows: len(rows) == 6 and any(r["generation"] == gen for r in rows), 60)
        out["overlap_reached_t"] = round(time.monotonic() - t0, 2)
        mark_scale2 = len(samples)
        ts = time.monotonic()
        f.request(1, "POST", f.path + ":scale", {"replicas": 2}, timeout=40).require(200)
        state["replicas"] = 2
        out["scale2_ack_s"] = round(time.monotonic() - ts, 3)
        out["scale2_t"] = round(ts - t0, 2)
        t_le3 = wait(lambda: len(f.runtime()), lambda n: n <= 3, 30)
        out["docker_le_3_after_scale2_s"] = round(time.monotonic() - ts, 2)
        time.sleep(2)
        emit(partial="after scale 2", docker_le_3_after_scale2_s=out["docker_le_3_after_scale2_s"], samples_so_far=samples[mark_scale2 - 2: mark_scale2 + 40])
        mark_scale6 = len(samples)
        ts6 = time.monotonic()
        f.request(1, "POST", f.path + ":scale", {"replicas": 6}, timeout=40).require(200)
        state["replicas"] = 6
        out["scale6_t"] = round(ts6 - t0, 2)
        # let the new generation become ready, then converge
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            for c in f.runtime():
                if c["generation"] == gen:
                    try:
                        f.cli(c["node"], "docker", "exec", c["container"], "touch", "/review-release-ready")
                    except Exception:
                        pass
            rows = f.runtime()
            if len(rows) == 6 and all(r["generation"] == gen for r in rows):
                break
            time.sleep(1)
        out["final_docker"] = [(r["key"], r["generation"]) for r in f.runtime()]
        out["converged_t"] = round(time.monotonic() - t0, 2)
        out["final_instances"] = [(r["id"], r["status"], r["generation"]) for r in f.instances()]
        stop.set()
        time.sleep(0.4)
        good = [s for s in samples if "error" not in s]
        out["sample_count"] = len(samples)
        out["sample_errors"] = [s for s in samples if "error" in s][:5]
        # committed-state bounds at every sample
        out["max_ordinals_with_two_active"] = max(s["ordinals_with_two"] for s in good)
        out["committed_violations"] = [s for s in good if s["active_ordinals"] > s["replicas"] or s["ordinals_with_two"] > 1
                                       ] [:10]
        out["max_docker"] = max(s["docker"] for s in good)
        out["docker_over_replicas_plus_1"] = [s for s in good if s["docker"] > s["replicas"] + 1][:40]
        out["samples_around_scale2"] = samples[mark_scale2 - 2: mark_scale2 + 40]
        out["samples_around_scale6"] = samples[mark_scale6 - 2: mark_scale6 + 12]
        emit(**out)
    finally:
        stop.set()
        try:
            f.request(1, "DELETE", f"/v1/apps/{f.name}")
        except Exception:
            pass


if __name__ == "__main__":
    main()
