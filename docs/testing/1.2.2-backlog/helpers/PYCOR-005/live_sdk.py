# The client-side half of the live part of PYCOR-005. live_check.py sends corpus.py followed by this file to
# `live client m2 python3 - MODE [SUFFIX]`, so build_live_apps is defined above this line.
#   deploy   create the two secrets, deploy the target app and the apps ending in "-sdk" with cluster.deploy
#   get S    print apps.get of the two apps ending in S: to_dict() and version
#   webhook  read the webhook "pycor5-hook" the CLI deployed without a secret (an observation)
import json
import os
import sys

import nabedra_container_apps as nca

mode = sys.argv[1]
image = os.environ["NCA_FIXTURE_IMAGE"]
cluster = nca.Cluster.from_env()


def result(value):
    print("RESULT " + json.dumps(value, sort_keys=True))


if mode == "deploy":
    cluster.secrets.set("pycor5-secret", "live-value-1")
    cluster.secrets.set("pycor5-key", "live-value-2")
    target = nca.App("pycor5-target", image=image, command=["sleep", "3600"])
    apps = build_live_apps(nca, image, "sdk")  # noqa: F821
    deployment = cluster.deploy(target, apps["full"], apps["min"])
    result({"expected": {name: app.to_dict() for name, app in apps.items()}, "deployment_id": deployment.id})
elif mode == "get":
    suffix = sys.argv[2]
    out = {}
    for name in ("full", "min"):
        app = cluster.apps.get(f"pycor5-{name}-{suffix}")
        out[name] = {"to_dict": app.to_dict(), "version": app.version}
    result(out)
elif mode == "webhook":
    try:
        hook = cluster.webhooks.get("pycor5-hook")
        result({"read": True, "to_dict": hook.to_dict()})
    except Exception as exc:  # noqa: BLE001
        result({"read": False, "error": f"{type(exc).__name__}: {exc}"})
cluster.close()
