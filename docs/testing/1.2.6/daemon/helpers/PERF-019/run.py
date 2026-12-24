"""PERF-019: from the accepted change of image to the first new and the last old response, NCA and k3s."""
import json
import os
import secrets
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[5]
SHARED = HERE.parents[3] / "1.2.5/daemon/helpers/shared"
sys.path[:0] = [str(HERE.parent / "shared-older"), str(SHARED)]
import lines  # noqa: E402
from clients import Direct, app, deploy, wait_ready  # noqa: E402

PREFIX, SUBNET, WORK = os.environ["FIX_PREFIX"], os.environ["FIX_SUBNET"], Path(os.environ["FIX_WORK"])
OUT = Path(sys.argv[1])
K3S = "rancher/k3s:v1.33.6-k3s1"
COMMAND = ["sh", "-c", 'echo "$(cat /id) $HOSTNAME-$NCA_SLOT" >/tmp/index.html; echo ok >/tmp/health; '
                       "exec httpd -f -p 8080 -h /tmp"]


def run(*args, text=None, check=True, timeout=600):
    done = subprocess.run(args, input=text, capture_output=True, text=True, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError(f"{args[:4]} exited {done.returncode}: {done.stderr[-400:]}")
    return done.stdout


class Client:
    def __init__(self, network, address, name):
        self.rows, self.name = [], name
        self.process = subprocess.Popen(
            ["docker", "run", "--rm", "--name", name, "--network", network, "-v", f"{HERE}/client.py:/client.py:ro",
             "python:3.11-slim-bookworm", "python3", "-u", "/client.py", address, "p19.test"],
            stdout=subprocess.PIPE, text=True)
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            parts = line.split()
            if len(parts) >= 4:
                self.rows.append((int(parts[0]), int(parts[1]), int(parts[2]), parts[3], parts[4] if len(parts) > 4 else ""))

    def stop(self):
        run("docker", "rm", "-f", self.name, check=False)

    def only(self, letter, seconds=10):
        """The last `seconds` hold only 200s of `letter`, from at least two instances."""
        since = time.time_ns() - seconds * 10**9
        rows = [r for r in list(self.rows) if r[0] >= since]
        return (len(rows) > seconds * 30 and all(r[2] == 200 and r[3] == letter for r in rows)
                and len({r[4] for r in rows}) >= 2)


def repetitions(system, client, change):
    measured, current = [], "a"
    for index in range(8):  # one warm-up, then seven
        end = time.monotonic() + 180
        while not client.only(current):
            if time.monotonic() > end:
                raise RuntimeError(f"{system}: no 10 s of {current} alone from two instances within 180 s")
            time.sleep(1)
        new = "b" if current == "a" else "a"
        mark = len(client.rows)
        t0 = change(new)
        end = time.monotonic() + 180  # past the 50 s bound and the drain
        while not (time.time_ns() - t0 > 15 * 10**9 and client.only(new)):
            if time.monotonic() > end:
                break
            time.sleep(1)
        rows = [r for r in client.rows[mark:] if r[1] >= t0]
        first = min((r[1] for r in rows if r[3] == new and r[2] == 200), default=None)
        last = max((r[1] for r in rows if r[3] == current), default=t0)
        first = (first - t0) / 1e9 if first else float("inf")
        last = (last - t0) / 1e9
        failed = sum(r[2] != 200 for r in rows)
        print(f"{system} repetition {index}{' (warm-up)' if not index else ''} {current}->{new}: first new {first:.2f} s, "
              f"last old {last:.2f} s, failed {failed} of {len(rows)}, load {os.getloadavg()[0]:.1f}", flush=True)
        if index:
            measured.append((first, last, failed))
        current = new
    (OUT / f"timeline-{system}.txt").write_text("".join(" ".join(map(str, r)) + "\n" for r in client.rows))
    return measured


def nca():
    push = (WORK / "registry-push-ref").read_text().strip().replace("/busybox:stable", "/p19")
    images = {}
    for letter in "ab":
        run("docker", "tag", f"p19:{letter}", f"{push}:{letter}")
        out = run("docker", "push", f"{push}:{letter}")
        digest = out.split("digest: ")[1].split()[0]
        images[letter] = f"{SUBNET}.29:5000/live/p19@{digest}"
        for m in ("m1", "m2", "m3"):
            run("docker", "exec", f"{PREFIX}-{m}", "docker", "pull", "-q", images[letter])
    direct = Direct.from_env()

    def change(letter):
        answer = direct.request("POST", "/v3/deploy", deploy(app(
            "p19", scale=2, domain="p19.test", image=images[letter], command=COMMAND, health="/health")))
        accepted = time.time_ns()
        if answer["status"] >= 300:
            raise RuntimeError(f"deploy answered {answer['status']}")
        return accepted

    change("a")
    client = Client(f"{PREFIX}-net", f"{SUBNET}.11", f"{PREFIX}-client19")
    try:
        return repetitions("nca", client, change)
    finally:
        client.stop()


def k3s():
    token = secrets.token_hex(16)
    mirrors = WORK.parent / "p19-registries.yaml"
    mirrors.write_text('mirrors:\n  docker.io:\n    endpoint: ["https://mirror.gcr.io"]\n')
    run("docker", "network", "create", "--subnet", "172.31.165.0/24", "p19k")
    env = dict(os.environ, K3S_TOKEN=token)
    for name, extra in (("p19k-s", ["server"]), ("p19k-a1", ["agent"]), ("p19k-a2", ["agent"])):
        url = ["-e", "K3S_URL=https://p19k-s:6443"] if extra == ["agent"] else []
        subprocess.run(["docker", "run", "-d", "--name", name, "--hostname", name, "--privileged", "--cgroupns=private",
                        "--cpus", "4", "--memory", "4g", "--tmpfs", "/run", "--tmpfs", "/var/run", "--network", "p19k",
                        "-e", "K3S_TOKEN", *url, "-v", f"{mirrors}:/etc/rancher/k3s/registries.yaml:ro", K3S, *extra],
                       env=env, check=True, capture_output=True, timeout=600)

    def kubectl(*args, text=None, check=True):
        return run("docker", "exec", "-i", "p19k-s", "kubectl", *args, text=text, check=check)

    def until(what, ok, limit=420):
        end = time.monotonic() + limit
        while not ok():
            if time.monotonic() > end:
                raise RuntimeError(f"k3s: {what} not within {limit} s")
            time.sleep(3)

    until("three nodes Ready", lambda: kubectl("get", "nodes", "--no-headers", check=False).split().count("Ready") == 3)
    tar = WORK.parent / "p19.tar"
    run("docker", "save", "-o", str(tar), "p19:a", "p19:b")
    for name in ("p19k-s", "p19k-a1", "p19k-a2"):
        with open(tar, "rb") as file:
            subprocess.run(["docker", "exec", "-i", name, "ctr", "images", "import", "-"], stdin=file, check=True,
                           capture_output=True, timeout=600)
    until("traefik", lambda: "successfully" in kubectl("-n", "kube-system", "rollout", "status", "deploy/traefik",
                                                       "--timeout=2s", check=False))
    probe = lambda period, failures: {"httpGet": {"path": "/health", "port": 8080}, "periodSeconds": period,
                                      "timeoutSeconds": 2, "failureThreshold": failures}
    objects = [
        {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "p19"}, "spec": {
            "replicas": 2, "minReadySeconds": 10, "selector": {"matchLabels": {"app": "p19"}},
            "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}},
            "template": {"metadata": {"labels": {"app": "p19"}}, "spec": {"terminationGracePeriodSeconds": 1, "containers": [{
                "name": "p19", "image": "docker.io/library/p19:a", "imagePullPolicy": "Never",
                # The kubelet expands $(...) in a command; "$$" keeps it for the shell.
                "command": [c.replace("$(", "$$(") for c in COMMAND],
                "startupProbe": probe(2, 150), "readinessProbe": probe(5, 3), "livenessProbe": probe(10, 3)}]}}}},
        {"apiVersion": "v1", "kind": "Service", "metadata": {"name": "p19"},
         "spec": {"selector": {"app": "p19"}, "ports": [{"port": 8080, "targetPort": 8080}]}},
        {"apiVersion": "networking.k8s.io/v1", "kind": "Ingress", "metadata": {"name": "p19"}, "spec": {"rules": [{
            "host": "p19.test", "http": {"paths": [{"path": "/", "pathType": "Prefix",
                                                    "backend": {"service": {"name": "p19", "port": {"number": 8080}}}}]}}]}},
    ]
    kubectl("apply", "-f", "-", text=json.dumps({"apiVersion": "v1", "kind": "List", "items": objects}))
    address = run("docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", "p19k-s").strip()

    def change(letter):
        kubectl("set", "image", "deploy/p19", f"p19=docker.io/library/p19:{letter}")
        return time.time_ns()

    print("k3s: " + run("docker", "exec", "p19k-s", "k3s", "--version").splitlines()[0])
    client = Client("p19k", address, "p19k-client")
    try:
        return repetitions("k3s", client, change)
    finally:
        client.stop()


