#!/usr/bin/env python3
"""EDGE-001 on a live cluster of ONE machine (``up.sh``): no command waits for a second machine, none answers
``unavailable``, and the work each command starts completes on that machine.

Runs on the WSL host (Python 3.11+ with the SDK of this clone on PYTHONPATH). Usage: check.py OUT_DIR
Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, EDGE001_MODE = product | control.

The writes are sent as raw HTTPS requests (fresh connection with the TLS handshake inside the time, key from
the fixture's key file, trust only the cluster CA of the key), so that the status of each answer is kept and
the time is the time of the write itself. The SDK does not wait inside ``cluster.deploy``, ``secrets.set`` or
``jobs.run`` (it returns the answer of the POST/PUT); its waiting forms are timed beside them:
``Deployment.wait_ready`` and ``jobs.runs.wait``. Reads (pods, runs, deployments) use the SDK.

Steps, in order (every one is timed from the call to the answer; limit 2.0 s; ``unavailable`` anywhere in an
answer is a failure):
  S1  deploy of app ``web`` (busybox httpd, ``health="/health"``, a ``Route``, ``scale=1``), then the route through
      the machine's ingress
  S2  redeploy of ``web`` with ``scale=2``
  S3  ``secrets.set`` (``edge-secret``), and the signing secret of the webhook (``hook-secret``)
  S4  rolling update of ``web`` (an env change), sampled about every 0.3 s: API pods and the machine's containers
  S5  deploy of app ``vol`` with a ``Volume(type="local")``; data written by the pod and read back
  S6  deploy of job ``manual``, deploy of job ``sched`` (``* * * * *``), deploy of webhook ``hook`` (HTTPS
      receiver in the client container, outside the machine)
  S7  manual run of ``manual`` (``jobs.run``), waited to its end
  S8  the scheduled job records a run within 60 s of its time
  S9  the receiver gets a delivery
  S10 ``nca cluster backup`` (and ``GET /v3/backup``): the file and its size
Between the steps and at the end: ``nca machines`` (one row) and ``nca cluster status`` (one voter).
In control mode (a daemon built from two-acks-to-commit.patch) the marker file that switches the 2-acknowledgement
rule on is created after init and before S1; nothing else differs: the same checks are judged.
"""
import base64
import gzip
import http.client
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Job, Route, Secret, Volume, Webhook  # noqa: E402
from nabedra_container_apps._deployment import Deployment  # noqa: E402
from nabedra_container_apps._transport import API_VERSION  # noqa: E402

OUT = Path(sys.argv[1])
MODE = os.environ.get("EDGE001_MODE", "product")
(OUT / "raw").mkdir(parents=True, exist_ok=True)
M1 = "m1"
IP = live.ip_of(M1)
CLIENT = f"{live.PREFIX}-client"
RECV_IP = f"{live.SUBNET}.30"
RECV_PORT = 8443
RECV_FILE = "/tmp/hooks/deliveries.jsonl"
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
LIMIT = 2.0
READY_LIMIT = 120.0
SCHED_LIMIT = 60.0
T0 = time.monotonic()
RESULTS = {"mode": MODE, "checks": [], "answers": [], "snapshots": [], "timeline": [], "notes": {}}
SECRET_VALUES = []  # values that must never reach a file


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def clean_text(text):
    for value in SECRET_VALUES:
        text = text.replace(value, "<redacted>")
    return text


def save():
    (OUT / "results.json").write_text(clean_text(json.dumps(RESULTS, indent=1, sort_keys=True, default=str)))


def check(name, ok, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), **data})
    print("CHECK " + clean_text(json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str)), flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 2), "wall": round(time.time(), 3), "event": name, **data})
    say(f"{name} {clean_text(json.dumps(data, default=str))[:400]}")


def load():
    return open("/proc/loadavg").read().split()[0]


