"""Use bundled Traefik and the same fourth-container digest cutover oracle."""

import csv
import json
import statistics
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from perf_route_roll import APP, DOMAIN, NGINX, PORT, Client, trial


LABELS = {"app": APP}


def kube(*args, data=None):
    return subprocess.run(["/fixture/k3s", "kubectl", "--kubeconfig=/fixture/kubeconfig.yaml",
                           "--request-timeout=12s", *args], input=data, capture_output=True,
                          check=True, text=True, timeout=16).stdout


class KubeClient(Client):
    def __init__(self, gateway):
        self.gateway = gateway
        self.thread = threading.local()

    def apply(self, image):
        kube("set", "image", f"deployment/{APP}", f"web={image}")
        return time.monotonic()

    def confirmed(self, digest):
        pods = json.loads(kube("get", "pods", "-l", f"app={APP}", "-o", "json"))["items"]
        if len(pods) != 2 or len({p["spec"].get("nodeName") for p in pods}) != 2:
            return False
        for p in pods:
            status = p.get("status", {}).get("containerStatuses", [])
            if len(status) != 1 or not status[0]["ready"] or not status[0]["imageID"].endswith(digest):
                return False
        return True


def create(old, new):
    env = [{"name": label, "value": reference.rsplit("@", 1)[1]}
           for label, reference in (("FIXTURE_OLD", old), ("FIXTURE_NEW", new))]
    command = """case "$(cat /fixture/flavor)" in
1) printf '%s' "$FIXTURE_OLD" >/fixture/body ;;
2) printf '%s' "$FIXTURE_NEW" >/fixture/body ;;
*) exit 7 ;;
esac
""" + "cat >/tmp/perf.nginx <<'CONF'\n" + NGINX + "CONF\nexec nginx -c /tmp/perf.nginx -g 'daemon off;'"
    container = {"name": "web", "image": old, "imagePullPolicy": "Never", "env": env,
                 "command": ["sh", "-ec", command], "ports": [{"containerPort": PORT}],
                 "readinessProbe": {"httpGet": {"path": "/", "port": PORT}, "periodSeconds": 1},
                 "resources": {"requests": {"cpu": "50m", "memory": "32Mi"},
                               "limits": {"cpu": "50m", "memory": "32Mi"}}}
    affinity = {"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [
        {"labelSelector": {"matchLabels": LABELS}, "topologyKey": "kubernetes.io/hostname"},
    ]}}
    resources = [{"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": APP}, "spec": {
        "replicas": 2, "selector": {"matchLabels": LABELS},
        "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
        "template": {"metadata": {"labels": LABELS}, "spec": {"containers": [container], "affinity": affinity}},
    }}, {"apiVersion": "v1", "kind": "Service", "metadata": {"name": APP}, "spec": {
        "selector": LABELS, "ports": [{"port": PORT, "targetPort": PORT}],
    }}, {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress", "metadata": {"name": APP}, "spec": {
        "ingressClassName": "traefik", "rules": [{"host": DOMAIN, "http": {"paths": [
            {"path": "/", "pathType": "Prefix", "backend": {"service": {"name": APP, "port": {"number": PORT}}}},
        ]}}],
    }}]
    kube("create", "-f", "-", data=json.dumps({"apiVersion": "v1", "kind": "List", "items": resources}))


def main(gateway, old, new):
    create(old, new)
    client = KubeClient(gateway)
    observed = set()
    deadline = time.monotonic() + 120
    while len(observed) != 2:
        assert time.monotonic() < deadline, "both initial Traefik targets must be reached"
        _, _, status, backend, body = client.get()
        if status == 200 and body == old.rsplit("@", 1)[1] and backend:
            observed.add(backend)
        time.sleep(.1)
    results = [], []
    with open("/tmp/perf019-k3s.csv", "w", newline="") as file, ThreadPoolExecutor(max_workers=16) as pool:
        table = csv.writer(file)
        table.writerow(("repeat", "sent_relative_s", "received_relative_s", "status", "backend", "digest"))
        for i in range(8):
            first, last, errors, answer, trace = trial(client, pool, old, new)
            if i:
                results[0].append(first)
                results[1].append(last)
            for sent, received, status, backend, digest in trace:
                table.writerow((i, sent - answer, received - answer, status, backend, digest))
            file.flush()
            print(f"PERF-019 product=k3s run={i} first_new_s={first:.6f} last_old_s={last:.6f} "
                  f"responses={len(trace)} errors={errors}", flush=True)
            old, new = new, old
    for label, values in zip(("first_new", "last_old"), results):
        print(f"PERF-019 product=k3s metric={label} n=7 min_s={min(values):.6f} "
              f"median_s={statistics.median(values):.6f} max_s={max(values):.6f}", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])