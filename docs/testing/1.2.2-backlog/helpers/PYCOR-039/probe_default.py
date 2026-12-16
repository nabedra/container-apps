#!/usr/bin/env python3
"""PYCOR-039 diagnosis (not one of the checks): what the daemon stores as ``max_age`` when the declaration has none.

    NCA_SDK_SRC=<mutant src> python3 probe_default.py       (live cluster of run.sh; deploys `asq`, reads it raw, removes it)

With the mutant SDK (``Metric.to_dict`` without ``max_age``) the declaration sent has no ``max_age``; this prints the
raw ``GET /v3/apps/asq`` ``scale`` as the daemon stored it, and what ``apps.get`` reads. The key is never printed.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check  # noqa: E402  (imports the SDK under test through use_sdk)
import live  # noqa: E402

c = check.Cluster(f"https://{live.ip_of('m1')}:7400", api_key=live.api_key(), timeout="30s")
print("SDK", check.nca.__file__)
app = check.qapp()
print("sent scale:", json.dumps(app.to_dict()["scale"]))
dep = c.deploy(app)
dep.wait_ready(timeout="230s")
raw = c._transport.request("GET", f"/v3/apps/{check.QAPP}")
print("stored scale (raw GET /v3/apps/asq):", json.dumps(raw["scale"]))
print("apps.get rule max_age attribute:", c.apps.get(check.QAPP).scale.rules[0].max_age)
c.apps.remove(check.QAPP)
c.close()
