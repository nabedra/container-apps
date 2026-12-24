#!/usr/bin/env python3
"""COR-047, for the note only (no sentence of the record): the first deploy of an arm64-only image whose registry cannot
answer the daemon's platform lookup. The product documents this as falling back to the behaviour before the lookup.

A fresh cluster of four amd64 machines. A new image (repository ``live/c47slow``, single OCI manifest, arm64) is in the
fixture registry; ``slowproxy.py`` stands before it at ``<subnet>.28:5000``, serves Docker and never answers the
daemon's manifest request. The machines' Docker gets that address as an insecure registry (config reload only). Then
one app of that image is deployed with 2 pods, watched 45 s, scaled to 4, watched 20 s. What happens is reported; the
script fails only when the harness does not do what it says (the lookup was not held).

Usage: slow.py OUT_DIR   (PYTHONPATH, LIVE_PREFIX, LIVE_SUBNET_PREFIX as for check.py; cluster up)
"""
import gzip
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.abspath(sys.argv[1])
os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)
os.environ["COR047_REPO"] = "live/c47slow"
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import images  # noqa: E402
import live  # noqa: E402

port = images.sh("docker", "port", f"{live.PREFIX}-registry", "5000/tcp").split()[0]
base = f"http://{port}"
layers, config = images.build(port)
raw = images.write_image(base, "arm", layers, images.arm_config(config, "slow"), images.OCI)
digest = images.digest_of(raw)
info = {"repository": "live/c47slow", "arm_manifest": digest, "arms2_manifest": digest, "read_back": images.read_back(base, "arm")}
with open(os.path.join(OUT, "images.json"), "w") as f:
    json.dump(info, f, indent=1)

sys.argv = ["check.py", OUT, os.path.join(OUT, "images.json")]
import check  # noqa: E402
from nabedra_container_apps import App  # noqa: E402

check.KEY = live.api_key()
proxy = f"{live.PREFIX}-slowreg"
address = f"{live.SUBNET}.28:5000"
image = f"{address}/live/c47slow:arm"
result = {"image": image, "digest": digest, "platforms": info["read_back"]["platforms"],
          "content_type": info["read_back"]["content_type"]}


def docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=True).stdout


docker("create", "--name", proxy, "--network", f"{live.PREFIX}-net", "--ip", f"{live.SUBNET}.28",
       "python:3.11-slim-bookworm", "python3", "-u", "/slowproxy.py", f"{live.SUBNET}.29:5000")
try:
    docker("cp", os.path.join(HERE, "slowproxy.py"), f"{proxy}:/slowproxy.py")
    docker("start", proxy)
    for m in check.MACHINES:
        conf = json.loads(live.mx(m, "cat", "/etc/docker/daemon.json"))
        conf["insecure-registries"] = sorted(set(conf.get("insecure-registries", []) + [address]))
        live.mx(m, "sh", "-c", "cat > /etc/docker/daemon.json", input=json.dumps(conf))
        live.mx(m, "systemctl", "reload", "docker")
        live.wait_until(f"{m} lists the registry", lambda: address in live.mx(m, "docker", "info"), 60, every=1)
    head = check.events_after(0)
    cursor = head[-1]["id"] if head else 0
    check.start_samplers()
    time.sleep(3)
    poller = check.Poller("slow", every=0.5)
    poller.start()

    def declare(scale):
        return App("slow", image=image, port=None, command=["sh", "-c", check.LOOP], reserved_cpu=0.1,
                   reserved_memory="32Mi", scale=scale)

    c = check.client("m1")
    calls = []
    for scale, watch in ((2, 45), (4, 20)):
        t = time.time()
        try:
            answer = c.deploy(declare(scale)).id
        except Exception as e:  # noqa: BLE001
            answer = f"{type(e).__name__}: {str(e)[:200]}"
        calls.append({"scale": scale, "t": t, "seconds": round(time.time() - t, 2), "answer": answer})
        print("deploy", calls[-1], flush=True)
        time.sleep(watch)
    poller.halt.set()
    time.sleep(2)
    t0 = calls[0]["t"]
    ps_logs = {m: live.mx(m, "cat", "/tmp/c47-ps.log", timeout=60) for m in check.MACHINES}
    ev_logs = {m: live.mx(m, "cat", "/tmp/c47-events.log", timeout=60) for m in check.MACHINES}
    check.stop_samplers()
    proxy_log = docker("logs", proxy)
    events = [e for e in check.events_after(cursor) if e.get("app_id") == "slow"]
    reads = [s for s in poller.samples if "error" not in s and s["t0"] >= t0]
    with_machine = [s for s in reads if any(p["machine"] for p in s["pods"])]
    messages = {}
    for s in reads:
        for p in s["pods"]:
            key = f"{p['state']} | machine {'yes' if p['machine'] else 'no'} | {p['message']}"
            messages[key] = messages.get(key, 0) + 1
    machines = {}
    for m in check.MACHINES:
        blocks = check.parse_ps(ps_logs[m])
        evs = check.parse_events(ev_logs[m])
        machines[m] = {
            "samples": len(blocks),
            "samples_listing_a_container": sum(1 for b in blocks if any(r[2] == "slow" for r in b[2])),
            "container_events": sum(1 for e in evs if e.get("kind") == "container" and e["app"] == "slow"),
            "image_events": [(round(e["t"] - t0, 2), e["action"]) for e in evs if e.get("kind") == "image"
                             and (digest in (e["id"] or "") or digest in (e.get("name") or "") or "c47slow" in (e["id"] or ""))]}
        for kind, text in (("ps", ps_logs[m]), ("events", ev_logs[m])):
            with gzip.open(os.path.join(OUT, "raw", f"{m}-{kind}.log.gz"), "wt") as f:
                f.write(text)
    with gzip.open(os.path.join(OUT, "raw", "poll-slow.json.gz"), "wt") as f:
        json.dump(poller.samples, f)
    result.update({
        "calls": [{**x, "t": round(x["t"] - t0, 2)} for x in calls],
        "reads": len(reads), "reads_with_a_pod_with_machine": len(with_machine),
        "reads_with_machine_at_s": [round(s["t0"] - t0, 2) for s in with_machine],
        "pod_reads_by_state_machine_message": messages,
        "first_read_with_pods": next(({**s, "t0": round(s["t0"] - t0, 2), "t1": round(s["t1"] - t0, 2)} for s in reads if s["pods"]), None),
        "last_read": reads[-1] if reads else None,
        "events": events,
        "events_by_type": {t: sum(1 for e in events if e.get("type") == t) for t in sorted({e.get("type") for e in events})},
        "machines": machines,
        "proxy_log": [f"{float(line.split(' ', 1)[0]) - t0:+.2f} {line.split(' ', 1)[1]}" for line in proxy_log.splitlines() if " " in line],
    })
finally:
    subprocess.run(["docker", "rm", "-f", "-v", proxy], capture_output=True)

with open(os.path.join(OUT, "slow.json"), "w") as f:
    json.dump(result, f, indent=1, default=str)
for k, v in result.items():
    if k not in ("events", "last_read", "proxy_log"):
        print("SLOW", k, json.dumps(v, default=str)[:900])
print("SLOW last_read", json.dumps(result.get("last_read"), default=str)[:900])
for line in result.get("proxy_log", []):
    print("SLOW proxy", line[:200])
held = sum(1 for line in result.get("proxy_log", []) if " HANG " in line)
print(f"SUMMARY lookups held by the registry: {held}")
sys.exit(0 if held else 1)
