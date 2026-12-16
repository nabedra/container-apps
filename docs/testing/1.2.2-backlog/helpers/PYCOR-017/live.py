#!/usr/bin/env python3
"""PYCOR-017, live part: on a running cluster (``~/nca123/bin/live prepare`` and ``enroll``, prefix and subnet from
LIVE_PREFIX and LIVE_SUBNET_PREFIX) every attribute of the SDK's answer is compared with the raw answer of the same route,
fetched with ``curl`` just before and just after the SDK call (rules R1 and R2 of expectations.md).

    python3 live.py --out DIR [--reuse]      $NCA_SDK_SRC selects the SDK under test

``--reuse`` skips the setup (the control run uses the cluster of the first run). The admin key is read from the cluster's
work directory and only written, mode 0600, to a header file next to it that is deleted at the end; nothing prints it.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import gzip
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402
import live  # noqa: E402  helpers/shared/live.py
import table as T  # noqa: E402
import walk as W  # noqa: E402

nca = E.use_sdk()

FAILS: list[str] = []
MAX_TRIES = 30
RUNS = 3
QUIET_SECONDS = 60


def say(text: str) -> None:
    print(text, flush=True)


def fail(text: str) -> None:
    FAILS.append(text)
    say(f"FAIL {text}")


def expect(cond: bool, text: str) -> bool:
    if cond:
        say(f"ok   {text}")
    else:
        fail(text)
    return bool(cond)


class Raw:
    """``curl`` of a route with the admin key from a header file (never on the command line)."""

    def __init__(self, host: str):
        self.host = host
        self.dir = Path(live.WORK)
        self.hdr = self.dir / "pycor017-headers"
        self.ca = self.dir / "pycor017-ca.pem"
        old = os.umask(0o077)
        try:
            self.hdr.write_text(f"Authorization: Bearer {live.api_key()}\nX-NCA-API-Version: 3\nAccept: application/json\n", encoding="ascii")
            self.ca.write_text(live.ca_pem(), encoding="ascii")
        finally:
            os.umask(old)

    def get(self, path: str):
        done = subprocess.run(
            ["curl", "-sS", "--noproxy", "*", "--max-time", "20", "--cacert", str(self.ca), "-H", f"@{self.hdr}",
             "-w", "\n%{http_code}", f"https://{self.host}:{live.ADMIN_PORT}{path}"],
            capture_output=True, text=True)
        if done.returncode:
            raise RuntimeError(f"curl exited {done.returncode} for {path}")
        body, _, code = done.stdout.rpartition("\n")
        if code != "200":
            raise RuntimeError(f"curl answer {code} for {path}")
        return json.loads(body)

    def close(self):
        for p in (self.hdr, self.ca):
            try:
                p.unlink()
            except FileNotFoundError:
                pass


def same(a, b) -> bool:
    return T.canon(a) == T.canon(b)


def differing(a, b, path="") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for key in sorted(set(a) | set(b)):
            out += differing(a.get(key), b.get(key), f"{path}.{key}")
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        out = []
        for i, (x, y) in enumerate(zip(a, b)):
            out += differing(x, y, f"{path}[{i}]")
        return out
    return [] if same(a, b) else [path]


def ms_of(value):
    return None if value is None else (value - T.EPOCH) // dt.timedelta(milliseconds=1)


def wait_ready_pods(cluster, count: int, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            pods = cluster.apps.pods("web")
            status = cluster.apps.status("web")
            if len(pods) == count and all(p.state == "ready" and p.ready for p in pods) and status.state == "ready" and status.ready_pods == count:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    return False


def setup(cluster, subnet: str, state_path: Path) -> dict:
    image = f"{subnet}.29:5000/live/busybox:stable"
    say(f"setup: image {image}")
    web = nca.App("web", image=image, command=["httpd", "-f", "-p", "8080"], port=8080, scale=6,
                  reserved_cpu=0.1, reserved_memory="32Mi")
    job = nca.Job("report", image=image, command=["echo", "done"])
    receipt = cluster.deploy(web, job, nca.MachineScale(min=0, max=8))
    say(f"setup: deployment {receipt.id} revision {receipt.revision} action {receipt.action}")
    ready = receipt.wait_ready(timeout="5m")
    say(f"setup: deployment state {ready.state}")
    cluster.secrets.set("pycor017-secret", "not-a-secret-fixture-value")
    token = cluster.tokens.create(scope="read", expires_in="1d")
    say(f"setup: read token {token.id} issued (value not shown)")
    run = cluster.jobs.run("report")
    done = cluster.jobs.runs.wait(run.id, timeout="2m")
    say(f"setup: job run {run.id} state {done.state}")
    state = {"deployment_id": receipt.id, "run_id": run.id, "last_write": time.time(), "image": image}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    return state


class Collector:
    def __init__(self):
        self.rows: list[tuple] = []
        self.routes: list[dict] = []
        self.extra: list[tuple] = []


def triple(raw: Raw, cluster, spec: dict, run: int, col: Collector, m1_id: str | None, out: Path):
    """R1 and R2 of expectations.md for one route in one run."""
    path, cls, shape, call = spec["path"], spec["cls"], spec["shape"], spec["call"]
    bound_m1 = spec.get("m1_last_seen")
    last_diff: list[str] = []
    for attempt in range(1, MAX_TRIES + 1):
        a = raw.get(path)
        result = call()
        b = raw.get(path)

        def strip(x):
            if not bound_m1:
                return x
            y = copy.deepcopy(x)
            for rec in (y["items"] if shape == "list" else [y]):
                if rec.get("id") == m1_id:
                    rec.pop("last_seen", None)
            return y

        if same(strip(a), strip(b)):
            wire = copy.deepcopy(a)
            note = ""
            if bound_m1:
                recs_a = a["items"] if shape == "list" else [a]
                recs_b = b["items"] if shape == "list" else [b]
                cmp_recs = wire["items"] if shape == "list" else [wire]
                objs = result if shape == "list" else [result]
                for ra, rb, rc, obj in zip(recs_a, recs_b, cmp_recs, objs):
                    if rc.get("id") == m1_id:
                        sdk_ms = ms_of(obj.last_seen)
                        note = f"R2: m1 last_seen raw before {ra['last_seen']}, sdk {sdk_ms}, raw after {rb['last_seen']}"
                        if ra["last_seen"] <= sdk_ms <= rb["last_seen"]:
                            rc["last_seen"] = sdk_ms
            rows: list = []
            extra: list = []
            if shape == "list":
                items = wire["items"]
                if wire.get("next_page_token") is not None:
                    fail(f"run {run} {path}: more than one page")
                if not isinstance(result, list) or len(result) != len(items):
                    fail(f"run {run} {path}: SDK returned {len(result)} objects for {len(items)} raw items")
                    bad = 1
                else:
                    bad = sum(W.compare(cls, obj, item, f"{cls}[{i}]", rows, extra) for i, (obj, item) in enumerate(zip(result, items)))
            else:
                bad = W.compare(cls, result, wire, cls, rows, extra)
            name = path.strip("/").replace("/", "_").replace(":", "_")
            (out / f"raw-run{run}").mkdir(parents=True, exist_ok=True)
            (out / f"raw-run{run}" / f"{name}.json").write_text(json.dumps(a, indent=1, sort_keys=True), encoding="utf-8")
            for r in rows:
                col.rows.append((run, path, *r[:6], "ok" if r[6] else "DIFF"))
                if not r[6]:
                    say(f"     DIFF run {run} {path} {r[0]} wire {r[2]!r}={r[3]}: expected {r[4]}, got {r[5]}")
            col.extra += [(run, path, p, f) for p, f in extra]
            col.routes.append({"run": run, "route": path, "class": cls, "tries": attempt, "equal": True,
                               "attributes": len(rows), "differences": bad, "unmapped_wire_fields": sorted({f for _p, f in extra}), "note": note})
            expect(bad == 0, f"run {run} {path}: equal raw answers on try {attempt}; {len(rows)} attributes of {cls}, {bad} differ{('; ' + note) if note else ''}")
            return
        last_diff = differing(strip(a), strip(b))
        time.sleep(0.2)
    col.routes.append({"run": run, "route": path, "class": cls, "tries": MAX_TRIES, "equal": False, "attributes": 0,
                       "differences": 0, "unmapped_wire_fields": [], "note": "fields that moved: " + ", ".join(last_diff[:12])})
    fail(f"run {run} {path}: no pair of equal raw answers in {MAX_TRIES} tries (moved: {', '.join(last_diff[:8])}): not observed")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--reuse", action="store_true")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    key = live.api_key()  # never printed
    host = live.ip_of("m1")
    say(f"python {sys.version.split()[0]}; SDK {nca.__version__} from {os.path.dirname(nca.__file__)}; cluster {live.PREFIX} via m1 {host}")
    say(f"uptime {open('/proc/loadavg').read().split()[:3]}")
    cluster = nca.Cluster(f"https://{host}:{live.ADMIN_PORT}", api_key=key)
    status = cluster.status()
    expect(len(status.voter_ids) == 3 and status.quorum_available, f"3 controllers, quorum available (voters {len(status.voter_ids)}, machines {status.machine_count})")
    state_path = Path(live.WORK) / "pycor017-state.json"
    if args.reuse:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        say(f"setup reused from the first run (last write {time.time() - state['last_write']:.0f} s ago)")
    else:
        state = setup(cluster, live.SUBNET, state_path)
    quiet_left = state["last_write"] + QUIET_SECONDS - time.time()
    if quiet_left > 0:
        say(f"waiting {quiet_left:.0f} s: no deploy for {QUIET_SECONDS} s before the first run")
        time.sleep(quiet_left)
    expect(wait_ready_pods(cluster, 6, 120), "6 pods of web, every one ready (apps.pods and apps.status)")
    status = cluster.status()
    revision0 = status.revision
    machines = cluster.machines.list()
    expect(len(machines) == 4 and all(m.state == "active" for m in machines), f"4 machines, all active ({[m.state for m in machines]})")
    expect(status.machine_count == 4 and status.pod_count == 6, f"cluster status: machine_count {status.machine_count}, pod_count {status.pod_count}")
    m1 = next(m for m in machines if m.address.rsplit(":", 1)[0] == host)
    ids = [m.id for m in machines]
    quiet = time.time() - state["last_write"]
    say(f"no write for {quiet:.0f} s; cluster revision {revision0}; m1 is {m1.id}; machines {ids}")
    expect(quiet >= QUIET_SECONDS, f"no deploy for at least {QUIET_SECONDS} s ({quiet:.0f} s)")

    raw = Raw(host)
    col = Collector()
    try:
        block1 = [
            {"path": "/v3/cluster/status", "cls": "ClusterStatus", "shape": "one", "call": cluster.status},
            {"path": "/v3/cluster/resources", "cls": "ClusterResources", "shape": "one", "call": cluster.resources},
            {"path": "/v3/machines", "cls": "Machine", "shape": "list", "call": cluster.machines.list, "m1_last_seen": True},
        ]
        for mid in ids:
            block1.append({"path": f"/v3/machines/{mid}", "cls": "Machine", "shape": "one", "call": (lambda mid=mid: cluster.machines.get(mid)),
                           "m1_last_seen": mid == m1.id})
        block1.append({"path": "/v3/apps/web/pods", "cls": "Pod", "shape": "list", "call": lambda: cluster.apps.pods("web")})
        for mid in ids:
            block1.append({"path": f"/v3/machines/{mid}/pods", "cls": "Pod", "shape": "list", "call": (lambda mid=mid: cluster.machines.pods(mid))})
        block2 = [
            {"path": "/v3/apps/web/status", "cls": "AppStatus", "shape": "one", "call": lambda: cluster.apps.status("web")},
            {"path": f"/v3/deployments/{state['deployment_id']}", "cls": "DeploymentStatus", "shape": "one",
             "call": lambda: nca_status(cluster, state["deployment_id"])},
            {"path": "/v3/apps/web/history", "cls": "Revision", "shape": "list", "call": lambda: cluster.apps.history("web")},
            {"path": "/v3/secrets", "cls": "SecretInfo", "shape": "list", "call": cluster.secrets.list},
            {"path": "/v3/tokens", "cls": "Token", "shape": "list", "call": cluster.tokens.list},
            {"path": "/v3/machine-scale", "cls": "MachineScaleStatus", "shape": "one", "call": cluster.machine_scale.get},
            {"path": f"/v3/runs/{state['run_id']}", "cls": "JobRun", "shape": "one", "call": lambda: cluster.jobs.runs.get(state["run_id"])},
            {"path": "/v3/cluster/metrics", "cls": "Metrics", "shape": "one", "call": cluster.metrics},
        ]
        for run in range(1, RUNS + 1):
            say(f"== run {run}: load {open('/proc/loadavg').read().split()[:3]} ==")
            for block, spec_list in (("1", block1), ("2", block2)):
                for spec in spec_list:
                    spec["block"] = block
                    try:
                        triple(raw, cluster, spec, run, col, m1.id, out)
                    except Exception as exc:  # noqa: BLE001
                        fail(f"run {run} {spec['path']}: {type(exc).__name__}: {str(exc)[:200]}")
            now = cluster.status().revision
            expect(now == revision0, f"run {run}: the cluster revision is still {revision0} ({now}): no change in flight")
            time.sleep(3)
    finally:
        raw.close()

    # report
    with gzip.open(out / "live-attributes.tsv.gz", "wt", encoding="utf-8") as handle:
        handle.write("run\troute\tpath\tattribute\twire_field\twire_value\texpected\tactual\tresult\n")
        for row in col.rows:
            handle.write("\t".join(str(c).replace("\t", " ").replace("\n", " ") for c in row) + "\n")
    with open(out / "live-routes.tsv", "w", encoding="utf-8") as handle:
        handle.write("run\troute\tclass\ttries\tequal_raw\tattributes\tdifferences\tunmapped_wire_fields\tnote\n")
        for r in col.routes:
            handle.write("\t".join(str(x) for x in (r["run"], r["route"], r["class"], r["tries"], r["equal"], r["attributes"],
                                                    r["differences"], ",".join(r["unmapped_wire_fields"]), r["note"])) + "\n")
    observed = [r for r in col.routes if r["equal"]]
    total = sum(r["attributes"] for r in observed)
    diffs = sum(r["differences"] for r in observed)
    per_run = {run: sum(r["differences"] for r in observed if r["run"] == run) for run in range(1, RUNS + 1)}
    unmapped = sorted({(r["class"], f) for r in col.routes for f in r["unmapped_wire_fields"]})
    say(f"routes observed {len(observed)} of {len(col.routes)}; attributes compared {total}; differences {diffs} (per run {per_run})")
    say(f"wire fields of raw answers that no row of the table names: {unmapped}")
    say(f"{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failing expectations")
    return 1 if FAILS else 0


def nca_status(cluster, deployment_id: str):
    """``Deployment.status()`` of a receipt rebuilt from the ID (the first run's receipt is gone in a reused cluster)."""
    receipt = nca.Deployment(id=deployment_id, kind="batch", resource_id="web", app_id=None, revision=0, action="updated",
                             changes=[], _transport=cluster._transport)
    return receipt.status()


if __name__ == "__main__":
    sys.exit(main())
