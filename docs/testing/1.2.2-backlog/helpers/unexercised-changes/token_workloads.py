#!/usr/bin/env python3
"""The one difference of Part A: PYCMP-005's check E34 recorded `Token.workloads` as `()` on a deploy token (created 0, listed 0);
today it holds the workload. Smallest reproduction, run once with the SDK of the clone and once with the SDK before #387:
deploy one app, make a deploy token for it, print `workloads` of the answer and of the entry in the list (never the token value).
Usage: PYTHONPATH=<sdk src> NCA_ENDPOINT=... NCA_API_KEY=... NCA_FIXTURE_IMAGE=... python3 token_workloads.py"""
import os

import nabedra_container_apps as nca
from nabedra_container_apps import App, Cluster

app = f"chk{os.urandom(3).hex()}-tok"
print("package", os.path.dirname(os.path.realpath(nca.__file__)), "version", nca.__version__)
with Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"], timeout="30s") as c:
    c.deploy(App(app, image=os.environ["NCA_FIXTURE_IMAGE"], port=8080, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"],
                 reserved_cpu=0.05, reserved_memory="32Mi")).wait_ready(timeout="3m")
    token = c.tokens.create(scope="deploy", workloads=[f"app/{app}"])
    try:
        listed = [t for t in c.tokens.list() if t.id == token.id]
        print("created.workloads", token.workloads)
        print("listed.workloads ", listed[0].workloads if listed else "not in the list")
    finally:
        c.tokens.revoke(token.id)
        c.apps.remove(app)
