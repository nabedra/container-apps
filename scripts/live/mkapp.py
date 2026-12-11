"""mkapp.py: print the JSON of an App (or a Cron with --cron) for `nca app deploy -f` / `nca cron deploy -f`.

  mkapp.py ID [--image I] [--scale N] [--cpu C] [--mem MIB] [--port P] [--health PATH] [--route HOST]
              [--env K=V | K=secret:NAME]... [--cmd 'sh -c script'] [--volume PATH:NAME:TYPE:SIZE_MIB[:noretain]]...
              [--label K=V]...
  mkapp.py ID --cron [--schedule S] [--retries N] [--timeout-s N] [--app-id A] [--cmd ...]

`--cmd` is run as `sh -c CMD`. Sizes are given in MiB and written as bytes (v2.md section 7).
"""

import argparse
import json

MIB = 1048576


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("id")
    ap.add_argument("--image", default="busybox:stable")
    ap.add_argument("--scale", type=int, default=1)
    ap.add_argument("--cpu", type=float, default=0.1)
    ap.add_argument("--mem", type=float, default=64)
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--health", default=None)
    ap.add_argument("--route", action="append", default=[])
    ap.add_argument("--env", action="append", default=[])
    ap.add_argument("--cmd", default=None)
    ap.add_argument("--volume", action="append", default=[])
    ap.add_argument("--label", action="append", default=[])
    ap.add_argument("--cron", action="store_true")
    ap.add_argument("--schedule", default=None)
    ap.add_argument("--retries", type=int, default=0)
    ap.add_argument("--timeout-s", type=int, default=120)
    ap.add_argument("--app-id", default=None)
    a = ap.parse_args()
    env = {}
    for item in a.env:
        k, _, v = item.partition("=")
        env[k] = {"secret": v[7:]} if v.startswith("secret:") else v
    spec = {
        "image": a.image, "port": a.port, "cpu": a.cpu, "memory": int(a.mem * MIB),
        "max_cpu": None, "max_memory": None, "env": env,
        "command": ["sh", "-c", a.cmd] if a.cmd else None,
        "health": None if a.health in ("", "none") else a.health, "metrics_port": None,
    }
    labels = dict(x.split("=", 1) for x in a.label)
    if a.cron:
        print(json.dumps({
            "cron_id": a.id, "pod_spec": spec, "schedule": a.schedule, "timezone": "UTC",
            "app_id": a.app_id, "retries": a.retries, "timeout": a.timeout_s * 1000, "labels": labels,
        }, indent=1))
        return
    volumes = {}
    for item in a.volume:
        parts = item.split(":")
        path, name, kind = parts[0], parts[1], parts[2]
        size = int(float(parts[3]) * MIB) if len(parts) > 3 and parts[3] else None
        volumes[path] = {"name": name, "type": kind, "size": size, "retain": "noretain" not in parts[4:]}
    print(json.dumps({
        "id": a.id, "pod_spec": spec, "scale": a.scale,
        "routes": [{"domain": h, "path": "/", "https": False} for h in a.route],
        "volumes": volumes, "labels": labels, "handlers": [],
    }, indent=1))


main()
