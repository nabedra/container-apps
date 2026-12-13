#!/usr/bin/env python3
"""VRUN-004: scan every output for the attempt credentials, with an injected-canary control for the scanner.

Needles: every credential the run handled (`$LIVE_WORK/canaries.jsonl`, written by the other stages: the keys of
all attempts, the worker invitations they issued, the keys of the role matrix), each as the whole text, its
secret pieces (`nabedra_container_apps._key.components`) and the raw, base64, base64url and hex encodings of
each. Surfaces:

    daemon logs      `journalctl` of every machine (all units) and the fixture log
    API errors       every non-2xx answer any probe of the run received (`api-errors.jsonl`)
    events           `GET /v3/events`, every page
    webhook deliveries   what the signed receiver got, and the deliveries recorded by the daemon
    run logs         the logs of every run of every job, every attempt
    API reads        jobs, runs, tokens, apps, volumes and machines as the admin sees them

Control (the scanner must find these, or its silence means nothing): (1) a synthetic canary that goes through
an app name (events and deliveries), the app's own output (app logs), a request for a missing app (API errors)
and a `logger` line (daemon logs); (2) the real key of the fourth attempt, which that attempt printed to its own
log on purpose: the daemon must have redacted it in the run log, and it must be found nowhere verbatim. Every other credential must have zero hits.
"""

import base64
import json
from pathlib import Path
import subprocess
import time
from uuid import uuid4

from nabedra_container_apps import App

from callbacks import poll
from v3_fixture import FIXTURE, IMAGE, WORK, Http, emit, sdk
from vrun4_lib import MACHINES, Rec

SURFACES = ("daemon logs", "API errors", "events", "webhook deliveries", "run logs", "API reads")


def encodings(value):
    raw = value.encode()
    return {"raw": raw, "base64": base64.b64encode(raw), "base64url": base64.urlsafe_b64encode(raw),
            "hex": raw.hex().encode()}


def load_needles(extra=()):
    needles = {}
    path = WORK / "canaries.jsonl"
    entries = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    for entry in entries:
        for index, value in enumerate(entry["values"]):
            if len(value) >= 8:
                needles[(entry["label"], index)] = value
    for label, value in extra:
        needles[(label, 0)] = value
    return needles


def scan(surfaces, needles):
    hits = {}
    for surface, blobs in surfaces.items():
        for blob in blobs:
            for (label, index), value in needles.items():
                for name, pattern in encodings(value).items():
                    if pattern in blob:
                        hits.setdefault((label, surface), set()).add(f"piece{index}/{name}")
    return hits


def journal(node):
    out = subprocess.run(["docker", "exec", f"{FIXTURE}-{node}", "journalctl", "--no-pager", "-o", "short-iso"],
                         capture_output=True, timeout=120)
    return out.stdout


def gather(cluster, admin, control_name):
    surfaces = {name: [] for name in SURFACES}
    for node in MACHINES:
        surfaces["daemon logs"].append(journal(node))
    log = WORK / "fixture.log"
    if log.exists():
        surfaces["daemon logs"].append(log.read_bytes())
    errors = WORK / "api-errors.jsonl"
    if errors.exists():
        surfaces["API errors"].append(errors.read_bytes())
    events = list(cluster._transport.paginate("/v3/events"))
    surfaces["events"].append(json.dumps(events).encode())
    sink = WORK / "sink" / "deliveries.jsonl"
    if sink.exists():
        surfaces["webhook deliveries"].append(sink.read_bytes())
    name = (WORK / "sink" / "name").read_text() if (WORK / "sink" / "name").exists() else None
    if name:
        surfaces["webhook deliveries"].append(json.dumps(admin.ok("GET", f"webhooks/{name}/deliveries")).encode())
    runs = list(cluster._transport.paginate("/v3/runs"))
    surfaces["API reads"].append(json.dumps(runs).encode())
    count = 0
    for run in runs:
        for attempt in range(1, max(1, len(run.get("attempts", []))) + 1):
            try:
                with cluster.jobs.runs.logs(run["id"], attempt=attempt, tail=500) as stream:
                    surfaces["run logs"].append("\n".join(item.message for item in stream).encode())
                    count += 1
            except Exception:
                continue
    kept = WORK / "scan" / "attempt-run-logs.json"
    if kept.exists():
        surfaces["run logs"].append(kept.read_bytes())
    for resource in ("jobs", "tokens", "apps", "volumes", "machines", "secrets", "webhooks"):
        surfaces["API reads"].append(json.dumps(list(cluster._transport.paginate(f"/v3/{resource}"))).encode())
    if control_name:
        try:
            with cluster.apps.logs(control_name) as stream:
                surfaces["run logs"].append("\n".join(item.message for item in stream).encode())
        except Exception:
            pass
    return surfaces, {"events": len(events), "runs": len(runs), "run_log_reads": count}


