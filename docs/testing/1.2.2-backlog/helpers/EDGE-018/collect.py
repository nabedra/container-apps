#!/usr/bin/env python3
"""EDGE-018 on a live cluster, collection step: zero pods and back.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh). It deploys

* ``db``: 2 replicas of a busybox httpd with a ``local`` volume at ``/data``, a route
  (``edge018.test``, plain HTTP) and a marker file per slot (written by the process on its first start),
* ``cl``: the calling app, ``connects_to=("db",)``, a process that only sleeps,

then redeploys ``db`` alone with ``scale=0``, then again with ``scale=2``, then deploys a fresh app ``fz``
with ``scale=0``. At every stage it records what the criteria name: the containers on every machine,
``apps.pods``, ``apps.status``, the volumes and their machines, ``nca cluster resources``, the
``<app>.internal`` answers from inside the calling app's pod, what the route answers from each ingress
machine, and the calling app's traffic to each slot. Nothing is judged here; ``analyze.py`` reads raw.json.

Control: ``EDGE018_CONTROL=scale1`` makes every "scale=0" of the run a ``scale=1`` (one fact deliberately
wrong, same code and same analysis otherwise).

Usage: collect.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
The admin key is read by live.py and never printed.
"""
import concurrent.futures
import dataclasses
import datetime
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route, Volume  # noqa: E402

OUT = sys.argv[1]
CONTROL = os.environ.get("EDGE018_CONTROL", "")
ZERO = 1 if CONTROL == "scale1" else 0  # what "scale=0" is deployed as (1 only in the control)
MACHINES = ["m1", "m2", "m3", "m4"]
INGRESS = ["m1", "m2"]
REGISTRY = f"{live.SUBNET}.29:5000"
IMG = f"{REGISTRY}/live/busybox:stable"
DB, CL, FZ = "db", "cl", "fz"
DB_DOMAIN, FZ_DOMAIN = "edge018.test", "fresh.edge018.test"
RAW = {"control": CONTROL or None, "events": [], "stages": {}, "poll": []}
T0 = time.monotonic()


def machine_id(m):
    return f"{int(m[1:]):016d}"


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def jdefault(value):
    if isinstance(value, (datetime.datetime, datetime.date)):
        return value.isoformat()
    return str(value)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=jdefault)


def event(name, **data):
    RAW["events"].append({"t": round(time.monotonic() - T0, 1), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:400]}")


def asd(obj):
    return dataclasses.asdict(obj)


# ── declarations ────────────────────────────────────────────────────────────────────────────────
# The marker is written by the process on its first start only ("[ -f ] ||"), so a volume that came back
# empty would get a new marker (new timestamp), and a slot that got another slot's volume would show the
# other slot's number. /data/boots gets one line per start of a process on that volume.
DB_CMD = ('mkdir -p /data; [ -f /data/marker ] || echo "marker-slot-${NCA_SLOT}-$(head -c 8 /dev/urandom | od -An -tx1 | tr -d " \\n")" > /data/marker; '
          'echo "start $(date +%s) slot ${NCA_SLOT}" >> /data/boots; exec httpd -f -p 8080 -h /data')


def db(scale):
    return App(DB, image=IMG, port=8080, health="/marker", scale=scale, command=["sh", "-c", DB_CMD],
               volumes={"/data": Volume("data", type="local", size="64Mi")},
               routes=[Route(DB_DOMAIN, https=False)], reserved_cpu=0.1, reserved_memory="32Mi")


def caller():
    return App(CL, image=IMG, port=None, command=["sleep", "3600"], connects_to=(DB,), reserved_cpu=0.1,
               reserved_memory="32Mi", stop_timeout="1s")


