#!/usr/bin/env python3
"""COR-054 rubric scenario: readiness check sets the Ready status (3 replicas, flag file, 200 ms polling)."""

import argparse
import json
from pathlib import Path
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "shared" / "laptop_review"))
from concurrency_live import emit  # noqa: E402
from workload_live import Workloads  # noqa: E402

# The container touches /tmp/up four seconds after it starts, so the first passing probe cannot come earlier.
SLEEPER = ["sh", "-c", "trap 'exit 0' TERM; (sleep 4; touch /tmp/up) & while :; do sleep 1; done"]
READY = {"type": "exec", "command": ["sh", "-c", "test -e /tmp/up && ! test -e /tmp/flag"],
         "interval": "1s", "timeout": "1s", "retries": 3}
# The rubric names no CPU limit. The shared `pod()` helper gives fixture pods 0.02 cores, and an exec probe runs inside
# the container's CPU quota: at 20 millicores even a plain `docker exec` of the probe command takes about 1.2 s, so
# a 1 s probe times out for reasons unrelated to readiness. This scenario uses a realistic 0.25 core instead.
POD_CPU = 0.25


class Run(Workloads):
    def api(self, method, path, body=None):
        return self.request(1, method, path, body).require(200, 201)

    def rows(self, app, pod):
        return {r["id"]: r for r in self.api("GET", f"/v1/apps/{app}/pods/{pod}/instances")["items"]}

    def docker_info(self, app):
        """{alloc key: (container id, StartedAt, RestartCount)} for the running containers of the app."""
        info = {}
        for r in self.runtime(app):
            started, restarts = self.cli(
                r["node"], "docker", "inspect", "--format", "{{.State.StartedAt}} {{.RestartCount}}", r["container"]).split()
            info[r["key"]] = (r["container"], started, int(restarts), r["node"])
        return info

    def exec(self, app, pod, ordinal, *cmd):
        return self.api("POST", f"/v1/apps/{app}/pods/{pod}/instances/{ordinal}/exec", {"command": list(cmd)})


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--prefix", required=True)
    p.add_argument("--hosts", nargs=3, required=True)
    p.add_argument("--ca", type=Path, required=True)
    p.add_argument("--admin-file", type=Path, required=True)
    p.add_argument("--image", required=True)
    p.add_argument("--timeout", default="1s", help="probe timeout (rubric: 1s)")
    p.add_argument("--cpu", type=float, default=POD_CPU, help="pod CPU limit in cores (default 0.25)")
    a = p.parse_args()
    a.row = "cor-054"
    a.alt_image = a.image
    f = Run(a)
    app = f.name
    log = []          # (t, instance, status) transitions seen by the 200 ms poller
    stop = threading.Event()
    t0 = time.monotonic()

    def poller():
        last = {}
        while not stop.is_set():
            try:
                for pod in ("web", "plain"):
                    for iid, r in f.rows(app, pod).items():
                        if last.get(iid) != r["status"]:
                            last[iid] = r["status"]
                            log.append((round(time.monotonic() - t0, 2), iid, r["status"]))
            except Exception as e:  # keep sampling
                log.append((round(time.monotonic() - t0, 2), "poll-error", repr(e)[:80]))
            time.sleep(0.2)

    out = {"row": "COR-054"}
    thread = threading.Thread(target=poller, daemon=True)
    try:
        web = {**f.pod("web", f.image, "web", 3), "command": SLEEPER, "readiness": {**READY, "timeout": a.timeout}}
        plain = {**f.pod("plain", f.image, "plain", 2), "command": SLEEPER}
        for pod in (web, plain):
            pod["resources"] = {**pod["resources"], "cpu": a.cpu}
        out["pod_cpu"] = a.cpu
        thread.start()
        f.api("PUT", "/v1/blueprint", {"apps": [{"name": app, "pods": [web, plain],
                                                 "placement": {"strategy": "spread"}}]})

        def wait(cond, seconds):
            d = time.monotonic() + seconds
            while time.monotonic() < d:
                v = cond()
                if v:
                    return round(time.monotonic() - (d - seconds), 2)
                time.sleep(0.2)
            return None
        t_ready = wait(lambda: all(r["status"] == "Ready" for r in f.rows(app, "web").values())
                       and len(f.rows(app, "web")) == 3
                       and all(r["status"] == "Ready" for r in f.rows(app, "plain").values())
                       and len(f.rows(app, "plain")) == 2, 150)
        out["ready_after_s"] = t_ready
        assert t_ready is not None
        info = f.docker_info(app)
        # 1. no instance Ready before its first passing probe (container start + 4 s)
        from datetime import datetime
        def ts(s):
            return datetime.fromisoformat(s[:26].rstrip("Z") + "+00:00").timestamp()
        first_ready_vs_start = {}
        wall0 = time.time() - (time.monotonic() - t0)
        for t, iid, st in log:
            if st == "Ready" and iid.startswith(f"{app}/web/") and iid not in first_ready_vs_start:
                key = iid
                started = ts(info[key][1]) if key in info else None
                first_ready_vs_start[iid] = None if started is None else round(wall0 + t - started, 2)
        out["web_first_ready_seconds_after_container_start"] = first_ready_vs_start
        out["no_ready_before_probe_passes_4s"] = all(v is not None and v >= 4 for v in first_ready_vs_start.values())
        # pod without readiness: StartedAt -> first Ready
        plain_vs_start = {}
        for t, iid, st in log:
            if st == "Ready" and iid.startswith(f"{app}/plain/") and iid not in plain_vs_start:
                plain_vs_start[iid] = round(wall0 + t - ts(info[iid][1]), 2) if iid in info else None
        out["plain_first_ready_seconds_after_container_start"] = plain_vs_start
        out["plain_status_sequence"] = [(t, i, s) for t, i, s in log if "/plain/" in i]
        out["web_status_sequence_initial"] = [(t, i, s) for t, i, s in log if "/web/" in i]
        # 2. flag held 1.5 s in instance 1 stays Ready
        mark = len(log)
        f.exec(app, "web", 1, "touch", "/tmp/flag")
        time.sleep(1.5)
        f.exec(app, "web", 1, "rm", "-f", "/tmp/flag")
        time.sleep(4)
        out["short_flag_transitions"] = log[mark:]
        out["short_flag_stays_ready"] = not any(i.endswith("/web/1") for _, i, _ in log[mark:])
        # 3. flag held for good: Starting within 8 s, same container and start time
        mark = len(log)
        info_before = f.docker_info(app)
        f.exec(app, "web", 1, "touch", "/tmp/flag")
        tflag = time.monotonic()
        starting = wait(lambda: f.rows(app, "web")[f"{app}/web/1"]["status"] == "Starting", 8)
        info_after = f.docker_info(app)
        key = f"{app}/web/1"
        out["held_flag"] = {"starting_after_s": starting, "status_now": f.rows(app, "web")[key]["status"],
                            "same_container_and_start_and_restarts": info_before.get(key) == info_after.get(key),
                            "before": info_before.get(key), "after": info_after.get(key),
                            "others_ready": [r["status"] for i, r in f.rows(app, "web").items() if i != key],
                            "transitions": log[mark:]}
        # 4. flag cleared: Ready within 4 s
        f.exec(app, "web", 1, "rm", "-f", "/tmp/flag")
        again = wait(lambda: f.rows(app, "web")[key]["status"] == "Ready", 4)
        out["cleared"] = {"ready_within_s": again, "same_container": f.docker_info(app).get(key) == info_before.get(key)}
        out["listing_after_clear"] = [(r["id"], r["status"]) for r in f.rows(app, "web").values()]
        stop.set()
        thread.join(5)
        out["full_log_tail"] = log[-30:]
        emit(**out)
    finally:
        stop.set()
        try:
            f.request(1, "DELETE", f"/v1/apps/{app}")
        except Exception:
            pass


if __name__ == "__main__":
    main()