def main():
    admin = Rec("m2")
    cluster = sdk()
    control = f"vrun4ctl{uuid4().hex[:12]}"
    emit("control canary", fingerprint=control[-6:], length=len(control))
    try:
        # inject the synthetic canary through every channel the daemon writes
        admin.call("GET", f"apps/{control}-missing")
        subprocess.run(["docker", "exec", f"{FIXTURE}-m1", "logger", "-t", "vrun4-control", control], check=True,
                       timeout=30)
        cluster.deploy(App(control, image=IMAGE, port=None, command=["sh", "-c", f"echo OUTPUT-{control}; sleep 15"],
                           reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s"))
        time.sleep(25)     # the app prints, its events are committed and delivered
        needles = load_needles(extra=[("synthetic control canary", control)])
        emit("needles", count=len(needles), credentials=sorted({label for label, _ in needles}))
        surfaces, sizes = gather(cluster, admin, control)
        emit("surfaces", sizes={k: sum(len(b) for b in v) for k, v in surfaces.items()}, **sizes)
        hits = scan(surfaces, needles)
        by_label = {}
        for (label, surface), pieces in hits.items():
            by_label.setdefault(label, {})[surface] = sorted(pieces)
        control_hits = by_label.get("synthetic control canary", {})
        leak = {label: v for label, v in by_label.items() if label.startswith("clean exit attempt")}
        real = {label: v for label, v in by_label.items()
                if label != "synthetic control canary" and not label.startswith("clean exit attempt")}
        emit("synthetic control found on", surfaces=sorted(control_hits),
             missing=[s for s in ("daemon logs", "API errors", "events", "webhook deliveries", "run logs", "API reads")
                      if s not in control_hits])
        emit("printed attempt key found verbatim on", where=leak)
        labels = sorted({label for label, _ in needles if label != "synthetic control canary"})
        emit("real credentials with a hit outside the control", hits=real, credentials_scanned=len(labels))
        control_ok = all(s in control_hits for s in ("daemon logs", "API errors", "events", "webhook deliveries",
                                                    "run logs"))
        # the fourth attempt printed its own key to its own log: the daemon must have redacted it in the run log
        kept = json.loads((WORK / "scan" / "attempt-run-logs.json").read_text())
        printed = [line for line in kept["logs"].get("4", [])]
        redacted = any("[redacted API key]" in line for line in printed)
        emit("printed attempt key as stored in the run log", lines=printed, redacted_by_daemon=redacted)
        leak_ok = redacted and not leak
        emit("summary", scanner_control_found_on_every_channel=control_ok,
             printed_key_redacted_and_absent_everywhere=leak_ok, credentials_with_hits_outside_controls=len(real))
        assert control_ok and leak_ok and not real, (control_hits.keys(), leak, real)
    finally:
        admin.call("DELETE", f"apps/{control}")
        cluster.close()


if __name__ == "__main__":
    main()