# ------------------------------------------------------------------------------------------------ raw HTTP
class Api:
    def __init__(self):
        self.key = live.api_key()
        self.ctx = ssl.create_default_context(cadata=live.ca_pem())

    def call(self, step, method, path, body=None, timeout=60.0, keep=True, read_limit=300):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json", "X-NCA-API-Version": str(API_VERSION),
                  "X-Request-Id": f"req_{uuid.uuid4().hex}"}
        if method != "GET":
            headers["Idempotency-Key"] = uuid.uuid4().hex
        if data is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        wall = time.time()
        t0 = time.perf_counter()
        status, raw, error = None, b"", None
        conn = http.client.HTTPSConnection(IP, live.ADMIN_PORT, context=self.ctx, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            status, raw = response.status, response.read()
        except Exception as exc:  # noqa: BLE001
            error = repr(exc)
        seconds = time.perf_counter() - t0
        conn.close()
        text = raw.decode("utf-8", "replace") if raw else (error or "")
        if keep:
            RESULTS["answers"].append({"step": step, "call": f"{method} {path}", "status": status, "seconds": round(seconds, 3),
                                       "wall": round(wall, 3), "load": load(), "unavailable": "unavailable" in text.lower(),
                                       "body_head": clean_text(text[:read_limit])})
        return status, text, seconds


def parsed(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------------ the CLI
def cli(step, *args, timeout=60):
    """`nca <args>` in the machine's container: (exit status, stdout, seconds)."""
    t0 = time.perf_counter()
    wall = time.time()
    r = subprocess.run(["docker", "exec", live.container(M1), "nca", *args], capture_output=True, text=True, timeout=timeout)
    seconds = time.perf_counter() - t0
    text = r.stdout + r.stderr
    RESULTS["answers"].append({"step": step, "call": "nca " + " ".join(args), "status": r.returncode, "seconds": round(seconds, 3),
                               "wall": round(wall, 3), "load": load(), "unavailable": "unavailable" in text.lower(),
                               "body_head": clean_text(text[:300])})
    return r.returncode, r.stdout, seconds


def snap(label):
    rc1, out1, s1 = cli(f"snap {label}", "--json", "machines")
    rc2, out2, s2 = cli(f"snap {label}", "--json", "cluster", "status")
    machines, status = parsed(out1), parsed(out2)
    items = (machines or {}).get("items", []) if isinstance(machines, dict) else []
    voters = (status or {}).get("voter_ids", []) if isinstance(status, dict) else []
    row = {"label": label, "wall": round(time.time(), 3), "machine_rows": len(items), "states": [m.get("state") for m in items],
           "roles": [m.get("role") for m in items], "voters": len(voters), "voter_ids": voters,
           "quorum_available": (status or {}).get("quorum_available") if isinstance(status, dict) else None,
           "leader_id": (status or {}).get("leader_id") if isinstance(status, dict) else None,
           "machines_rc": rc1, "status_rc": rc2, "seconds": [round(s1, 3), round(s2, 3)], "load": load()}
    RESULTS["snapshots"].append(row)
    say(f"snapshot {label}: rows={row['machine_rows']} voters={row['voters']} states={row['states']} quorum={row['quorum_available']}")
    return row


# ------------------------------------------------------------------------------------------------ declarations
KIND = {App: "app", Job: "job", Webhook: "webhook"}


def deploy_body(*objs):
    return {"resources": [{"kind": KIND[type(o)], "spec": o.to_dict()} for o in objs],
            "refresh_images": False, "dry_run": False, "adopt": []}


def web(scale, version):
    cmd = f'mkdir -p /www; echo ok > /www/health; echo web-{version} > /www/index.html; exec httpd -f -p 8080 -h /www'
    return App("web", image=IMAGE, port=8080, command=["sh", "-c", cmd], health="/health", scale=scale,
               routes=[Route("edge001.test", https=False)], env={"V": str(version)},
               reserved_cpu=0.1, reserved_memory="32Mi")


def timed_write(step, method, path, body):
    status, text, seconds = api.call(step, method, path, body)
    ok = status is not None and 200 <= status < 300 and "unavailable" not in text.lower() and seconds <= LIMIT
    check(f"{step}: answers 2xx within {LIMIT:g} s, no unavailable", ok, status=status, seconds=round(seconds, 3),
          unavailable="unavailable" in text.lower(), body_head=clean_text(text[:200]))
    return status, parsed(text), seconds


def wait_ready(step, data):
    """The SDK's waiting form: Deployment.wait_ready, timed from the moment the write answered."""
    dep = Deployment._from_wire(data, cluster._transport)
    t0 = time.perf_counter()
    try:
        state = dep.wait_ready(timeout=f"{int(READY_LIMIT)}s").state
        error = None
    except Exception as exc:  # noqa: BLE001
        state, error = "error", repr(exc)
    seconds = time.perf_counter() - t0
    check(f"{step}: ready within {READY_LIMIT:g} s of the answer", state == "ready" and seconds <= READY_LIMIT,
          state=state, seconds=round(seconds, 2), error=error)
    return seconds


def pods_of(app_id, reader=None):
    return [p for p in (reader or cluster).apps.pods(app_id)]


def docker_ps():
    out = live.mx(M1, "docker", "ps", "-a", "--no-trunc", "--format", '{{.ID}} {{.State}} {{.Label "nca.alloc"}}')
    rows = []
    for line in out.splitlines():
        parts = line.split(" ", 2)
        if len(parts) == 3 and parts[2].strip():
            rows.append({"id": parts[0][:12], "state": parts[1], "alloc": parts[2].strip(), "app": parts[2].strip().split("/")[0]})
    return rows


# ------------------------------------------------------------------------------------------------ setup
def make_tls(tmp):
    def run(*args):
        subprocess.run(args, cwd=tmp, capture_output=True, check=True, timeout=60)

    Path(tmp, "server.ext").write_text(
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
        f"extendedKeyUsage=serverAuth\nsubjectAltName=IP:{RECV_IP}\n")
    run("openssl", "req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048", "-subj", "/CN=edge001-ca", "-days", "1",
        "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-keyout", "ca.key", "-out", "ca.pem")
    run("openssl", "req", "-new", "-nodes", "-newkey", "rsa:2048", "-subj", "/CN=edge001-receiver", "-keyout", "srv.key", "-out", "srv.csr")
    run("openssl", "x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-days", "1",
        "-sha256", "-extfile", "server.ext", "-out", "srv.pem")


def start_receiver(tmp, secret):
    """HTTPS receiver in the client container (outside the machine); the machine trusts the throwaway CA."""
    subprocess.run(["docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/hooks /tmp/receiver.py; mkdir -p /tmp/hooks"], check=True)
    for name, dest in (("srv.pem", "/tmp/hooks/srv.pem"), ("srv.key", "/tmp/hooks/srv.key")):
        subprocess.run(["docker", "cp", f"{tmp}/{name}", f"{CLIENT}:{dest}"], check=True, capture_output=True)
    subprocess.run(["docker", "cp", str(HERE / "receiver.py"), f"{CLIENT}:/tmp/receiver.py"], check=True, capture_output=True)
    subprocess.run(["docker", "exec", "-d", "-e", f"WH_SECRET={secret}", CLIENT, "python3", "/tmp/receiver.py", str(RECV_PORT),
                    RECV_FILE, "/tmp/hooks/srv.pem", "/tmp/hooks/srv.key"], check=True)
    for _ in range(30):
        if subprocess.run(["docker", "exec", CLIENT, "test", "-e", RECV_FILE + ".ready"]).returncode == 0:
            break
        time.sleep(1)
    subprocess.run(["docker", "cp", f"{tmp}/ca.pem", f"{live.container(M1)}:/usr/local/share/ca-certificates/edge001-receiver.crt"],
                   check=True, capture_output=True)
    live.mx(M1, "update-ca-certificates")


def deliveries():
    out = subprocess.run(["docker", "exec", CLIENT, "sh", "-c", f"cat {RECV_FILE} 2>/dev/null || true"], capture_output=True, text=True).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


# ------------------------------------------------------------------------------------------------ the run
api = Api()
cluster = Cluster(f"https://{IP}:{live.ADMIN_PORT}", api_key=live.api_key())
reader = Cluster(f"https://{IP}:{live.ADMIN_PORT}", api_key=live.api_key())  # for the sampling thread
note("start", mode=MODE, uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(),
     binary_sha256=subprocess.run(["sha256sum", os.path.expanduser(f"~/nca123/live-{live.PREFIX}/nca")], capture_output=True, text=True).stdout.split()[0])
first = snap("start")
(OUT / "machines-start.txt").write_text(subprocess.run(["docker", "exec", live.container(M1), "nca", "machines"], capture_output=True, text=True).stdout)
(OUT / "cluster-status-start.txt").write_text(subprocess.run(["docker", "exec", live.container(M1), "nca", "cluster", "status"], capture_output=True, text=True).stdout)
check("start: nca machines lists 1 machine, nca cluster status lists 1 voter",
      first["machine_rows"] == 1 and first["voters"] == 1 and first["states"] == ["active"] and first["quorum_available"] is True,
      rows=first["machine_rows"], voters=first["voters"], states=first["states"])
MACHINE_ID = (first["voter_ids"] or ["?"])[0]

hook_secret = secrets.token_hex(24)
edge_secret = secrets.token_hex(24)
SECRET_VALUES.extend([hook_secret, edge_secret])
tmp = tempfile.mkdtemp(prefix="edge001-tls-")
make_tls(tmp)
start_receiver(tmp, hook_secret)
note("receiver_up", url=f"https://{RECV_IP}:{RECV_PORT}/hook")
if MODE == "control":
    live.mx(M1, "sh", "-c", "touch /var/lib/nca/edge001-two-acks")
    note("control_marker_created", path="/var/lib/nca/edge001-two-acks")

ready_seconds = {}
deploy_ok = {}

# S1 ---------------------------------------------------------------------------------------------
status, data, _ = timed_write("S1 deploy web (health, Route, scale 1)", "POST", "/v3/deploy", deploy_body(web(1, 1)))
deploy_ok["web1"] = status == 200 and isinstance(data, dict)
if deploy_ok["web1"]:
    ready_seconds["S1"] = wait_ready("S1", data)
    tries, seen, got = 0, [], None
    t_ing = time.perf_counter()
    while time.perf_counter() - t_ing < 60:
        tries += 1
        try:
            c = http.client.HTTPConnection(IP, 80, timeout=5)
            c.request("GET", "/health", headers={"Host": "edge001.test"})
            r = c.getresponse()
            body = r.read().decode("utf-8", "replace").strip()
            c.close()
            seen.append(r.status)
            if r.status == 200:
                got = body
                break
        except Exception as exc:  # noqa: BLE001
            seen.append(repr(exc)[:60])
        time.sleep(0.5)
    check("S1: the route answers through the machine's ingress (GET /health, Host edge001.test -> 200 'ok')", got == "ok",
          seconds_after_ready=round(time.perf_counter() - t_ing, 2), attempts=tries, statuses=seen[:6], body=got)
    pods = pods_of("web")
    check("S1: the pod runs on the one machine and is ready", len(pods) == 1 and pods[0].ready and pods[0].machine_id == MACHINE_ID,
          pods=[(p.id, p.state, p.ready, p.machine_id) for p in pods], machine=MACHINE_ID)
snap("after S1")

# S2 ---------------------------------------------------------------------------------------------
status, data, _ = timed_write("S2 redeploy web with scale 2", "POST", "/v3/deploy", deploy_body(web(2, 1)))
if status == 200 and isinstance(data, dict):
    ready_seconds["S2"] = wait_ready("S2", data)
    pods = [p for p in pods_of("web") if p.state == "ready"]
    check("S2: 2 pods ready on the one machine", len(pods) == 2 and {p.machine_id for p in pods} == {MACHINE_ID},
          pods=[(p.id, p.state, p.machine_id) for p in pods])
snap("after S2")

# S3 ---------------------------------------------------------------------------------------------
timed_write("S3 secrets.set edge-secret", "PUT", "/v3/secrets/edge-secret", {"value": edge_secret})
timed_write("S3 secrets.set hook-secret (the webhook's signing key)", "PUT", "/v3/secrets/hook-secret", {"value": hook_secret})
st, text, _ = api.call("S3 read back", "GET", "/v3/secrets/edge-secret")
check("S3: the secret is listed with metadata only", st == 200 and edge_secret not in text, status=st, body_head=clean_text(text[:160]))
snap("after S3")

# S4 ---------------------------------------------------------------------------------------------
samples, stop_sampling = [], threading.Event()


def sampler():
    while not stop_sampling.is_set():
        t = time.time()
        row = {"t": t}
        try:
            row["api"] = [(p.id, p.generation, p.state, p.ready) for p in pods_of("web", reader)]
        except Exception as exc:  # noqa: BLE001
            row["api_error"] = repr(exc)[:120]
        try:
            row["docker"] = [(c["id"], c["state"]) for c in docker_ps() if c["app"] == "web"]
        except Exception as exc:  # noqa: BLE001
            row["docker_error"] = repr(exc)[:120]
        row["t_end"] = time.time()
        samples.append(row)
        stop_sampling.wait(0.15)


sampler_thread = threading.Thread(target=sampler, daemon=True)
sampler_thread.start()
time.sleep(1.5)  # a baseline before the update
t_update = time.time()
status, data, _ = timed_write("S4 rolling update of web (env V=2)", "POST", "/v3/deploy", deploy_body(web(2, 2)))
if status == 200 and isinstance(data, dict):
    ready_seconds["S4"] = wait_ready("S4", data)
time.sleep(3)
stop_sampling.set()
sampler_thread.join()
dead = {"stopped", "failed"}
base = [s for s in samples if s["t"] >= t_update]
api_counts = [sum(1 for p in s.get("api", []) if p[2] not in dead) for s in base if "api" in s]
api_counts_nodrain = [sum(1 for p in s.get("api", []) if p[2] not in dead | {"draining"}) for s in base if "api" in s]
docker_counts = [sum(1 for c in s.get("docker", []) if c[1] == "running") for s in base if "docker" in s]
gaps = [b["t"] - a["t"] for a, b in zip(samples, samples[1:])]
generations = sorted({p[1] for s in base for p in s.get("api", [])})
errors = [s.get("api_error") or s.get("docker_error") for s in samples if "api_error" in s or "docker_error" in s]
RESULTS["notes"]["S4"] = {"samples": len(samples), "samples_after_update": len(base), "max_gap_s": round(max(gaps), 3) if gaps else None,
                          "median_gap_s": round(sorted(gaps)[len(gaps) // 2], 3) if gaps else None,
                          "max_api_live_pods": max(api_counts, default=None), "max_api_live_not_draining": max(api_counts_nodrain, default=None),
                          "max_running_containers": max(docker_counts, default=None), "generations_seen": generations,
                          "sample_errors": errors[:5], "update_started_wall": round(t_update, 3)}
(OUT / "raw" / "S4-samples.json.gz").write_bytes(gzip.compress(json.dumps(samples).encode()))
n = RESULTS["notes"]["S4"]
if "S4" in ready_seconds:
    check("S4: at most one surge pod (live API pods <= scale 2 + 1 in every sample, draining ones counted)",
          n["max_api_live_pods"] is not None and n["max_api_live_pods"] <= 3, max_live=n["max_api_live_pods"],
          max_not_draining=n["max_api_live_not_draining"], max_running_containers=n["max_running_containers"])
    check("S4: the roll was observed (two generations, sampled at least once a second, a surge pod seen)",
          len(generations) >= 2 and n["max_gap_s"] is not None and n["max_gap_s"] <= 1.0 and n["max_api_live_pods"] >= 3,
          generations=generations, max_gap_s=n["max_gap_s"], samples=len(base), max_live=n["max_api_live_pods"])
    pods = [p for p in pods_of("web") if p.state not in dead]
    check("S4: afterwards 2 pods, ready, of the new generation, on the one machine",
          len(pods) == 2 and all(p.ready for p in pods) and len({p.generation for p in pods}) == 1 and {p.machine_id for p in pods} == {MACHINE_ID},
          pods=[(p.id, p.generation, p.state, p.machine_id) for p in pods])
snap("after S4")

# S5 ---------------------------------------------------------------------------------------------
token = f"edge001-{secrets.token_hex(8)}"
vol = App("vol", image=IMAGE, port=None, command=["sh", "-c", 'echo "$TOKEN" > /data/note.txt && sync && echo "read:$(cat /data/note.txt)"; exec sleep 3600'],
          env={"TOKEN": token}, volumes={"/data": Volume("data", type="local", size="64Mi")}, reserved_cpu=0.1, reserved_memory="32Mi")
status, data, _ = timed_write("S5 deploy vol (local volume)", "POST", "/v3/deploy", deploy_body(vol))
if status == 200 and isinstance(data, dict):
    ready_seconds["S5"] = wait_ready("S5", data)
    row = next((c for c in docker_ps() if c["app"] == "vol" and c["state"] == "running"), None)
    read = logs = None
    if row:
        read = live.mx(M1, "docker", "exec", row["id"], "cat", "/data/note.txt", check=False).strip()
        logs = live.mx(M1, "docker", "logs", row["id"], check=False).strip()
        mounts = live.mx(M1, "docker", "inspect", "--format", "{{json .Mounts}}", row["id"], check=False).strip()
        RESULTS["notes"]["S5_mounts"] = parsed(mounts)
    check("S5: data written by the pod to its local volume is read back (docker exec cat and the pod's own read)",
          read == token and f"read:{token}" in (logs or ""), read_back=read, log_has_read=f"read:{token}" in (logs or ""))
    vols = api.call("S5 volumes", "GET", "/v3/volumes")
    RESULTS["notes"]["S5_volumes"] = clean_text(vols[1][:600])
snap("after S5")

# S6 ---------------------------------------------------------------------------------------------
manual = Job("manual", image=IMAGE, command=["sh", "-c", "echo manual-run-ok"], reserved_cpu=0.1, reserved_memory="32Mi")
sched = Job("sched", image=IMAGE, command=["sh", "-c", "echo scheduled-run-ok"], schedule="* * * * *", reserved_cpu=0.1, reserved_memory="32Mi")
hook = Webhook("hook", url=f"https://{RECV_IP}:{RECV_PORT}/hook", events=["run.*", "app.*"], secret=Secret("hook-secret"))
s, _, _ = timed_write("S6 deploy job manual", "POST", "/v3/deploy", deploy_body(manual))
deploy_ok["manual"] = s == 200
t_sched_commit = time.time()
s, _, _ = timed_write("S6 deploy job sched (* * * * *)", "POST", "/v3/deploy", deploy_body(sched))
deploy_ok["sched"] = s == 200
s, _, _ = timed_write("S6 deploy webhook hook", "POST", "/v3/deploy", deploy_body(hook))
deploy_ok["hook"] = s == 200
snap("after S6")

runs_seen = {}
stop_runs = threading.Event()


def watch_runs():
    while not stop_runs.is_set():
        try:
            st, text, _ = api.call("poll runs", "GET", "/v3/runs?job_id=sched", keep=False)
            body = parsed(text)
            items = body.get("items", []) if isinstance(body, dict) else (body if isinstance(body, list) else [])
            for item in items:
                if item.get("id") not in runs_seen:
                    runs_seen[item["id"]] = {"first_seen_wall": time.time(), "run": item}
                else:
                    runs_seen[item["id"]]["run"] = item
        except Exception:  # noqa: BLE001
            pass
        stop_runs.wait(1.0)


watcher = threading.Thread(target=watch_runs, daemon=True)
watcher.start()

# S7 ---------------------------------------------------------------------------------------------
if deploy_ok["manual"]:
    status, run, _ = timed_write("S7 jobs.run manual (POST /v3/jobs/manual/runs)", "POST", "/v3/jobs/manual/runs", {})
    if status in (200, 201, 202) and isinstance(run, dict) and run.get("id"):
        t0 = time.perf_counter()
        try:
            final = cluster.jobs.runs.wait(run["id"], timeout="120s")
            state, err = final.state, None
        except Exception as exc:  # noqa: BLE001
            state, err = "error", repr(exc)
        seconds = time.perf_counter() - t0
        check("S7: the manual run ends succeeded", state == "succeeded", state=state, seconds=round(seconds, 2), error=err,
              run_id=run["id"])
        try:
            logs = "".join(line.message for line in cluster.jobs.runs.logs(run["id"]))
        except Exception as exc:  # noqa: BLE001
            logs = repr(exc)
        check("S7: the run's log holds its output", "manual-run-ok" in logs, log=logs[:80])
        RESULTS["notes"]["S7_attempts"] = clean_text(json.dumps(final.attempts, default=str)[:600])
snap("after S7")

# S9 first (the receiver) ------------------------------------------------------------------------
t_hook = time.time()
rows = []
while time.time() - t_hook < 60:
    rows = deliveries()
    if rows:
        break
    time.sleep(1)
decoded = []
for r in rows:
    try:
        body = json.loads(base64.b64decode(r["body_b64"]))
    except ValueError:
        body = None
    events = body if isinstance(body, list) else [body]
    decoded.append({"source": r["client_ip"], "path": r["path"], "signature_ok": r["signature"]["ok"], "event_types": [e.get("type") for e in events if isinstance(e, dict)],
                    "event_ids": [e.get("id") or e.get("seq") for e in events if isinstance(e, dict)],
                    "delivery_id": dict((k.lower(), v) for k, v in r["headers"]).get("x-nca-delivery-id"), "received_ns": r["received_at_ns"]})
RESULTS["notes"]["S9"] = {"deliveries": len(rows), "first_after_s": round(time.time() - t_hook, 2), "rows": decoded[:12]}
check("S9: the receiver outside the machine gets a signed delivery from the machine", len(rows) >= 1 and all(d["signature_ok"] for d in decoded)
      and all(d["source"] == IP for d in decoded), deliveries=len(rows), sources=sorted({d["source"] for d in decoded}),
      signed=[d["signature_ok"] for d in decoded][:6], types=sorted({t for d in decoded for t in d["event_types"]}))

# S8 ---------------------------------------------------------------------------------------------
deadline = t_sched_commit + 200
while time.time() < deadline and not any(v["run"].get("trigger") not in (None, "manual") for v in runs_seen.values()):
    time.sleep(2)
# let the first scheduled run finish
time.sleep(8)
scheduled = [v for v in runs_seen.values() if v["run"].get("scheduled_at")]
RESULTS["notes"]["S8"] = {"deploy_committed_wall": round(t_sched_commit, 3), "runs": [{"id": k, "trigger": v["run"].get("trigger"), "scheduled_at": v["run"].get("scheduled_at"),
                                                                                  "created_at": v["run"].get("created_at"), "state": v["run"].get("state"),
                                                                                  "first_seen_wall": round(v["first_seen_wall"], 3)} for k, v in runs_seen.items()]}


def epoch(value):
    """Run times are integer milliseconds since the epoch on the wire; an ISO text is read too."""
    if isinstance(value, (int, float)):
        return value / 1000
    from datetime import datetime
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


if scheduled:
    first_run = min(scheduled, key=lambda v: epoch(v["run"]["scheduled_at"]))
    occ = epoch(first_run["run"]["scheduled_at"])
    created = epoch(first_run["run"]["created_at"])
    seen_after = first_run["first_seen_wall"] - occ
    check(f"S8: the scheduled job records a run within {SCHED_LIMIT:g} s of its time (created_at and first seen)",
          0 <= created - occ <= SCHED_LIMIT and seen_after <= SCHED_LIMIT, scheduled_at=first_run["run"]["scheduled_at"],
          created_at=first_run["run"]["created_at"], created_after_s=round(created - occ, 2), first_seen_after_s=round(seen_after, 2),
          state=first_run["run"].get("state"), trigger=first_run["run"].get("trigger"))
else:
    check(f"S8: the scheduled job records a run within {SCHED_LIMIT:g} s of its time", False, runs=len(runs_seen),
          waited_s=round(time.time() - t_sched_commit, 1))
stop_runs.set()
snap("after S8, S9")

# S10 --------------------------------------------------------------------------------------------
backup_path = "/root/edge001-backup.bin"
rc, out, seconds = cli("S10 nca cluster backup", "cluster", "backup", "--out", backup_path)
size = live.mx(M1, "sh", "-c", f"stat -c %s {backup_path} 2>/dev/null || echo 0", check=False).strip()
tail = live.mx(M1, "sh", "-c", f"tail -c 64 {backup_path} 2>/dev/null | head -c 16 | od -An -c | tr -d ' \\n'", check=False)
check(f"S10: nca cluster backup exits 0 within {LIMIT:g} s and writes a file", rc == 0 and seconds <= LIMIT and int(size or 0) > 64
      and "unavailable" not in out.lower(), exit=rc, seconds=round(seconds, 3), size_bytes=int(size or 0), trailer_magic=tail[:40], stdout=clean_text(out[:160]))
t0 = time.perf_counter()
conn = http.client.HTTPSConnection(IP, live.ADMIN_PORT, context=api.ctx, timeout=60)
conn.request("GET", "/v3/backup", headers={"Authorization": f"Bearer {api.key}", "X-NCA-API-Version": str(API_VERSION)})
resp = conn.getresponse()
blob = resp.read()
http_seconds = time.perf_counter() - t0
conn.close()
RESULTS["answers"].append({"step": "S10 GET /v3/backup", "call": "GET /v3/backup", "status": resp.status, "seconds": round(http_seconds, 3),
                           "wall": round(time.time(), 3), "load": load(), "unavailable": False, "body_head": f"{len(blob)} bytes"})
check(f"S10: GET /v3/backup answers 200 within {LIMIT:g} s with a file", resp.status == 200 and http_seconds <= LIMIT and len(blob) > 64,
      status=resp.status, seconds=round(http_seconds, 3), size_bytes=len(blob))
del blob
live.mx(M1, "rm", "-f", backup_path, check=False)
snap("after S10")

# the end ----------------------------------------------------------------------------------------
final_pods = {}
for app_id in ("web", "vol"):
    try:
        final_pods[app_id] = [(p.id, p.state, p.ready, p.machine_id) for p in pods_of(app_id) if p.state not in dead]
    except Exception as exc:  # noqa: BLE001
        final_pods[app_id] = repr(exc)
ok_pods = all(isinstance(v, list) and v and all(x[2] and x[3] == MACHINE_ID for x in v) for v in final_pods.values())
check("end: every pod of every app is ready on the one machine", ok_pods, pods=final_pods)
check(f"every deploy reached ready within {READY_LIMIT:g} s of its answer (ready_seconds)", len(ready_seconds) >= 4 and all(v <= READY_LIMIT for v in ready_seconds.values()),
      ready_seconds={k: round(v, 2) for k, v in ready_seconds.items()})
last = snap("end")
all_snaps = RESULTS["snapshots"]
check("nca machines lists 1 machine and nca cluster status lists 1 voter at every one of the snapshots",
      all(s["machine_rows"] == 1 and s["voters"] == 1 and s["quorum_available"] is True and s["machines_rc"] == 0 and s["status_rc"] == 0 for s in all_snaps),
      snapshots=len(all_snaps), rows=[s["machine_rows"] for s in all_snaps], voters=[s["voters"] for s in all_snaps])
(OUT / "machines-end.txt").write_text(subprocess.run(["docker", "exec", live.container(M1), "nca", "machines"], capture_output=True, text=True).stdout)
(OUT / "cluster-status-end.txt").write_text(subprocess.run(["docker", "exec", live.container(M1), "nca", "cluster", "status"], capture_output=True, text=True).stdout)

# unavailable and waiting ------------------------------------------------------------------------
slow = [(a["step"], a["call"], a["seconds"]) for a in RESULTS["answers"] if a["seconds"] > LIMIT]
unavail = [(a["step"], a["call"], a["status"]) for a in RESULTS["answers"] if a["unavailable"] or a["status"] == 503]
check("no answer of any command (HTTP or CLI) contains `unavailable` or is a 503", not unavail, answers=len(RESULTS["answers"]), found=unavail[:6])
check(f"no command (HTTP or CLI, every recorded answer) took more than {LIMIT:g} s to answer", not slow, answers=len(RESULTS["answers"]),
      slowest=sorted(((a["seconds"], a["step"]) for a in RESULTS["answers"]), reverse=True)[:5], slow=slow[:6])
journal = live.mx(M1, "journalctl", "-u", "nca", "--no-pager", "-o", "short-iso", check=False)
lines = journal.splitlines()
hits = [l for l in lines if "unavailable" in l.lower()]
leaked = [v for v in SECRET_VALUES if v in journal]
RESULTS["notes"]["journal"] = {"lines": len(lines), "unavailable_lines": len(hits), "secret_values_in_journal": len(leaked)}
if not leaked:
    (OUT / "raw" / "journal.log.gz").write_bytes(gzip.compress(journal.encode()))
(OUT / "raw" / "journal-unavailable.txt").write_text(clean_text("\n".join(hits)))
check("the daemon's journal has no line with `unavailable`", not hits, journal_lines=len(lines), hits=len(hits), first=[clean_text(h[:200]) for h in hits[:3]])
RESULTS["notes"]["load_end"] = load()
note("done", checks=len(RESULTS["checks"]), failed=[c["check"] for c in RESULTS["checks"] if not c["ok"]])
save()
subprocess.run(["rm", "-rf", tmp])
cluster.close()
reader.close()
failed = [c for c in RESULTS["checks"] if not c["ok"]]
print(f"SUMMARY mode={MODE} checks={len(RESULTS['checks'])} failed={len(failed)}")
sys.exit(1 if failed else 0)
