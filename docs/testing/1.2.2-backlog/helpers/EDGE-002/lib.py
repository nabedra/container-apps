#!/usr/bin/env python3
"""Shared helpers of the EDGE-002 check: raw admin requests through any machine, by the Unix socket (curl inside
the machine's container, as the local operator) or by its TLS endpoint (https://<ip>:7400 with the admin key and
only the cluster CA as trust anchor). Standard library plus the SDK of this clone (for the declarations).

Nothing here prints or stores the API key. Every answer is kept with its status, its time and the machine and
channel it went through.
"""
import http.client
import json
import os
import ssl
import subprocess
import sys
import time
import uuid
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Job  # noqa: E402
from nabedra_container_apps._transport import API_VERSION  # noqa: E402

IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
T0 = time.monotonic()
RESULTS = {"checks": [], "answers": [], "notes": {}, "timeline": []}
SECRET_VALUES = []
OUT = None


def init(out):
    global OUT
    OUT = Path(out)
    (OUT / "raw").mkdir(parents=True, exist_ok=True)


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def clean_text(text):
    for value in SECRET_VALUES:
        text = text.replace(value, "<redacted>")
    return text


def load():
    return open("/proc/loadavg").read().split()[0]


def save(name="results.json"):
    (OUT / name).write_text(clean_text(json.dumps(RESULTS, indent=1, sort_keys=True, default=str)))


def check(name, ok, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), **data})
    print("CHECK " + clean_text(json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str))[:900], flush=True)


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 2), "wall": round(time.time(), 3), "event": name, **data})
    say(f"{name} {clean_text(json.dumps(data, default=str))[:300]}")


def parsed(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


class Channel:
    """One way into one machine. ``kind`` is ``socket`` or ``tls``; ``machine`` is ``m1`` or ``m2``."""

    _ctx = None

    def __init__(self, kind, machine):
        self.kind, self.machine = kind, machine
        self.name = f"{kind}:{machine}"

    def call(self, method, path, body=None, timeout=30.0, keep=True, step=""):
        data = None if body is None else json.dumps(body).encode()
        key = uuid.uuid4().hex
        wall = time.time()
        t0 = time.perf_counter()
        status, text, error = None, "", None
        if self.kind == "tls":
            if Channel._ctx is None:
                Channel._ctx = ssl.create_default_context(cadata=live.ca_pem())
            headers = {"Authorization": f"Bearer {live.api_key()}", "Accept": "application/json",
                       "X-NCA-API-Version": str(API_VERSION), "X-Request-Id": f"req_{uuid.uuid4().hex}"}
            if method != "GET":
                headers["Idempotency-Key"] = key
            if data is not None:
                headers["Content-Type"] = "application/json; charset=utf-8"
            conn = http.client.HTTPSConnection(live.ip_of(self.machine), live.ADMIN_PORT, context=Channel._ctx, timeout=timeout)
            try:
                conn.request(method, path, body=data, headers=headers)
                response = conn.getresponse()
                status, text = response.status, response.read().decode("utf-8", "replace")
            except Exception as exc:  # noqa: BLE001
                error = repr(exc)
            conn.close()
        else:
            cmd = ["docker", "exec", "-i", live.container(self.machine), "curl", "-sS", "--max-time", str(int(timeout)),
                   "--unix-socket", "/run/nca/nca.sock", "-X", method, "-H", f"X-NCA-API-Version: {API_VERSION}",
                   "-w", "\n%{http_code}"]
            if method != "GET":
                cmd += ["-H", f"Idempotency-Key: {key}"]
            if data is not None:
                cmd += ["-H", "Content-Type: application/json; charset=utf-8", "--data-binary", "@-"]
            cmd.append("http://localhost" + path)
            try:
                r = subprocess.run(cmd, input=data, capture_output=True, timeout=timeout + 20)
                out = r.stdout.decode("utf-8", "replace")
                body_text, _, code = out.rpartition("\n")
                if code.isdigit() and int(code) > 0:
                    status, text = int(code), body_text
                else:
                    error = (r.stderr.decode("utf-8", "replace") or out)[:200]
            except Exception as exc:  # noqa: BLE001
                error = repr(exc)
        seconds = time.perf_counter() - t0
        if error and not text:
            text = error
        if keep:
            RESULTS["answers"].append({"step": step, "channel": self.name, "call": f"{method} {path}", "status": status,
                                       "seconds": round(seconds, 3), "wall": round(wall, 3), "load": load(),
                                       "body_head": clean_text(text[:240])})
        return status, text, seconds


def deploy_body(*objs):
    kinds = {App: "app", Job: "job"}
    return {"resources": [{"kind": kinds[type(o)], "spec": o.to_dict()} for o in objs],
            "refresh_images": False, "dry_run": False, "adopt": []}


def app(app_id, scale, version=1):
    # No placement field: no `requires`, no zone, no volume. A pod only reserves a little CPU and memory.
    return App(app_id, image=IMAGE, port=None, command=["sh", "-c", f"echo v{version}; exec sleep 3600"], scale=scale,
               env={"V": str(version)}, stop_timeout="2s", reserved_cpu=0.1, reserved_memory="32Mi")


def manual_job():
    return Job("manual", image=IMAGE, command=["sh", "-c", "echo manual-run-ok"], reserved_cpu=0.1, reserved_memory="32Mi")


def cli(machine, *args, timeout=60):
    r = subprocess.run(["docker", "exec", live.container(machine), "nca", *args], capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def pods_of(channel, app_id):
    status, text, _ = channel.call("GET", f"/v3/apps/{app_id}/pods", keep=False)
    data = parsed(text)
    if status != 200 or not isinstance(data, dict):
        return None
    return data.get("items", [])


def live_pods(pods):
    return [p for p in (pods or []) if p.get("state") not in ("stopped", "failed", "draining", "stopping")]


def placement(pods):
    """machine id -> number of ready pods."""
    return dict(Counter(p["machine_id"] for p in (pods or []) if p.get("state") == "ready" and p.get("ready")))


def wait_converged(channel, app_id, desired, limit=120.0, every=0.5, generation=None):
    """Poll the pods of ``app_id`` through ``channel`` until exactly ``desired`` live pods exist, all ready (and all of
    ``generation`` when given). Returns (seconds or None, last placement, last pods)."""
    t0 = time.perf_counter()
    last = []
    while time.perf_counter() - t0 <= limit:
        pods = pods_of(channel, app_id)
        if pods is not None:
            last = pods
            alive = live_pods(pods)
            if len(alive) == desired and all(p.get("state") == "ready" and p.get("ready") for p in alive) and \
                    (generation is None or all(p.get("generation") == generation for p in alive)):
                return time.perf_counter() - t0, placement(alive), alive
        time.sleep(every)
    return None, placement(live_pods(last)), live_pods(last)


def machine_names(ids):
    return {i: f"m{int(i)}" for i in ids}
