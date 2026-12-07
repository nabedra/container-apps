#!/usr/bin/env python3
"""COR-035 rubric scenario: stop keeps the spec, start restores it (app a1 = p x3 + q x2, app a2 = r x2)."""

import argparse
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared" / "laptop_review"))
from concurrency_live import emit  # noqa: E402
from workload_live import Workloads  # noqa: E402

SLEEPER = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]


class Run(Workloads):
    def spec(self, name, replicas):
        return {**self.pod(name, self.image, name, replicas), "command": SLEEPER}

    def api(self, method, path, body=None):
        return self.request(1, method, path, body).require(200, 201)

    def insts(self, app, pod):
        return self.api("GET", f"/v1/apps/{app}/pods/{pod}/instances")["items"]

    def view(self, app, pod):
        rows = sorted(self.insts(app, pod), key=lambda r: r["id"])
        return [{"id": r["id"], "status": r["status"], "generation": r["generation"],
                 "digest": r["image_digest"]} for r in rows]

    def containers(self, app):
        return sorted((r["key"], r["generation"], r["container"]) for r in self.runtime(app))

    def poll(self, pred, seconds, every=0.4):
        t0 = time.monotonic()
        last = None
        while time.monotonic() - t0 < seconds:
            last = pred()
            if last[0]:
                return round(time.monotonic() - t0, 2), last[1]
            time.sleep(every)
        return None, last[1]

    def nca(self, *args):
        return json.loads(self.cli(1, "nca", "--json", *args) or "null")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--prefix", required=True)
    p.add_argument("--hosts", nargs=3, required=True)
    p.add_argument("--ca", type=Path, required=True)
    p.add_argument("--admin-file", type=Path, required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--sdk", action="store_true", help="drive stop/start through the Python SDK handles")
    a = p.parse_args()
    a.row = "cor-035"
    a.alt_image = a.image
    f = Run(a)
    sdk = None
    if a.sdk:
        from nabedra_container_apps import Cluster, Credentials
        sdk = Cluster.connect([a.hosts[0] + ":7400"], Credentials.from_token(a.admin_file.read_text().strip(), ca=str(a.ca)))
    a1, a2 = f.name + "-a1", f.name + "-a2"
    out = {"row": "COR-035", "a1": a1, "a2": a2}
    try:
        placement = {"strategy": "spread"}
        f.api("PUT", "/v1/blueprint", {"apps": [
            {"name": a1, "pods": [f.spec("p", 3), f.spec("q", 2)], "placement": placement},
            {"name": a2, "pods": [f.spec("r", 2)], "placement": placement}]})

        def all_ready():
            rows = {(app, pod): f.view(app, pod) for app, pod, n in
                    ((a1, "p", 3), (a1, "q", 2), (a2, "r", 2))}
            ok = all(len(v) == n and all(r["status"] == "Ready" for r in v) for v, n in
                     zip(rows.values(), (3, 2, 2)))
            return ok, rows
        t, _ = f.poll(all_ready, 150)
        out["ready_after_s"] = t
        assert t is not None, "not all Ready"
        nodes = {n for n in range(1, 4) for r in f.runtime(a1) if r["node"] == n}
        out["precondition_vms_with_a1"] = sorted(nodes)
        before = {pod: f.view(a1, pod) for pod in ("p", "q")}
        spec_before = {pod: f.api("GET", f"/v1/apps/{a1}/pods/{pod}") for pod in ("p", "q")}
        ids_a1, ids_a2 = f.containers(a1), f.containers(a2)
        app_before = f.nca("app", "get", a1)
        out["before"] = before
        out["app_get_before"] = app_before

        def pod_state():
            return {pod: (r["spec"]["replicas"], r["generation"], r["spec"]["image"])
                    for pod in ("p", "q") for r in [f.api("GET", f"/v1/apps/{a1}/pods/{pod}")]}

        # --- app stop (CLI)
        t0 = time.monotonic()
        out["stop_app_cli"] = sdk.apps.get(a1).stop() if sdk else f.nca("app", "stop", a1)
        out["via"] = "sdk" if sdk else "cli+http"

        def stopped():
            c = f.containers(a1)
            v = {pod: f.view(a1, pod) for pod in ("p", "q")}
            ok = not c and sum(r["status"] == "Stopped" for rows in v.values() for r in rows) == 5
            return ok, {"containers": len(c), "statuses": {k: [r["status"] for r in rows] for k, rows in v.items()}}
        t, last = f.poll(stopped, 30)
        out["app_stop"] = {"within_s": t, "last": last, "vm_containers_after": len(f.containers(a1)),
                           "a2_ids_unchanged": f.containers(a2) == ids_a2,
                           "pod_state_after_stop": pod_state(),
                           "app_get_after": f.nca("app", "get", a1)}
        out["a1_pod_spec_unchanged_after_stop"] = {
            pod: f.api("GET", f"/v1/apps/{a1}/pods/{pod}")["spec"] == spec_before[pod]["spec"] for pod in ("p", "q")}
        # --- app start (API)
        sdk.apps.get(a1).start() if sdk else f.api("POST", f"/v1/apps/{a1}:start")

        def back():
            v = {pod: f.view(a1, pod) for pod in ("p", "q")}
            ok = len(v["p"]) == 3 and len(v["q"]) == 2 and all(
                r["status"] == "Ready" for rows in v.values() for r in rows)
            return ok, v
        t, after = f.poll(back, 120)
        same = after is not None and all(
            [(r["id"], r["generation"], r["digest"]) for r in after[pod]] ==
            [(r["id"], r["generation"], r["digest"]) for r in before[pod]] for pod in ("p", "q"))
        out["app_start"] = {"ready_within_s": t, "same_ordinals_generation_digest": same, "after": after,
                            "pod_state_after_start": pod_state(), "a2_ids_unchanged": f.containers(a2) == ids_a2}
        # --- pod q alone (API stop, API start)
        ids_p = [c for c in f.containers(a1) if c[0].startswith(f"{a1}/p/")]
        qbefore = f.view(a1, "q")
        sdk.pods.get(a1 + "/q").stop() if sdk else f.api("POST", f"/v1/apps/{a1}/pods/q:stop")

        def qstopped():
            c = [c for c in f.containers(a1) if c[0].startswith(f"{a1}/q/")]
            v = f.view(a1, "q")
            return (not c and len(v) == 2 and all(r["status"] == "Stopped" for r in v)), {
                "q_containers": len(c), "q": [r["status"] for r in v]}
        t, last = f.poll(qstopped, 30)
        out["pod_stop"] = {"within_s": t, "last": last,
                           "p_ids_unchanged": [c for c in f.containers(a1) if c[0].startswith(f"{a1}/p/")] == ids_p,
                           "p_statuses": [r["status"] for r in f.view(a1, "p")],
                           "q_state": pod_state()["q"]}
        sdk.pods.get(a1 + "/q").start() if sdk else f.api("POST", f"/v1/apps/{a1}/pods/q:start")

        def qback():
            v = f.view(a1, "q")
            return (len(v) == 2 and all(r["status"] == "Ready" for r in v)), v
        t, qafter = f.poll(qback, 120)
        out["pod_start"] = {"ready_within_s": t, "same": qafter is not None and
                            [(r["id"], r["generation"], r["digest"]) for r in qafter] ==
                            [(r["id"], r["generation"], r["digest"]) for r in qbefore],
                            "q_state": pod_state()["q"],
                            "p_ids_unchanged": [c for c in f.containers(a1) if c[0].startswith(f"{a1}/p/")] == ids_p}
        out["generation_unchanged_overall"] = pod_state() == {
            pod: (spec_before[pod]["spec"]["replicas"], spec_before[pod]["generation"],
                  spec_before[pod]["spec"]["image"]) for pod in ("p", "q")}
        emit(**out)
    finally:
        for app in (a1, a2):
            try:
                f.request(1, "DELETE", f"/v1/apps/{app}")
            except Exception:
                pass


if __name__ == "__main__":
    main()