def fresh(scale):
    return App(FZ, image=IMG, port=8080, health="/", scale=scale,
               command=["sh", "-c", "echo up > /tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
               routes=[Route(FZ_DOMAIN, https=False)], reserved_cpu=0.1, reserved_memory="32Mi")


# ── observation helpers ────────────────────────────────────────────────────────────────────────
def mx(m, *cmd, check=False, timeout=60):
    try:
        r = subprocess.run(["docker", "exec", live.container(m), *cmd], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    return r.returncode, r.stdout, r.stderr


def inner(m, *cmd, timeout=60):
    """A command in the machine's inner Docker: (rc, stdout, stderr)."""
    return mx(m, "docker", *cmd, timeout=timeout)


def alloc_containers(m):
    """Every container (any state) on the machine that carries an ``nca.alloc`` label."""
    rc, out, err = inner(m, "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                         '{{.ID}}\t{{.State}}\t{{.Label "nca.alloc"}}\t{{.Status}}')
    rows = []
    for line in out.splitlines():
        cid, state, alloc, status = (line.split("\t") + ["", "", "", ""])[:4]
        rows.append({"machine": m, "id": cid, "state": state, "alloc": alloc, "app": alloc.split("/")[0], "status": status})
    return {"rc": rc, "rows": rows, "err": err.strip()}


def all_containers(only=None):
    with concurrent.futures.ThreadPoolExecutor(4) as ex:
        res = list(ex.map(alloc_containers, MACHINES))
    rows = [r for x in res for r in x["rows"]]
    errs = [x["err"] for x in res if x["rc"]]
    return {"rows": [r for r in rows if only is None or r["app"] == only], "errors": errs}


def inspect(m, cid):
    rc, out, err = inner(m, "inspect", cid)
    if rc:
        return None
    c = json.loads(out)[0]
    return {"id": c["Id"], "state": c["State"]["Status"], "started_at": c["State"]["StartedAt"],
            "restart_count": c["RestartCount"], "labels": c["Config"].get("Labels") or {},
            "mounts": [{"type": x["Type"], "destination": x["Destination"], "source": x.get("Source"),
                        "name": x.get("Name")} for x in c["Mounts"]]}


def cat(m, cid, path):
    rc, out, err = inner(m, "exec", cid, "cat", path)
    return {"rc": rc, "text": out, "err": err.strip()}


def parse_lookup(text):
    """Addresses an answer names. Busybox prints, after the resolver's own ``Server``/``Address`` lines and
    a blank line, ``Name:`` and ``Address:`` lines for the answer; a refusal prints no ``Name:``."""
    addrs = []
    answer = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Name:"):
            answer = True
        elif answer and line.startswith("Address"):
            addrs.append(line.split(":", 1)[1].strip())
    return sorted(set(a for a in addrs if a))


def lookup(m, cid, name, kind="A"):
    rc, out, err = inner(m, "exec", cid, "nslookup", f"-type={kind}", name)
    return {"name": name, "type": kind, "rc": rc, "stdout": out.strip(), "stderr": err.strip(), "addresses": parse_lookup(out)}


def route(domain, ingress, path="/"):
    """What the ingress machine's proxy answers for the domain, asked from that machine itself."""
    rc, out, err = mx(ingress, "curl", "-sS", "-m", "8", "-i", "-H", f"Host: {domain}", f"http://{live.ip_of(ingress)}{path}")
    head, _, body = out.partition("\r\n\r\n")
    lines = head.splitlines()
    status = int(lines[0].split()[1]) if lines and lines[0].startswith("HTTP/") else None
    headers = {l.split(":", 1)[0].lower(): l.split(":", 1)[1].strip() for l in lines[1:] if ":" in l}
    return {"ingress": ingress, "rc": rc, "status": status, "retry_after": headers.get("retry-after"),
            "body": body.strip()[:200], "raw": out[:400], "stderr": err.strip()}


def fetch(m, cid, url):
    """The calling app's wget of a URL, from inside its pod."""
    rc, out, err = inner(m, "exec", cid, "wget", "-q", "-T", "5", "-O", "-", url)
    return {"url": url, "rc": rc, "text": out.strip(), "err": err.strip()[:200]}


def resources():
    sdk = asd(CLUSTER.resources())
    cli = live.cli("m1", "cluster", "resources")
    return {"sdk": sdk, "cli": cli}


def pods(app_id):
    return [asd(p) for p in CLUSTER.apps.pods(app_id)]


def app_status(app_id):
    return asd(CLUSTER.apps.status(app_id))


def vols(app_id):
    return [asd(v) for v in CLUSTER.volumes.list(app_id=app_id)]


def caller_ref():
    """Machine and container of the calling app's single pod."""
    rows = all_containers(CL)["rows"]
    assert len(rows) == 1, rows
    return rows[0]["machine"], rows[0]["id"]


def snapshot(label, with_markers=True):
    """Everything the criteria look at, taken at one moment."""
    t = time.monotonic() - T0
    snap = {"label": label, "t": round(t, 1), "loadavg": open("/proc/loadavg").read().strip()}
    snap["containers_db"] = all_containers(DB)
    snap["containers_all"] = all_containers()
    snap["pods"] = pods(DB)
    snap["status"] = app_status(DB)
    snap["volumes"] = vols(DB)
    snap["resources"] = resources()
    cm, cc = caller_ref()
    snap["caller"] = {"machine": cm, "container": inspect(cm, cc), "pods": pods(CL), "status": app_status(CL),
                      "spec": CLUSTER.apps.get(CL).to_dict(), "version": CLUSTER.apps.get(CL).version,
                      "sources_of_db": [asd(s) for s in CLUSTER.apps.sources(DB)]}
    snap["dns"] = [lookup(cm, cc, n, k) for n in (f"{DB}.internal", f"0.{DB}.internal", f"1.{DB}.internal") for k in ("A", "AAAA")]
    snap["route"] = [route(DB_DOMAIN, i, "/marker") for i in INGRESS]
    snap["traffic"] = [fetch(cm, cc, f"http://{n}:8080/marker") for n in (f"0.{DB}.internal", f"1.{DB}.internal", f"{DB}.internal")]
    snap["traffic_other_slot_path"] = fetch(cm, cc, f"http://0.{DB}.internal:8080/boots")
    if with_markers:
        snap["slots"] = {}
        for r in snap["containers_db"]["rows"]:
            ins = inspect(r["machine"], r["id"])
            snap["slots"][r["alloc"]] = {"machine": r["machine"], "container": ins,
                                         "marker": cat(r["machine"], r["id"], "/data/marker"),
                                         "boots": cat(r["machine"], r["id"], "/data/boots"),
                                         "env_slot": inner(r["machine"], "exec", r["id"], "sh", "-c", "echo $NCA_SLOT")[1].strip()}
    RAW["stages"][label] = snap
    save()
    return snap


def poll_until_gone(label, t_req, limit=120):
    """Poll every ~2 s after a scale-down: db containers on every machine (any state), the pods and the
    allocation in the control plane, DNS from the calling pod, the route from one ingress machine."""
    cm, cc = caller_ref()
    series = []
    gone_at = None
    extra = 0
    while time.monotonic() - t_req < limit:
        s = time.monotonic() - t_req
        cont = all_containers(DB)
        row = {"since_request_s": round(s, 1), "containers": [(r["machine"], r["id"][:12], r["state"], r["alloc"]) for r in cont["rows"]],
               "container_errors": cont["errors"], "pods": [(p["id"], p["state"], p["ready"], p["addresses"]) for p in pods(DB)],
               "allocated": asd(CLUSTER.resources().allocated),
               "dns_a": lookup(cm, cc, f"{DB}.internal")["addresses"], "route": route(DB_DOMAIN, "m2", "/marker")["status"]}
        series.append(row)
        if not cont["rows"] and not cont["errors"] and gone_at is None:
            gone_at = s
        if gone_at is not None:
            extra += 1
            if extra >= 4:
                break
        time.sleep(1)
    RAW["poll"].append({"label": label, "series": series, "gone_at_s": gone_at})
    save()
    return gone_at


def main():
    global CLUSTER
    os.makedirs(OUT, exist_ok=True)
    CLUSTER = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    RAW["meta"] = {"prefix": live.PREFIX, "image": IMG, "control": CONTROL or None, "zero_is": ZERO,
                   "nca_bin": os.environ.get("NCA_BIN", ""), "loadavg_start": open("/proc/loadavg").read().strip()}

    # 1. deploy db x2 with its volume and route, and the calling app; precondition
    d = CLUSTER.deploy(db(2), caller())
    d.wait_ready(timeout="240s")
    event("deployed db x2 and cl")
    live.wait_until("db: 2 pods ready", lambda: sum(1 for p in CLUSTER.apps.pods(DB) if p.ready and p.state == "ready") == 2, 120, every=2)
    time.sleep(10)
    before = snapshot("before")
    event("before", pods=[(p["slot"], p["machine_id"], p["state"]) for p in before["pods"]],
          allocated=before["resources"]["sdk"]["allocated"])

    # 2. redeploy db with scale 0 (only db: the calling app is not redeployed)
    t_req = time.monotonic()
    CLUSTER.deploy(db(ZERO))
    t_ret = time.monotonic() - t_req
    event("deploy db scale=%d returned" % ZERO, after_s=round(t_ret, 2))
    RAW["scale_down"] = {"request_t0": t_req - T0, "deploy_returned_after_s": round(t_ret, 2), "zero_is": ZERO}
    gone_at = poll_until_gone("scale_down", t_req)
    event("containers gone" if gone_at is not None else "containers NOT gone", after_s=gone_at)
    time.sleep(10)
    zero = snapshot("zero")
    event("zero", pods=len(zero["pods"]), allocated=zero["resources"]["sdk"]["allocated"])

    # 3. redeploy db with scale 2
    t2 = time.monotonic()
    d = CLUSTER.deploy(db(2))
    try:
        d.wait_ready(timeout="240s")
        ready_state = "ready"
    except Exception as exc:  # recorded, judged by analyze.py through the snapshot
        ready_state = f"{type(exc).__name__}: {exc}"
    RAW["scale_up"] = {"deploy_to_ready_s": round(time.monotonic() - t2, 1), "wait_ready": ready_state}
    live.wait_until("db: 2 pods ready", lambda: sum(1 for p in CLUSTER.apps.pods(DB) if p.ready and p.state == "ready") == 2, 120, every=2)
    time.sleep(10)
    back = snapshot("back")
    event("back", pods=[(p["slot"], p["machine_id"], p["state"]) for p in back["pods"]],
          allocated=back["resources"]["sdk"]["allocated"])

    # 4. a fresh app declared with scale 0
    t3 = time.monotonic()
    d = CLUSTER.deploy(fresh(ZERO))
    try:
        d.wait_ready(timeout="60s")
        fz_wait = "ready"
    except Exception as exc:
        fz_wait = f"{type(exc).__name__}: {exc}"
    time.sleep(10)
    cm, cc = caller_ref()
    RAW["fresh"] = {"wait_ready": fz_wait, "deploy_to_return_s": round(time.monotonic() - t3, 1),
                    "status": app_status(FZ), "pods": pods(FZ), "app": CLUSTER.apps.get(FZ).to_dict(),
                    "containers": all_containers(FZ), "resources": resources(),
                    "dns": [lookup(cm, cc, f"{FZ}.internal", k) for k in ("A", "AAAA")],
                    "route": [route(FZ_DOMAIN, i) for i in INGRESS],
                    "volumes": vols(FZ)}
    RAW["meta"]["loadavg_end"] = open("/proc/loadavg").read().strip()
    save()
    event("fresh", status=RAW["fresh"]["status"]["desired_pods"], pods=len(RAW["fresh"]["pods"]), wait=fz_wait)


if __name__ == "__main__":
    main()
