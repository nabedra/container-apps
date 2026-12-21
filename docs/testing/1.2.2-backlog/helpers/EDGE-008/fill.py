#!/usr/bin/env python3
"""EDGE-008: fill the cluster for the check.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 fill.py a|b [--out DIR]

a: the live cluster (3 controllers + worker): 150 apps `e8-000`..`e8-149` at scale 0 (labels grp=a for even numbers, grp=b for odd),
   redeployed in batches until the event log holds exactly 2,100 events; 5 more tokens; 3 secrets; 2 jobs (never run);
   2 webhooks. The keys of the new tokens never leave memory, except one read key that goes to $LIVE_WORK/read_key (0600).
b: the second cluster (x1, x2): apps `e8-000`..`e8-002` (`e8-000` with 2 revisions) and 2 read tokens.

The SDK deploys; the counts are read back raw. Nothing here prints a key or a token value.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402
from lib import Api, ident  # noqa: E402

parser = argparse.ArgumentParser()
parser.add_argument("which", choices=["a", "b"])
parser.add_argument("--out", default=None)
ARGS = parser.parse_args()
nca = use_sdk()
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
TARGET_EVENTS = 2100
APPS = 150


def say(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def all_items(api: Api, path: str, limit: int = 1000) -> list[dict]:
    items, token = [], None
    while True:
        target = f"{path}{'&' if '?' in path else '?'}limit={limit}" + (f"&page_token={token}" if token else "")
        r = api.get(target)
        assert r["status"] == 200, (path, r["status"], r["err"])
        items += r["body"]["items"]
        token = r["next"]
        if not token:
            return items


def app(i: int, gen: int):
    return nca.App(f"e8-{i:03d}", image=IMAGE, scale=0, port=None, env={"GEN": str(gen)}, labels={"grp": "a" if i % 2 == 0 else "b"})


def main() -> int:
    if ARGS.which == "a":
        host, key = live.ip_of("m1"), live.api_key()
    else:
        host = f"{live.SUBNET}.51"
        key = Path(live.WORK, "b", "api_key").read_text().strip()
    api = Api(host, key, "m1" if ARGS.which == "a" else "x1")
    cluster = nca.Cluster(f"https://{host}:7400", api_key=key)
    summary: dict = {"cluster": ARGS.which}

    if ARGS.which == "b":
        n = 3
        cluster.deploy(*[app(i, 0) for i in range(n)])
        cluster.deploy(app(0, 1))
        for _ in range(2):
            cluster.tokens.create(scope="read")
        summary["apps"] = len(all_items(api, "/v3/apps"))
        summary["history_e8_000"] = len(all_items(api, "/v3/apps/e8-000/history"))
        summary["events"] = len(all_items(api, "/v3/events"))
        summary["tokens"] = len(all_items(api, "/v3/tokens"))
        summary["machines"] = len(all_items(api, "/v3/machines"))
        say(f"cluster B: {json.dumps(summary)}")
        _write(summary)
        return 0

    # leftovers of the pilot of the harness (3 apps), removed before the counted fill
    for old in all_items(api, "/v3/apps"):
        if old["id"].startswith("ex-"):
            cluster.apps.remove(old["id"])
    gens = [0] * APPS
    say(f"events before apps: {len(all_items(api, '/v3/events'))}")
    try:
        cluster.deploy(*[app(i, 0) for i in range(APPS)])
        summary["first_deploy"] = "one batch of 150"
    except Exception as exc:  # the batch size is a product limit; say so and use smaller batches
        summary["first_deploy"] = f"one batch of 150 refused ({type(exc).__name__}: {str(exc)[:150]}); 3 batches of 50"
        for start in range(0, APPS, 50):
            cluster.deploy(*[app(i, 0) for i in range(start, start + 50)])
    say(f"apps created: {summary['first_deploy']}")
    rounds = 0
    while True:
        total = len(all_items(api, "/v3/events"))
        need = TARGET_EVENTS - total
        say(f"events {total}, need {need}")
        if need <= 0:
            break
        m = min(APPS, need)
        rounds += 1
        for i in range(m):
            gens[i] += 1
        cluster.deploy(*[app(i, gens[i]) for i in range(APPS)])
        time.sleep(0.5)
    summary["redeploy_batches"] = rounds
    time.sleep(5)  # a quiet moment: nothing else commits events with scale 0
    summary["events"] = len(all_items(api, "/v3/events"))

    # tokens: two read keys (one kept for the caller-bound rows), a deploy key, an infrastructure key
    first = cluster.tokens.create(scope="read")
    Path(live.WORK, "read_key").write_text(first.value)
    os.chmod(Path(live.WORK, "read_key"), 0o600)
    cluster.tokens.create(scope="read")
    cluster.tokens.create(scope="deploy", workloads=["app/e8-000"])
    cluster.tokens.create(scope="infrastructure")
    # secrets, jobs, webhooks (extra list routes); no run is made: a pending run commits `capacity.needed` events and the log is meant to hold the 2,100
    for i in range(3):
        cluster.secrets.set(f"e8-s-{i}", f"value-{i}")
    for i in range(2):
        cluster.deploy(nca.Job(f"e8-job-{i}", image=IMAGE, requires={"edge008": "nobody"}, command=["true"]))
    try:
        for i in range(2):
            cluster.deploy(nca.Webhook(f"e8-wh-{i}", url="https://127.0.0.1:9/hook", events=["app.created"], secret=nca.Secret("e8-s-0")))
    except Exception as exc:
        summary["webhooks_note"] = f"not created: {type(exc).__name__}: {str(exc)[:200]}"
    for name, path in (("apps", "/v3/apps"), ("machines", "/v3/machines"), ("tokens", "/v3/tokens"), ("secrets", "/v3/secrets"),
                       ("jobs", "/v3/jobs"), ("runs", "/v3/runs"), ("webhooks", "/v3/webhooks"), ("history_e8_000", "/v3/apps/e8-000/history"),
                       ("certificates", "/v3/certificates"), ("volumes", "/v3/volumes")):
        items = all_items(api, path)
        summary[name] = len(items)
        summary[name + "_id_example"] = ident(items[0]) if items else None
    summary["events_final"] = len(all_items(api, "/v3/events"))
    say(f"cluster A: {json.dumps(summary)}")
    _write(summary)
    return 0


def _write(summary: dict) -> None:
    if ARGS.out:
        Path(ARGS.out).mkdir(parents=True, exist_ok=True)
        Path(ARGS.out, f"fill-{ARGS.which}.json").write_text(json.dumps(summary, indent=1, sort_keys=True) + "\n")


sys.exit(main())
