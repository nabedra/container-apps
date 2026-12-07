"""Use bundled CoreDNS with a headless service and stable pod ordinals."""

import json

from perf_cluster import Fleet, docker
from perf_network import ARTIFACTS, IMAGE, endpoint_cgroup, measure_dns
from perf_workloads import wait_for


NAMESPACE = "perf-dns"
STATEFUL = "backend"
DOMAIN = STATEFUL + "." + NAMESPACE + ".svc.cluster.local"


def kubectl(*args, data=None):
    return docker("exec", "-i", Fleet.container("m1"), "k3s", "kubectl",
                  "--request-timeout=110s", *args, data=data).stdout


def manifest(kind, name, spec, api="v1"):
    return {"apiVersion": api, "kind": kind, "metadata": {"name": name, "namespace": NAMESPACE},
            "spec": spec}


def apply(resource):
    kubectl("apply", "-f", "-", data=json.dumps(resource))


def main():
    coredns = json.loads(kubectl("-n", "kube-system", "get", "deployment", "coredns", "-o", "json"))
    print("PERF-017 coredns_image=" + coredns["spec"]["template"]["spec"]["containers"][0]["image"], flush=True)
    kubectl("create", "namespace", NAMESPACE)
    labels = {"fixture": STATEFUL}
    container = {"name": "toolbox", "image": IMAGE, "imagePullPolicy": "Never",
                 "command": ["sleep", "infinity"], "ports": [{"containerPort": 8080}],
                 "resources": {"limits": {"cpu": "1", "memory": "256Mi"},
                               "requests": {"cpu": "50m", "memory": "32Mi"}}}
    apply(manifest("Service", STATEFUL, {"clusterIP": "None", "selector": labels,
                                       "ports": [{"name": "fixture", "port": 8080}]}))
    spread = {"requiredDuringSchedulingIgnoredDuringExecution": [{
        "labelSelector": {"matchLabels": labels}, "topologyKey": "kubernetes.io/hostname",
    }]}
    apply(manifest("StatefulSet", STATEFUL, {
        "serviceName": STATEFUL, "replicas": 3, "podManagementPolicy": "Parallel",
        "selector": {"matchLabels": labels},
        "template": {"metadata": {"labels": labels}, "spec": {
            "affinity": {"podAntiAffinity": spread}, "containers": [container],
        }},
    }, api="apps/v1"))
    apply(manifest("Pod", "query", {"nodeName": "m1", "containers": [container]}))

    def ready():
        rows = json.loads(kubectl("-n", NAMESPACE, "get", "pods", "-o", "json"))["items"]
        if len(rows) == 4 and all(any(c["type"] == "Ready" and c["status"] == "True"
                                     for c in r["status"].get("conditions", [])) for r in rows):
            return rows
    ready_rows = wait_for(ready, "CoreDNS comparison pods Ready", timeout=120)
    targets = [row for row in ready_rows if row["metadata"]["name"].startswith(STATEFUL + "-")]
    assert len({row["spec"]["nodeName"] for row in targets}) == 3
    for row in targets:
        endpoint_cgroup(lambda *args: kubectl("-n", NAMESPACE, "exec", row["metadata"]["name"], "--", *args))
    expected = {DOMAIN: {r["status"]["podIP"] for r in targets},
                f"{STATEFUL}-0.{DOMAIN}": {next(r["status"]["podIP"] for r in targets
                                               if r["metadata"]["name"] == STATEFUL + "-0")}}

    def execute(*args, data=None):
        return kubectl("-n", NAMESPACE, "exec", "-i", "query", "--", *args, data=data)

    resolver = execute("awk", '$1=="nameserver" { print $2; exit }', "/etc/resolv.conf").strip()
    measured = measure_dns("coredns", execute, resolver, expected)
    ours = json.loads((ARTIFACTS / "perf017-nca-summary.json").read_text())
    print(f"PERF-017 aggregate_nca_over_coredns={ours[0] / measured[0]:.5f} "
          f"ordinal_nca_over_coredns={ours[1] / measured[1]:.5f}")


if __name__ == "__main__":
    main()
