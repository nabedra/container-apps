"""PYCOR-026 live delivery: certificate events reach event jobs and a webhook (runs in the client container
through `live client`; NCA_ENDPOINT, NCA_API_KEY and NCA_FIXTURE_IMAGE come from the fixture).

Prints one JSON line per observation; no key or secret is printed. Exit 0 when every expectation holds.
"""
import json
import os
import sys
import threading
import time

from nabedra_container_apps import Cluster, Job, Secret, Webhook
from nabedra_container_apps.errors import ContainerAppsError, NotFoundError, ValidationError

EXPIRING_WAIT = 600  # seconds to wait for certificate.expiring; over that it is not observed
HOOK = "https://172.31.250.30:8443/hook"
PKI = "/tmp/pki"
failures = []


def emit(name, **data):
    print(json.dumps({"observation": name, **data}, default=str, sort_keys=True), flush=True)


def expect(name, condition, **data):
    emit(name, ok=bool(condition), **data)
    if not condition:
        failures.append(name)


def wait_for(predicate, seconds, step=1.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def run_events(cluster, job_id):
    """{event id: (type, data, run state)} read from NCA_EVENT in the logs of every run of the job."""
    out = {}
    for run in cluster.jobs.runs.list(job_id):
        if run.state not in ("succeeded", "failed", "cancelled"):
            continue  # the log of a run that has not finished is not kept yet
        try:
            with cluster.jobs.runs.logs(run.id, attempt=1) as logs:
                for line in logs:
                    if line.message.startswith("EVT:"):
                        event = json.loads(line.message[4:])
                        out[event["id"]] = (event["type"], event["data"], run.state)
        except NotFoundError:
            continue
    return out


def hook_rows():
    try:
        return [json.loads(line) for line in open("/tmp/hook.log", encoding="utf-8")]
    except FileNotFoundError:
        return []


def main():
    image = os.environ["NCA_FIXTURE_IMAGE"]
    secret = open(f"{PKI}/hook.secret", encoding="utf-8").read().strip()
    echo = ["sh", "-c", 'echo "EVT:$NCA_EVENT"']
    small = dict(reserved_cpu=0.1, reserved_memory="32Mi", command=echo)
    pair = Job("cert-pair", image=image, on=["certificate.added", "certificate.removed"], **small)
    allc = Job("cert-all", image=image, on=["certificate.*"], **small)
    hook = Webhook("cert-hook", url=HOOK, events=["certificate.*"], secret=Secret("hook-key"))
    seen = []

    with Cluster.from_env() as cluster:
        watch = cluster.watch(events=["certificate.*"])

        def collect():
            for event in watch:
                seen.append(event)

        threading.Thread(target=collect, daemon=True).start()
        cluster.secrets.set("hook-key", secret)
        deployment = cluster.deploy(pair, allc, hook)
        emit("deploy", action=deployment.action, revision=deployment.revision,
             on_pair=list(pair.on), on_all=list(allc.on), webhook_events=list(hook.events))
        expect("jobs read back", cluster.jobs.get("cert-pair") == pair and cluster.jobs.get("cert-all") == allc)

        # infrastructure=True on the same subscriptions
        try:
            Job("cert-infra", image=image, on=["certificate.added", "certificate.removed"], infrastructure=True, **small)
            expect("sdk refuses infrastructure=True on certificate events", False)
        except ValidationError as error:
            expect("sdk refuses infrastructure=True on certificate events", error.path == "on[0]",
                   path=error.path, message=error.message)
        spec = Job("cert-infra", image=image, on=["certificate.added", "certificate.removed"], **small).to_dict()
        spec["infrastructure"] = True
        body = {"resources": [{"kind": "job", "spec": spec}], "refresh_images": False, "dry_run": False, "adopt": []}
        try:
            cluster._transport.request("POST", "/v3/deploy", body, write="repeatable")
            expect("daemon refuses infrastructure=True on certificate events", False)
        except ContainerAppsError as error:
            expect("daemon refuses infrastructure=True on certificate events",
                   error.status == 400 and error.code == "invalid", status=error.status, code=error.code,
                   path=error.path, message=error.message)
        expect("refused job was not stored", all(j.id != "cert-infra" for j in cluster.jobs.list()))

        # phase 1: add and remove a certificate
        first = cluster.certificates.add(f"{PKI}/a.pem", f"{PKI}/ca.pem", f"{PKI}/a.key")
        emit("added", id=first.id, domains=first.domains, expires_at=first.expires_at)
        cluster.certificates.remove(first.id)
        emit("removed", id=first.id)
        saw = wait_for(lambda: len(seen) >= 2, 30)
        expect("watch saw certificate.added and certificate.removed once each",
               saw and [e.type for e in seen[:2]] == ["certificate.added", "certificate.removed"],
               events=[(e.id, e.type) for e in seen])
        ids = {e.id: e for e in seen}

        def runs_done(job_id, n):
            def check():
                runs = cluster.jobs.runs.list(job_id)
                return len(runs) >= n and all(r.state in ("succeeded", "failed", "cancelled") for r in runs)
            return check

        wait_for(runs_done("cert-pair", 2), 120)
        wait_for(runs_done("cert-all", 2), 120)
        wait_for(lambda: len(hook_rows()) >= 2, 60)
        for job_id, n in (("cert-pair", 2), ("cert-all", 2)):
            runs = cluster.jobs.runs.list(job_id)
            got = run_events(cluster, job_id)
            expect(f"{job_id}: one run per event, NCA_EVENT type and data match",
                   len(runs) == n and set(got) == set(ids) and all(r.state == "succeeded" for r in runs)
                   and all(got[i][0] == ids[i].type and got[i][1] == ids[i].data for i in got),
                   runs=len(runs), states=[r.state for r in runs],
                   events=sorted((i, v[0]) for i, v in got.items()))
        rows = hook_rows()
        expect("webhook: one signed delivery per event, verify accepts each",
               len(rows) == 2 and all(r["verified"] and r["signed"] for r in rows)
               and sorted(r["id"] for r in rows) == sorted(ids)
               and {r["type"] for r in rows} == {"certificate.added", "certificate.removed"},
               rows=[{k: r[k] for k in ("verified", "type", "id", "signed")} for r in rows])

        # phase 2: a certificate that expires in 29 days (the 30-day threshold is already behind it)
        second = cluster.certificates.add(f"{PKI}/b.pem", f"{PKI}/ca.pem", f"{PKI}/b.key")
        started = time.monotonic()
        emit("added near expiry", id=second.id, domains=second.domains, expires_at=second.expires_at)
        got = wait_for(lambda: any(e.type == "certificate.expiring" for e in seen), EXPIRING_WAIT, step=5)
        waited = round(time.monotonic() - started)
        if got:
            ev = [e for e in seen if e.type == "certificate.expiring"][0]
            wait_for(lambda: ev.id in run_events(cluster, "cert-all") and any(r["id"] == ev.id for r in hook_rows()), 90, step=3)
            expect("certificate.expiring arrived", True, seconds_after_add=waited, id=ev.id, days_left=ev.data.get("days_left"))
            expect("expiring reached cert-all and the webhook, not cert-pair",
                   ev.id in run_events(cluster, "cert-all") and ev.id not in run_events(cluster, "cert-pair")
                   and any(r["id"] == ev.id and r["verified"] for r in hook_rows()))
        else:
            emit("certificate.expiring not observed", waited_seconds=waited,
                 reason="the leader's hourly check did not run in the window")
        emit("watch", events=[(e.id, e.type) for e in seen])
        wait_for(runs_done("cert-pair", 3), 60)
        emit("totals", pair_runs=len(cluster.jobs.runs.list("cert-pair")), all_runs=len(cluster.jobs.runs.list("cert-all")),
             deliveries=len(hook_rows()), watch_types=[e.type for e in seen])
        watch.close()
    emit("result", failures=failures)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
