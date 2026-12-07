"""Observe an etcd leader-kill companion without rerunning the capped nca case."""

import csv
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_failover import Writers
from perf_kube_resources import etcd_metric, get_object, ready_workloads, workload
from perf_workloads import wait_for


NODES = ("m1", "m2", "m3")
API = "/api/v1/namespaces/default/configmaps"


def call(machine, *args):
    return docker("exec", "-i", Fleet.container(machine), *args).stdout


class KubeWriters(Writers):
    def __init__(self, host, certs, target):
        self.host = host
        self.context = ssl.create_default_context(cafile=certs / "certificate-authority.pem")
        self.context.load_cert_chain(certs / "client-certificate.pem", certs / "client-key.pem")
        self.local = threading.local()
        self.quit = threading.Event()
        self.rows = []
        self.lock = threading.Lock()
        self.target = target

    def connection(self):
        if not hasattr(self.local, "conn"):
            self.local.conn = http.client.HTTPSConnection(self.host, 6443, context=self.context, timeout=14)
        return self.local.conn

    def write(self, sequence):
        key = f"fixture-{sequence:04}"
        body = json.dumps({"data": {key: "done"}})
        headers = {"Content-Type": "application/merge-patch+json"}
        submitted = time.monotonic()
        for retry in range(4):
            sent = time.monotonic()
            conn = self.connection()
            try:
                conn.request("PATCH", API + "/" + self.target, body, headers)
                reply = conn.getresponse()
                document = json.loads(reply.read())
                status, reason = reply.status, document.get("reason", "")
                if 200 <= status < 300:
                    assert document["data"][key] == "done"
            except (OSError, EOFError, http.client.HTTPException):
                conn.close()
                status, reason = 0, "connection_error"
            observed = time.monotonic()
            with self.lock:
                self.rows.append((sequence, retry, submitted, sent, observed, status, reason))
            if status and status < 500:
                return
            time.sleep(.1)


def healthy():
    try:
        nodes = get_object("nodes")["items"]
    except (OSError, subprocess.SubprocessError):
        return False
    if len(nodes) == 3 and all(any(c["type"] == "Ready" and c["status"] == "True"
                                  for c in node["status"]["conditions"]) for node in nodes):
        return True
    return False


def leader():
    try:
        owners = [machine for machine in NODES if etcd_metric(machine)[0] == 1]
    except (OSError, subprocess.SubprocessError):
        return None
    return owners[0] if len(owners) == 1 else None


def main(certs, image, *ips):
    hosts = dict(zip(NODES, ips, strict=True))
    workload("m1", image)
    results = []
    with (Path(os.environ["PERF_ARTIFACTS"]) / "perf007-k3s.csv").open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("run", "leader", "follower", "request", "retry", "sent_s", "answer_s", "status", "reason"))
        for i in range(8):
            current = wait_for(leader, "active etcd leader on healthy servers")
            assert healthy() and ready_workloads("m1")
            peer = next(node for node in NODES if node != current)
            target = f"perf-failover-{i}"
            call(peer, "k3s", "kubectl", "create", "configmap", target, "--from-literal=ready=yes")
            send = KubeWriters(hosts[peer], Path(certs), target)
            start = time.monotonic()
            with ThreadPoolExecutor(max_workers=1) as pool:
                traffic = pool.submit(send.run, start)
                try:
                    time.sleep(3)
                    wait_for(lambda: len(send.successes(time.monotonic() - 3)) >= 20,
                             "20 initial ConfigMap replies", timeout=10)
                    assert leader() == current
                    call(current, "systemctl", "kill", "--signal=SIGKILL", "--kill-whom=main", "k3s-perf.service")
                    fault = time.monotonic()
                    previous = [answer for _, answer in send.successes(fault - 3) if answer <= fault]
                    assert len(previous) >= 20
                    first = wait_for(lambda: min((answer for _, answer in send.successes(fault)),
                                                  default=None), "post-kill ConfigMap reply", timeout=20)
                finally:
                    send.quit.set()
                    traffic.result()
            elapsed = first - max(previous)
            for seq, retry, _, sent, answer, status, reason in send.rows:
                writer.writerow((i, current, peer, seq, retry, sent-fault, answer-fault, status, reason))
            file.flush()
            if i:
                results.append(elapsed)
            print(f"PERF-007 product=k3s run={i} killed={current} endpoint={peer} "
                  f"successes_before={len(previous)} gap_s={elapsed:.6f}", flush=True)
            call(current, "systemctl", "start", "k3s-perf.service")
            wait_for(lambda: healthy() and leader(), "three restored etcd metrics endpoints and leader", timeout=135)
            wait_for(lambda: ready_workloads("m1"), "ten restored Ready workloads", timeout=135)
    assert len(results) == 7
    print(f"PERF-007 product=k3s n=7 min_s={min(results):.6f} median_s={pct(results,.50):.6f} "
          f"max_s={max(results):.6f}", flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
