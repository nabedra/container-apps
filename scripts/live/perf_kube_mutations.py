"""Run the same PERF-009 seeded client stream against real k3s Deployments."""

import csv
import http.client
import json
import ssl
import sys
import time
from pathlib import Path

from bench import pct
from perf_kube_workloads import DEPLOYMENTS
from perf_mutations import APPS, ARTIFACTS, SEED, churn, fixture
from perf_workloads import wait_for


class KubeMutation:
    def __init__(self, host, certs):
        context = ssl.create_default_context(cafile=certs / "certificate-authority.pem")
        context.load_cert_chain(certs / "client-certificate.pem", certs / "client-key.pem")
        self.conn = http.client.HTTPSConnection(host, 6443, context=context, timeout=15)
        self.deleted = set()

    def close(self):
        self.conn.close()

    def call(self, method, path, body=None):
        content = "application/merge-patch+json" if method == "PATCH" else "application/json"
        self.conn.request(method, path, json.dumps(body) if body is not None else None,
                          {"Content-Type": content})
        reply = self.conn.getresponse()
        outcome = json.loads(reply.read())
        if reply.status >= 300:
            raise RuntimeError(f"{method} {path}: HTTP {reply.status} {outcome.get('reason')}")
        return outcome

    def request(self, method, path, body):
        # Shared churn streams use part of the nca client interface. Translate into the
        # corresponding Deployment operation while keeping the same request clocks.
        if method == "POST":
            name = path.split("/")[3]
            return self.call("PATCH", DEPLOYMENTS + "/" + name, {"spec": body})
        [app] = body["apps"]
        wanted = manifest(app)
        if app["name"] in self.deleted:
            result = self.call("POST", DEPLOYMENTS, wanted)
            self.deleted.remove(app["name"])
            return result
        return self.call("PATCH", DEPLOYMENTS + "/" + app["name"], {"spec": wanted["spec"]})

    def delete(self, name):
        self.call("DELETE", DEPLOYMENTS + "/" + name, {"propagationPolicy": "Background"})
        self.deleted.add(name)


def manifest(app):
    pod = app["pods"][0]
    label = {"perf-workload": "churn", "perf-app": app["name"]}
    container = {"name": "web", "image": pod["image"], "imagePullPolicy": "IfNotPresent",
                 "env": [{"name": key, "value": value} for key, value in pod["env"].items()],
                 "resources": {"requests": {"cpu": "50m", "memory": "32Mi"},
                               "limits": {"cpu": "50m", "memory": "32Mi"}}}
    return {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": app["name"], "labels": label},
            "spec": {"replicas": pod["replicas"], "selector": {"matchLabels": label},
                     "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
                     "template": {"metadata": {"labels": label}, "spec": {"containers": [container]}}}}


def rows(client):
    return client.call("GET", DEPLOYMENTS + "?labelSelector=perf-workload%3Dchurn")["items"]


def converged(client, apps):
    wanted = {app["name"]: manifest(app)["spec"] for app in apps.values()}
    current = rows(client)
    if len(current) != len(wanted):
        return False
    for dep in current:
        spec = dep["spec"]
        state = dep.get("status", {})
        ref = wanted[dep["metadata"]["name"]]
        if state.get("observedGeneration") != dep["metadata"]["generation"]:
            return False
        if any(state.get(key) != ref["replicas"] for key in ("replicas", "readyReplicas", "updatedReplicas")):
            return False
        [actual] = spec["template"]["spec"]["containers"]
        [target] = ref["template"]["spec"]["containers"]
        if any(actual[key] != target[key] for key in ("image", "env")):
            return False
    return True


def main(certs, *hosts):
    def client(worker):
        return KubeMutation(hosts[worker % len(hosts)], Path(certs))

    observer = client(0)
    with (ARTIFACTS / "perf009-k3s-requests.csv").open("w", newline="") as file:
        table = csv.writer(file)
        table.writerow(("repeat", "seed", "sequence", "client", "operation", "app",
                        "sent_s", "answered_s", "success"))
        for repetition in range(6):
            before = {i: fixture(i, prefix=f"churn-r{repetition}") for i in range(APPS)}
            for app in before.values():
                observer.call("POST", DEPLOYMENTS, manifest(app))
            wait_for(lambda: converged(observer, before), "100 cohort Pods Ready", timeout=150)
            count, seed = (500, SEED) if repetition else (50, SEED - 1)
            samples = []
            desired, last = churn(client, before, seed, count, samples)
            for sample in sorted(samples):
                table.writerow((repetition, seed, *sample))
            file.flush()
            try:
                wait_for(lambda: converged(observer, desired), "all Deployments Ready at final generation", timeout=120)
                settled = time.monotonic() - last
            except RuntimeError:
                settled = float("inf")
            ms = [(row[5] - row[4]) * 1000 for row in samples]
            print(f"PERF-009 product=k3s run={repetition} seed={seed} mutations={count} "
                  f"sent_in_20s={sum(r[4] <= 20 for r in samples)} successes={sum(r[6] for r in samples)} "
                  f"p50_ms={pct(ms,.5):.5f} p99_ms={pct(ms,.99):.5f} settled_s={settled:.5f}", flush=True)
            for app in before.values():
                observer.delete(app["name"])
            wait_for(lambda: not rows(observer) and not observer.call("GET",
                "/api/v1/namespaces/default/pods?labelSelector=perf-workload%3Dchurn")["items"],
                "previous Deployment cohort and Pods removed", timeout=150)
    observer.close()


if __name__ == "__main__":
    main(*sys.argv[1:])