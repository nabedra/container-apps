"""Use k3s Deployment/Pod watch boundaries matched to the nca lifecycle cases."""

import http.client
import json
import os
import queue
import re
import ssl
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from bench import pct
from perf_workloads import wait_for


DEPLOYMENTS = "/apis/apps/v1/namespaces/default/deployments"
PODS = "/api/v1/namespaces/default/pods"


class Observation(NamedTuple):
    seen: float
    pod: dict


class Kube:
    def __init__(self, host, certs):
        context = ssl.create_default_context(cafile=certs / "certificate-authority.pem")
        context.load_cert_chain(certs / "client-certificate.pem", certs / "client-key.pem")
        self.api = http.client.HTTPSConnection(host, 6443, context=context, timeout=20)
        self.watch = http.client.HTTPSConnection(host, 6443, context=context, timeout=120)
        self.events = queue.Queue()
        self.accepted = threading.Event()
        threading.Thread(target=self.read_watch, daemon=True).start()
        assert self.accepted.wait(15), "k3s did not open the pod watch"

    def request(self, method, path, body=None):
        data = json.dumps(body) if body is not None else None
        content = "application/merge-patch+json" if method == "PATCH" else "application/json"
        self.api.request(method, path, data, {"Content-Type": content})
        reply = self.api.getresponse()
        output = json.loads(reply.read())
        assert 200 <= reply.status < 300, (method, path, reply.status, output.get("reason"))
        return output

    def read_watch(self):
        try:
            self.watch.request("GET", PODS + "?watch=true&labelSelector=fixture%3Dperf")
            reply = self.watch.getresponse()
            if reply.status != 200:
                raise RuntimeError(f"pod watch HTTP {reply.status}")
            self.accepted.set()
            while line := reply.readline():
                received = time.monotonic()
                event = json.loads(line)
                if event["type"] == "ERROR":
                    raise RuntimeError("pod watch ended with Error")
                if event["type"] in ("ADDED", "MODIFIED"):
                    self.events.put(Observation(received, event["object"]))
            raise RuntimeError("pod watch closed")
        except Exception as error:
            self.events.put(error)

    def apply(self, name, image, replicas, probe):
        labels = {"fixture": "perf", "target": name}
        container = {"name": "web", "image": image, "imagePullPolicy": "IfNotPresent"}
        if probe:
            container.update(resources={"requests": {"cpu": "50m", "memory": "32Mi"}},
                             readinessProbe={"httpGet": {"path": "/", "port": 80}, "periodSeconds": 1})
        body = {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": name},
                "spec": {"replicas": replicas, "selector": {"matchLabels": labels},
                         "strategy": {"type": "RollingUpdate", "rollingUpdate": {
                             "maxSurge": 1, "maxUnavailable": 0}},
                         "template": {"metadata": {"labels": labels}, "spec": {
                             "topologySpreadConstraints": [{"maxSkew": 1, "topologyKey": "kubernetes.io/hostname",
                                 "whenUnsatisfiable": "ScheduleAnyway", "labelSelector": {"matchLabels": labels}}],
                             "containers": [container]}}}}
        self.request("POST", DEPLOYMENTS, body)

    def current(self, name):
        return self.request("GET", PODS + "?labelSelector=target%3D" + name)["items"]

    def delete(self, name):
        self.request("DELETE", DEPLOYMENTS + "/" + name, {"propagationPolicy": "Foreground"})
        wait_for(lambda: not self.current(name), f"{name} pods removed")

    def await_pods(self, name, sent, answered, count, enabled, excluded, image):
        seen = {}
        deadline = answered + 120
        while len(seen) < count and time.monotonic() < deadline:
            try:
                item = self.events.get(timeout=.25)
            except queue.Empty:
                continue
            if isinstance(item, Exception):
                raise item
            when, row = item
            identity = row["metadata"]["uid"]
            status = row.get("status", {})
            if (when < sent or identity in excluded or row["metadata"]["labels"]["target"] != name
                    or row["spec"]["containers"][0]["image"] != image or status.get("phase") != "Running"):
                continue
            if enabled and not any(c["type"] == "Ready" and c["status"] == "True"
                                   for c in status.get("conditions", [])):
                continue
            seen.setdefault(identity, max(0, when - answered))
        assert len(seen) == count, f"expected {count} new {name} pods, observed {len(seen)}"
        return list(seen.values())


