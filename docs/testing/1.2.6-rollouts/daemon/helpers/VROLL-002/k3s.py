"""Recorded beside VROLL-002, without a bound: k3s (1 server, 2 agents, its bundled Traefik) on the same
machine, the same app and load, then the bad version (a); the failed requests of the 60 s after.

    python3 k3s.py OUT WORK
"""
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT, WORK = Path(sys.argv[1]), Path(sys.argv[2])
P = "nca-128r-k3s"
NODES = [f"{P}-s", f"{P}-a1", f"{P}-a2"]
K3S = "rancher/k3s:v1.33.6-k3s1"


def run(*args, text=None, check=True, timeout=600, env=None):
    done = subprocess.run(args, input=text, capture_output=True, text=True, timeout=timeout, env=env)
    if check and done.returncode:
        raise RuntimeError(f"{args[:4]} exited {done.returncode}: {done.stderr[-400:]}")
    return done.stdout


def kubectl(*args, text=None, check=True):
    return run("docker", "exec", "-i", NODES[0], "kubectl", *args, text=text, check=check)


def until(what, ok, limit=420):
    end = time.monotonic() + limit
    while not ok():
        if time.monotonic() > end:
            raise RuntimeError(f"k3s: {what} not within {limit} s")
        time.sleep(1)


mirrors = WORK / "registries.yaml"
mirrors.write_text('mirrors:\n  docker.io:\n    endpoint: ["https://mirror.gcr.io"]\n')
run("docker", "network", "create", "--subnet", "172.31.230.0/24", P)
env = dict(os.environ, K3S_TOKEN=secrets.token_hex(16))
for name in NODES:
    agent = name != NODES[0]
    run("docker", "run", "-d", "--name", name, "--hostname", name, "--privileged", "--cgroupns=private",
        "--cpus", "4", "--memory", "6g", "--tmpfs", "/run", "--tmpfs", "/var/run", "--network", P, "-e", "K3S_TOKEN",
        *(["-e", f"K3S_URL=https://{NODES[0]}:6443"] if agent else []),
        "-v", f"{mirrors}:/etc/rancher/k3s/registries.yaml:ro", K3S, "agent" if agent else "server", env=env)
until("three nodes Ready", lambda: kubectl("get", "nodes", "--no-headers", check=False).split().count("Ready") == 3)
tar = WORK / "vroll-app.tar"
run("docker", "save", "-o", str(tar), "vroll-app:1")
for name in NODES:
    with open(tar, "rb") as file:
        subprocess.run(["docker", "exec", "-i", name, "ctr", "images", "import", "-"], stdin=file, check=True,
                       capture_output=True, timeout=600)
until("traefik", lambda: "successfully" in kubectl("-n", "kube-system", "rollout", "status", "deploy/traefik",
                                                   "--timeout=2s", check=False))
variables = {"APP": "web", "VERSION": "k0", "MODE": "good"}
probe = {"httpGet": {"path": "/health?probe=ready", "port": 8080}, "periodSeconds": 2}
objects = [
    # Kubernetes' own defaults for the rollout: it looks at the ready check and at nothing else.
    {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "web"}, "spec": {
        "replicas": 3, "selector": {"matchLabels": {"app": "web"}},
        "template": {"metadata": {"labels": {"app": "web"}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [{
            "name": "web", "image": "docker.io/library/vroll-app:1", "imagePullPolicy": "Never",
            "env": [{"name": k, "value": v} for k, v in variables.items()], "readinessProbe": probe}]}}}},
    {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "web"},
     "spec": {"selector": {"app": "web"}, "ports": [{"port": 8080, "targetPort": 8080}]}},
    {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress", "metadata": {"name": "web"}, "spec": {"rules": [{
        "host": "web.test", "http": {"paths": [{"path": "/", "pathType": "Prefix",
                                                "backend": {"service": {"name": "web", "port": {"number": 8080}}}}]}}]}},
]
kubectl("apply", "-f", "-", text=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}))
addresses = [run("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", n).strip()
             for n in NODES[:2]]
(WORK / "out").mkdir(exist_ok=True)
log = WORK / "out" / "load-k3s.jsonl"
log.touch()


def rows():
    return [json.loads(x) for x in log.read_text().split("\n")[:-1] if x]


load = f"{P}-load"
run("docker", "run", "-d", "--name", load, "--network", P, "--user", f"{os.getuid()}:{os.getgid()}",
    "--ulimit", "nofile=65536:65536", "-v", f"{HERE}/load.py:/load.py:ro", "-v", f"{WORK}/out:/out",
    "python:3.11-slim-bookworm", "python3", "-u", "/load.py", "--targets", ",".join(addresses), "--host", "web.test",
    "--out", "/out/load-k3s.jsonl")


def steady():
    last = [r for r in rows() if r["s"] >= time.time() - 6 and r["s"] < time.time() - 1]
    return len(last) > 500 and all(r["st"] == 200 and r.get("v") == "k0" for r in last)


until("10 s of the good version", steady)
time.sleep(15)
changed = time.time()
kubectl("set", "env", "deploy/web", "MODE=all500", "VERSION=a")
time.sleep(72)
run("docker", "stop", "-t", "20", load)
run("docker", "rm", "-f", load)
window = [r for r in rows() if changed <= r["s"] < changed + 60]
failed = [r for r in window if not (r["st"] == 200 and r.get("v"))]
first = min((r["e"] for r in window if r.get("v") == "a"), default=None)
rate_kept = all(sum(r["g"] == ingress and r["m"] == method for r in window) >= rate * 60 * 0.95
                for ingress in (1, 2) for method, rate in (("G", 50), ("P", 10)))
result = {"rate_kept": rate_kept, "k3s": run("docker", "exec", NODES[0], "k3s", "--version").splitlines()[0],
          "requests_60s": len(window), "failed": len(failed),
          "failed_get": sum(r["m"] == "G" for r in failed), "failed_post": sum(r["m"] == "P" for r in failed),
          "first_answer_of_a_s": None if first is None else round(first - changed, 1)}
(OUT / "k3s.json").write_text(json.dumps(result))
(OUT / "load-k3s.jsonl").write_bytes(log.read_bytes())
run("gzip", "-f", str(OUT / "load-k3s.jsonl"))
print("INFO k3s", json.dumps(result), flush=True)
