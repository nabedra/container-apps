#!/usr/bin/env python3
"""A signed webhook receiver that stays up for the whole VRUN-004 run, so that every delivery can be scanned.

    webhook_sink.py            serve until $LIVE_WORK/sink/stop exists, then tear down

It imports `receiver()` of `signed-responder.py` unchanged (an HTTPS server on the Docker bridge with a throwaway
CA that the three controllers trust, removed again at the end), registers an ordinary (non-infrastructure)
webhook for the events a responder attempt produces, and appends every delivery it receives to
`$LIVE_WORK/sink/deliveries.jsonl` (body, delivery id, signature verified). Nothing secret is written: a delivery
carries event data only, and the signing secret stays in the cluster and in this process.
"""

import importlib.util
import json
from pathlib import Path
import time
from uuid import uuid4

from nabedra_container_apps import Secret, Webhook
from nabedra_container_apps.webhook import verify

from v3_fixture import WORK, Http, emit, sdk

HERE = Path(__file__).resolve().parent
EVENTS = ["run.*", "capacity.needed", "machine.*", "pod.*", "app.*", "volume.*"]


def load_receiver():
    spec = importlib.util.spec_from_file_location("signed_responder", HERE / "signed-responder.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.receiver


def main():
    sink = WORK / "sink"
    sink.mkdir(exist_ok=True)
    (sink / "stop").unlink(missing_ok=True)
    name = f"vrun4-sink-{uuid4().hex[:6]}"
    secret_value = uuid4().hex + uuid4().hex
    receiver = load_receiver()
    out = sink / "deliveries.jsonl"
    with receiver(name) as (url, deliveries), sdk() as cluster:
        cluster.secrets.set(name, secret_value)
        cluster.deploy(Webhook(name, url=url, events=EVENTS, secret=Secret(name)))
        (sink / "name").write_text(name)
        emit("sink ready", webhook=name, events=EVENTS)
        count = bad = 0
        try:
            while not (sink / "stop").exists():
                try:
                    body, headers = deliveries.get(timeout=2)
                except Exception:
                    continue
                try:
                    verified = verify(body, headers, secret=secret_value)
                    signed = True
                    event_id = str(verified.id)
                except Exception:
                    signed, event_id = False, None
                    bad += 1
                count += 1
                with out.open("a") as handle:
                    handle.write(json.dumps({"received_ns": time.time_ns(), "signed": signed, "event_id": event_id,
                                             "delivery": headers.get("X-NCA-Delivery-Id"),
                                             "body": body.decode("utf-8", "replace")}) + "\n")
        finally:
            http = Http("m2")
            http.call("DELETE", f"webhooks/{name}")
            cluster.secrets.remove(name)
            emit("sink stopped", deliveries=count, unverified=bad)


if __name__ == "__main__":
    main()