results = {}
for system, measure in (("nca", nca), ("k3s", k3s)):
    try:
        results[system] = measure()
    except Exception as error:
        print(f"INFO {system}: {error}", flush=True)
    if system == "nca":  # "nca stopped"
        subprocess.run(["bash", str(SHARED / "cluster.sh"), "down"], check=False, timeout=600)
(OUT / "results.json").write_text(json.dumps(results))
middle = {s: tuple(statistics.median(r[i] for r in rows) for i in (0, 1)) for s, rows in results.items()}
HOLD = 10  # seconds a new pod is held before it gets requests
for index, name, median_bound, max_bound in ((0, "first response of the new digest", 16, 20),
                                             (1, "last response of the old digest", 40, 50)):
    if "nca" not in results:
        lines.line("NOT OBSERVED", name, "no measurement")
        continue
    values = [r[index] for r in results["nca"]]
    lines.check(middle["nca"][index] <= median_bound and max(values) <= max_bound,
                f"{name} within {median_bound} s median and {max_bound} s at most",
                f"median {middle['nca'][index]:.2f}, min {min(values):.2f}, max {max(values):.2f} s; failed responses "
                f"{sum(r[2] for r in results['nca'])}")
    if "k3s" not in results:
        lines.line("NOT OBSERVED", f"{name}: median at most 1.5 times k3s", "no k3s measurement")
    else:
        ratio = middle["nca"][index] / middle["k3s"][index] if middle["k3s"][index] > 0 else float("inf")
        lines.check(ratio <= 1.5, f"{name}: median at most 1.5 times k3s",
                    f"{middle['nca'][index]:.2f} against {middle['k3s'][index]:.2f} s, {ratio:.2f}")
    if not index:  # reported next to the sentence, changes no verdict (READINGS)
        short = middle["nca"][index] - HOLD
        against = f", {short / middle['k3s'][index]:.2f} times k3s's {middle['k3s'][index]:.2f} s" if "k3s" in results else ""
        print(f"INFO {name} without the {HOLD} s hold of a new pod: median {short:.2f} s{against}")
lines.end()