def startup(kube, images):
    samples = []
    prefix = os.environ.get("NCA_PERF_STARTUP_K3S_PREFIX")
    cache_trace = []
    for repetition in range(75):
        name = f"startup-{repetition}"
        assert not kube.current(name)
        if prefix:
            cache_ids = startup_cache_ids(prefix, images[0])
        sent = time.monotonic()
        kube.apply(name, images[0], 3, False)
        answered = time.monotonic()
        latencies = kube.await_pods(name, sent, answered, 3, False, set(), images[0])
        if prefix:
            rows = kube.current(name)
            assert len(rows) == 3 and all(
                row["spec"]["containers"][0]["imagePullPolicy"] == "IfNotPresent"
                for row in rows
            )
            assert startup_cache_ids(prefix, images[0]) == cache_ids
            cache_trace.append((repetition, cache_ids, {row["metadata"]["uid"] for row in rows}))
        if repetition >= 5:
            samples.extend(latencies)
            for value in latencies:
                print(f"PERF-011 product=k3s run={repetition - 5} ready_s={value:.6f}", flush=True)
        kube.delete(name)
    if prefix:
        uids = set().union(*(row[2] for row in cache_trace))
        events = kube.request("GET", "/api/v1/namespaces/default/events")["items"]
        pulls = [item for item in events if item["involvedObject"].get("uid") in uids
                 and item.get("reason") in ("Pulling", "FailedToPullImage", "ErrImagePull")]
        print(f"PERF-011 k3s_cache_repetitions={len(cache_trace)} "
              f"container_uids={len(uids)} pulling_events={len(pulls)} "
              f"image_ids={','.join(cache_trace[-1][1])}", flush=True)
        assert len(uids) == 225 and not pulls
    assert len(samples) == 210
    summary("PERF-011", samples)


def startup_cache_ids(prefix, reference):
    identities = []
    for machine in ("m1", "m2", "m3"):
        result = subprocess.run(
            ["docker", "exec", f"{prefix}-{machine}", "k3s", "crictl", "inspecti", reference],
            check=True, capture_output=True, timeout=10,
        )
        identities.append(json.loads(result.stdout)["status"]["id"])
    assert len(set(identities)) == 1
    return identities


def healthy(kube, name, count):
    rows = kube.current(name)
    if len(rows) == count and all(any(c["type"] == "Ready" and c["status"] == "True"
                                     for c in p["status"].get("conditions", [])) for p in rows):
        return rows


def quantity(value):
    factors = {
        "Ki": 2 ** 10, "Mi": 2 ** 20, "Gi": 2 ** 30, "Ti": 2 ** 40,
        "Pi": 2 ** 50, "Ei": 2 ** 60, "n": Decimal("1e-9"), "u": Decimal("1e-6"),
        "m": Decimal("1e-3"), "k": 10 ** 3, "M": 10 ** 6, "G": 10 ** 9,
        "T": 10 ** 12, "P": 10 ** 15, "E": 10 ** 18,
    }
    value = str(value)
    for suffix, factor in factors.items():
        if value.endswith(suffix):
            return Decimal(value[:-len(suffix)]) * factor
    return Decimal(value)


def scale_capacity(kube):
    nodes = kube.request("GET", "/api/v1/nodes")["items"]
    assert len(nodes) == 3
    pods = kube.request("GET", "/api/v1/pods")["items"]
    for node in nodes:
        name = node["metadata"]["name"]
        alloc = node["status"]["allocatable"]
        assert any(c["type"] == "Ready" and c["status"] == "True"
                   for c in node["status"]["conditions"])
        running = [p["spec"] for p in pods if p["spec"].get("nodeName") == name
                   and p["status"].get("phase") not in ("Succeeded", "Failed")]
        for resource, machine_limit, requested in (
            ("cpu", 4, Decimal("0.050")), ("memory", 4 * (2 ** 30), 32 * (2 ** 20)),
        ):
            # Counting all init-container requests is conservative for available capacity.
            used = sum(quantity(c.get("resources", {}).get("requests", {}).get(resource, 0))
                       for p in running for c in p["containers"] + p.get("initContainers", []))
            used += sum(quantity(p.get("overhead", {}).get(resource, 0)) for p in running)
            free = min(quantity(alloc[resource]), machine_limit) - used
            assert free >= 25 * requested, (name, resource, free)


def scale_runtime(name, images):
    prefix = os.environ.get("NCA_PERF_SCALE_K3S_PREFIX")
    if not prefix:
        return True
    count = 0
    for machine in ("m1", "m2", "m3"):
        command = ["docker", "exec", f"{prefix}-{machine}", "k3s", "crictl"]
        for image in images:
            subprocess.run([*command, "inspecti", image], check=True, timeout=10,
                           stdout=subprocess.DEVNULL)
        result = subprocess.run([*command, "ps", "--output", "json"], check=True, timeout=10,
                                stdout=subprocess.PIPE, text=True)
        count += sum(row.get("labels", {}).get("io.kubernetes.pod.name", "").startswith(name + "-")
                     and row["metadata"]["name"] == "web"
                     for row in json.loads(result.stdout)["containers"])
    return count == 1


