#!/usr/bin/env python3
"""The apps of EDGE-003: 4 pods on cluster A and 1 pod on cluster B; waits until both are ready."""
import os
import sys

sys.path.insert(0, os.environ["FIX_HELPERS"])
from clients import Direct, app, deploy, wait_ready  # noqa: E402

clusters = [
    ("edge003-a-app", 4, Direct.from_env()),
    ("edge003-b-app", 1, Direct(os.path.join(os.environ["FIX_WORK"], "api_key.m5"), [os.environ["FIX_SUBNET"] + ".15"])),
]
for name, scale, direct in clusters:
    sent = direct.json("POST", "/v3/deploy", deploy(app(name, scale=scale)))
    done = wait_ready(lambda m, p: direct.request(m, p), sent["id"], timeout=180)
    state = (done["json"] or {}).get("state")
    print(name, "scale", scale, "deployment", sent["id"], state)
    if state != "ready":
        sys.exit(1)
