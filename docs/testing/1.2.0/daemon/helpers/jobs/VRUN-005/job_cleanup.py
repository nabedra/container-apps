"""Reconcile fixture jobs after their workload requests are closed."""

from callbacks import poll


def remove_job(http, name):
    status = http.call("DELETE", f"jobs/{name}")[0]
    if status == 409:
        for r in http.ok("GET", f"runs?job_id={name}&limit=100")["items"]:
            if r["state"] in ("pending", "running", "unknown", "failed"):
                http.call("POST", f"runs/{r['id']}:cancel")
        status = poll(lambda: candidate if (candidate := http.call("DELETE", f"jobs/{name}")[0])
                      in (200, 404) else None)
    assert status in (200, 404), (name, status)
    return status