def rollout_or_scale(kube, images, rollout=False):
    name = "perf-rollout" if rollout else "perf-scale"
    initial = 6 if rollout else 1
    kube.apply(name, images[0], initial, True)
    samples = []
    record = "PERF-014" if rollout else "PERF-012"
    for repetition in range(8):
        previous = wait_for(lambda: healthy(kube, name, initial), f"{initial} Ready before mutation")
        if not rollout:
            wait_for(lambda: scale_runtime(name, images), "one live cached runtime container")
            scale_capacity(kube)
        excluded = {p["metadata"]["uid"] for p in previous}
        image = images[(repetition + 1) % 2] if rollout else images[0]
        change = {"template": {"spec": {"containers": [{"name": "web", "image": image,
                   "imagePullPolicy": "IfNotPresent", "resources": {"requests": {"cpu": "50m", "memory": "32Mi"}},
                   "readinessProbe": {"httpGet": {"path": "/", "port": 80}, "periodSeconds": 1}}]}}} if rollout else {
                   "replicas": 50}
        sent = time.monotonic()
        kube.request("PATCH", DEPLOYMENTS + "/" + name, {"spec": change})
        answered = time.monotonic()
        latencies = kube.await_pods(name, sent, answered, 6 if rollout else 49, True, excluded, image)
        elapsed = max(latencies)
        if rollout:
            def no_old_pods():
                current = healthy(kube, name, 6)
                return current if current and all(p["metadata"]["uid"] not in excluded for p in current) else None
            wait_for(no_old_pods, "six Ready and every old pod removed")
            elapsed = time.monotonic() - answered
        if repetition:
            samples.append(elapsed)
            print(f"{record} product=k3s run={repetition} elapsed_s={elapsed:.6f}", flush=True)
        if not rollout:
            kube.request("PATCH", DEPLOYMENTS + "/" + name, {"spec": {"replicas": 1}})
    if not rollout:
        wait_for(lambda: healthy(kube, name, 1), "last scale returned to one Ready pod")
        wait_for(lambda: scale_runtime(name, images), "one live cached runtime container after final scale down")
        print("PERF-012 product=k3s final_boundary=one_ready", flush=True)
    kube.delete(name)
    summary(record, samples)


def summary(record, samples):
    p99 = f" p99_s={pct(samples, .99):.6f}" if record == "PERF-011" else ""
    print(f"{record} product=k3s n={len(samples)} min_s={min(samples):.6f} "
          f"median_s={pct(samples, .50):.6f}{p99} max_s={max(samples):.6f}")


def compare(mode, nca_log, kube_log):
    record, metric, limit = {"startup": ("PERF-011", "p99_s", 1.25),
                             "scale": ("PERF-012", "median_s", 1.25),
                             "rollout": ("PERF-014", "median_s", 1.5)}[mode]

    def measure(file):
        line = next(line for line in Path(file).read_text().splitlines()
                    if line.startswith(record + " ") and " n=" in line)
        return float(re.search(fr"{metric}=([0-9.]+)", line)[1])

    ratio = measure(nca_log) / measure(kube_log)
    print(f"{record} metric={metric} nca_over_k3s={ratio:.6f} limit={limit:.2f} pass={ratio <= limit}")
    return ratio <= limit


def compare_edge(mode, nca_log, kube_log):
    record, count, limit, metrics = {
        "route-roll": ("PERF-019", "7", Decimal("1.5"), (("first_new", 6, 10), ("last_old", 20, 30))),
        "autoscale": ("PERF-023", "5", Decimal("1.0"), ((None, 25, 40),)),
    }[mode]

    def summary_row(path, metric):
        rows = [dict(re.findall(r"(\w+)=([\w.]+)", line))
                for line in Path(path).read_text().splitlines() if line.startswith(record + " ")]
        row, = [r for r in rows if r.get("n") == count and r.get("metric") == metric]
        return Decimal(row["median_s"]), Decimal(row["max_s"]), row.get("absolute_pass") != "False"

    passed = True
    for metric, median_limit, max_limit in metrics:
        nca_median, nca_max, absolute_pass = summary_row(nca_log, metric)
        kube_median, _, _ = summary_row(kube_log, metric)
        ratio = nca_median / kube_median
        qualified = absolute_pass and nca_median <= median_limit and nca_max <= max_limit and ratio <= limit
        print(f"{record} metric={metric or 'first_added_ready'} nca_over_k3s={ratio:.6f} "
              f"limit={limit} pass={qualified}")
        passed &= qualified
    return passed


if __name__ == "__main__":
    comparisons = {"compare": compare, "compare-edge": compare_edge}
    if sys.argv[1] in comparisons:
        sys.exit(not comparisons[sys.argv[1]](*sys.argv[2:]))
    mode, host, certs, *images = sys.argv[1:]
    kube = Kube(host, Path(certs))
    if mode == "startup":
        startup(kube, images)
    else:
        rollout_or_scale(kube, images, rollout=mode == "rollout")
