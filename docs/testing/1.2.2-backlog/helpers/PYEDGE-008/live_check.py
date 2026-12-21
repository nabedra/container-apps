#!/usr/bin/env python3
"""PYEDGE-008, live part: `secrets.list()` and `jobs.runs.list()` with N in 0, 1, 99, 100, 101, 200, 201 on a cluster of
3 controllers (m1, m2, m4) and a worker (m3), compared with the raw pages of an independent client.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_CLONE=... python3 live_check.py [--out DIR]     (cluster up: live prepare + enroll)

Run on the WSL host. The expectations are in expectations.md, written before the run. The SDK client attaches to m1; the key is
read in memory from the live work directory and never printed. Runs are runs of a manual job that no machine can take: they stay
``pending`` and start no container. The requests that leave the SDK are counted below it (``ssl.SSLSocket.send`` is wrapped).
Exit 0 only when every expectation holds.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import ssl
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
parser = argparse.ArgumentParser()
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYEDGE-008" / "live"))
ARGS = parser.parse_args()

import live  # noqa: E402  (shared/live.py: LIVE_PREFIX, LIVE_SUBNET_PREFIX)
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
RAW = HERE / "raw_pages.py"
HOST = live.ip_of("m1")
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
STAGES = [0, 1, 99, 100, 101, 200, 201]
L = 100  # the daemon's default page size, `page_limit_default` of daemon/src/lib.rs at 99c364ed; the SDK sends no limit
ROWS: list[dict] = []
FAILED: list[str] = []
WIRE: list[tuple[str, str]] = []
_send = ssl.SSLSocket.send


def _wrapped(self, data, flags=0):
    head = bytes(memoryview(data)[:400])
    if head.startswith((b"GET ", b"POST ", b"PUT ", b"DELETE ")):
        method, target = head.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")[:2]
        WIRE.append((method, re.sub(r"page_token=[^&]*", "page_token=<t>", target)))
    return _send(self, data, flags)


ssl.SSLSocket.send = _wrapped


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def say(text: str) -> None:
    print(text, flush=True)


def check(row: dict, condition: bool, why: str) -> None:
    if not condition:
        row["ok"] = False
        row["why"].append(why)


def finish(row: dict) -> None:
    ROWS.append(row)
    say(f"{'ok  ' if row['ok'] else 'FAIL'} {row['list']} N={row['n']}: sdk items {row['sdk_items']}, sdk requests {row['sdk_requests']} "
        f"(raw pages {row['raw_pages']}, sizes {row['raw_sizes']}), load {row['load']}"
        + ("" if row["ok"] else f" -- {'; '.join(row['why'])}"))
    if not row["ok"]:
        FAILED.append(f"{row['list']} N={row['n']}")


def raw(path: str, query: str = "", fields: str = "") -> dict:
    done = subprocess.run([sys.executable, "-I", "-B", str(RAW), "--host", HOST, "--path", path, "--query", query, "--fields", fields],
                          input=live.api_key(), capture_output=True, text=True, timeout=300)
    if done.returncode:
        raise RuntimeError("raw_pages.py failed: " + done.stderr.strip()[-300:])
    return json.loads(done.stdout)


def flat(doc: dict) -> list[tuple]:
    return [tuple(item) for page in doc["pages"] for item in (page.get("items") or [])]


def sdk_calls(path_prefix: str) -> list[tuple[str, str]]:
    return [w for w in WIRE if w[1].startswith(path_prefix)]


def stage_check(name: str, n: int, call, path: str, fields: str, sdk_key, expect_ids: list, extra=None) -> None:
    """One list call at N items. ``sdk_key(item)`` is a tuple whose fields are the raw ``fields``; its first field is the
    identity and must equal ``expect_ids`` in order. ``extra(row, raw_items)`` adds checks before the row is written."""
    row = {"list": name, "n": n, "ok": True, "why": [], "sdk_items": None, "sdk_requests": None, "raw_pages": None,
           "raw_sizes": None, "load": load(), "seconds": None}
    WIRE.clear()
    started = time.monotonic()
    got = call()
    row["seconds"] = round(time.monotonic() - started, 3)
    wire = sdk_calls(path)
    doc = raw(path, "", fields)
    pages = doc["pages"]
    sizes = [p.get("n") for p in pages]
    raw_items = flat(doc)
    row.update(sdk_items=len(got), sdk_requests=len(wire), raw_pages=len(pages), raw_sizes=sizes)
    sdk_items = [sdk_key(x) for x in got]
    check(row, all(p["status"] == 200 for p in pages), f"raw status {[p['status'] for p in pages]}")
    check(row, type(got) is list and len(got) == n, f"{len(got)} items, expected {n}")
    check(row, len({k[0] for k in sdk_items}) == len(sdk_items), "SDK items are not distinct")
    check(row, len(raw_items) == n and len({k[0] for k in raw_items}) == len(raw_items), f"raw items {len(raw_items)}")
    check(row, sdk_items == raw_items, "SDK items differ from the raw items in identity, fields or order")
    check(row, [k[0] for k in sdk_items] == expect_ids, "SDK identities differ from the identities expected, in order")
    check(row, all(s == L for s in sizes[:-1]) and sizes[-1] <= L, f"raw page sizes {sizes} are not full pages of {L}")
    if n > 0:
        check(row, sizes[0] == min(n, L), f"first raw page {sizes[0]}, expected {min(n, L)}")
    base = max(1, math.ceil(n / L))
    check(row, len(wire) == len(pages), f"{len(wire)} SDK requests, the daemon's pages for them were {len(pages)}")
    check(row, len(wire) == 1 if n == 0 else len(wire) in (base, base + 1),
          f"{len(wire)} SDK requests, expected {base}" + ("" if n == 0 else f" or {base + 1}"))
    check(row, all("limit=" not in target for _, target in wire), "an SDK request carries a limit")
    check(row, all(method == "GET" for method, _ in wire), "an SDK request is not a GET")
    if extra:
        extra(row, raw_items)
    row["raw_sha256"] = hashlib.sha256(json.dumps(raw_items).encode()).hexdigest()[:16]
    row["empty_page_after_full_page"] = len(sizes) > 1 and sizes[-1] == 0
    row["requests"] = [t for _, t in wire]
    finish(row)


def main() -> int:
    say(f"python {sys.version.split()[0]}; sdk {nca.__file__}; version {nca.__version__}; host {HOST}; load {load()}")
    cluster = nca.Cluster(f"https://{HOST}:7400", api_key=live.api_key())
    base_s, base_r = raw("/v3/secrets", "", "name"), raw("/v3/runs", "", "id")
    say(f"before any change: secrets {sum(p['n'] for p in base_s['pages'])}, runs {sum(p['n'] for p in base_r['pages'])}")
    if flat(base_s) or flat(base_r):
        say("FAIL setup: the cluster is not empty, N = 0 cannot be shown")
        return 2
    deployed = None
    for label, spec in (("requires a label no machine has", dict(requires={"edge008": "nobody"})), ("reserved_cpu 64", dict(reserved_cpu=64))):
        try:
            cluster.deploy(nca.Job("edge-never", image=IMAGE, **{"reserved_cpu": 0.1, "reserved_memory": "32Mi", **spec}))
            deployed = label
            say(f"job edge-never deployed: {label}")
            break
        except Exception as error:  # noqa: BLE001 - the observation of what admission accepts
            say(f"job edge-never refused ({label}): {type(error).__name__}: {str(error)[:160]}")
    if deployed is None:
        say("FAIL setup: no job that no machine can take could be deployed")
        return 2

    names = [f"edge-{i:04d}" for i in range(max(STAGES))]
    run_ids: list[str] = []
    made = 0
    for n in STAGES:
        while made < n:
            cluster.secrets.set(names[made], "v")
            made += 1
        stage_check("secrets.list", n, cluster.secrets.list, "/v3/secrets", "name,version", lambda s: (s.id, s.version), names[:n])
        while len(run_ids) < n:
            run = cluster.jobs.run("edge-never")
            if run.state != "pending":
                say(f"FAIL run {run.id} is {run.state} when created")
                FAILED.append("run created not pending")
            run_ids.append(run.id)
        # newest first by (created_at, id), read from the daemon's own pages before the SDK reads
        probe = flat(raw("/v3/runs", "", "id,created_at,job_id,state"))
        order = sorted(probe, key=lambda t: (t[1], t[0]), reverse=True)

        def runs_extra(row, raw_items, probe=probe, order=order):
            check(row, {t[0] for t in probe} == set(run_ids), "the runs of the daemon are not the runs this check made")
            check(row, probe == order, "the daemon's order is not newest first by (created_at, id)")
            check(row, all(t[3] == "pending" and t[2] == "edge-never" for t in probe), "a run is not a pending run of edge-never")

        stage_check("jobs.runs.list", n, cluster.jobs.runs.list, "/v3/runs", "id,job_id,state",
                    lambda r: (r.id, r.job_id, r.state), [t[0] for t in order], extra=runs_extra)

    # extras at N = 201: what the daemon does with limits, and the SDK's explicit limit on the runs list
    extras: list[dict] = []
    for query in ("limit=1000", "limit=1", "limit=1001", "limit=0"):
        doc = raw("/v3/secrets", query, "name")
        extras.append({"secrets": query, "pages": [{k: v for k, v in p.items() if k != "items"} for p in doc["pages"]]})
        say(f"raw secrets {query}: {extras[-1]['pages'][:2]}")
    raw_ids = [t[0] for t in flat(raw("/v3/runs", "", "id"))]
    for k in (1, 100, 150, 201, 1000):
        WIRE.clear()
        got = cluster.jobs.runs.list(limit=k)
        wire = sdk_calls("/v3/runs")
        want_requests = math.ceil(min(201, k) / min(k, 1000))
        row = {"list": f"jobs.runs.list(limit={k})", "n": 201, "ok": True, "why": [], "sdk_items": len(got),
               "sdk_requests": len(wire), "raw_pages": "-", "raw_sizes": "-", "load": load()}
        check(row, [r.id for r in got] == raw_ids[:min(201, k)], "items differ from the first items of the raw order")
        check(row, len(wire) == want_requests, f"{len(wire)} requests, expected {want_requests}")
        check(row, all(f"limit={min(k, 1000)}" in t.split("?", 1)[-1].split("&") for _, t in wire), f"limit sent is not {min(k, 1000)}")
        finish(row)
    json.dump({"rows": ROWS, "extras": extras}, open(OUT / "stages.json", "w"), indent=1)
    with open(OUT / "stages.tsv", "w") as fh:
        fh.write("list\tn\tsdk_items\tsdk_requests\traw_pages\traw_sizes\tseconds\tload\tok\twhy\n")
        for r in ROWS:
            fh.write("\t".join(str(r.get(k)) for k in ("list", "n", "sdk_items", "sdk_requests", "raw_pages", "raw_sizes", "seconds", "load", "ok"))
                     + "\t" + "; ".join(r["why"]) + "\n")
    say(f"{'PASS' if not FAILED else 'FAIL'}: {len(FAILED)} of {len(ROWS)} rows failed; load {load()}")
    return 0 if not FAILED else 1


if __name__ == "__main__":
    raise SystemExit(main())
