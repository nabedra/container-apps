#!/usr/bin/env python3
"""PYCMP-004: removes what an interrupted e2e.py run left in the cluster (python -I tidy.py; needs NCA_ENDPOINT, NCA_API_KEY).

Only things whose id starts with `p5` (e2e.py names everything p5<tag>-...), the retained volumes of those apps, the tokens that
are not of scope admin, the machine scale, the price sheet and the certificates. Prints counts only.
"""
import time

import nabedra_container_apps as nca

with nca.Cluster.from_env() as c:
    removed = {"apps": 0, "jobs": 0, "webhooks": 0, "secrets": 0, "tokens": 0, "volumes": 0, "certificates": 0}
    for app in c.apps.list():
        if app.id.startswith("p5"):
            c.apps.remove(app.id, disconnect=True)
            removed["apps"] += 1
    for job in c.jobs.list():
        if job.id.startswith("p5"):
            try:
                c.jobs.remove(job.id)
            except nca.ContainerAppsError:
                for run in c.jobs.runs.list(job.id):
                    try:
                        c.jobs.runs.cancel(run.id)
                    except nca.ContainerAppsError:
                        pass
                time.sleep(5)
                c.jobs.remove(job.id)
            removed["jobs"] += 1
    for hook in c.webhooks.list():
        if hook.id.startswith("p5"):
            c.webhooks.remove(hook.id)
            removed["webhooks"] += 1
    for secret in c.secrets.list():
        if secret.id.startswith("p5"):
            c.secrets.remove(secret.id)
            removed["secrets"] += 1
    for token in c.tokens.list():
        if token.scope != "admin":
            c.tokens.revoke(token.id)
            removed["tokens"] += 1
    for cert in c.certificates.list():
        c.certificates.remove(cert.id, force=True)
        removed["certificates"] += 1
    for kind in (c.machine_scale.remove, c.prices.remove):
        try:
            kind()
        except nca.ContainerAppsError:
            pass
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        left = [v for v in c.volumes.list() if v.app_id and v.app_id.startswith("p5")]
        if not left:
            break
        for v in left:
            try:
                c.volumes.remove(v.id)
                removed["volumes"] += 1
            except nca.ContainerAppsError:
                pass
        time.sleep(5)
    print("removed", removed)
