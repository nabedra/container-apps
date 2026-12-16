#!/usr/bin/env python3
"""COR-025 step 1: give the live cluster 23 items of every kind that a `nca` list command prints.

    LIVE_PREFIX=nca-bl-cor025 LIVE_SUBNET_PREFIX=172.31.247 python3 -I fixtures.py --bin NCA --work DIR

Everything is made with the `nca` command line (the binary under test, plain output) from the host, or with
`docker exec ... nca` for the daemon-local webhooks, except the 23 certificates, which are made with `openssl`.
What it makes (23 of each unless said otherwise):

  apps a01..a23 (each `connects_to` the app `target`, so `nca app sources target` lists 23), `pods23` (23 pods, each
  with its own local volume, so `nca app pods pods23` and `nca volumes` list 23), `hist23` (23 revisions),
  `ticker` and `quiet` (log sources), jobs j01..j23 (plus runs23 and longjob), `runs23` (23 finished runs), `longjob`
  (a job for the stream checks), webhooks wh01..wh23 (cluster; wh01 is subscribed to `app.updated`, which the redeploys
  cause, so that its delivery log fills), daemon-local webhooks lw01..lw23 on machine m1 with 23 test deliveries on
  lw01, secrets wk and s01..s23, tokens (23 read keys), certificates c01..c23, contexts (21 added, with `local` and
  `c1` that makes 23), a price sheet and a machine scale. Other kinds hold more than 23 because helper objects share
  them (apps 28, jobs 25, tokens 27, secrets 24); machines are 4.

It then waits until every app is ready, every run has finished, no event arrives for 45 s, and the usage rows (settled
every 5 minutes) exist for the 23 labelled apps.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from lib import REGISTRY_IMAGE as IMG, SUBNET, say  # noqa: E402

N = 23
MiB = 1024 * 1024


def app(id, **kw):
    d = {"id": id, "image": IMG, "command": ["sleep", "86400"], "port": None, "scale": 1, "reserved_cpu": 0.01,
         "reserved_memory": 8 * MiB, "stop_timeout": 2000, "labels": {"cor025": "yes"}}
    d.update(kw)
    return {"kind": "app", "spec": d}


def job(id, command, **kw):
    d = {"id": id, "image": IMG, "command": command, "reserved_cpu": 0.01, "reserved_memory": 8 * MiB, "stop_timeout": 2000}
    d.update(kw)
    return {"kind": "job", "spec": d}


def ok(r, what):
    if r.rc != 0:
        raise SystemExit(f"{what}: exit {r.rc}: {lib.redact(r.etext)[:300]}")
    return r


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True)
    ap.add_argument("--work", required=True)
    a = ap.parse_args()
    work = Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    cli = lib.Cli(a.bin, work / "home")
    api = lib.Api(f"https://{SUBNET}.11:{lib.PORT}", work / "api")
    key = lib.live.api_key()
    say("fixtures start; load", open("/proc/loadavg").read().strip())

    # contexts: c1 is the one the checks use; 21 more (all point at machine 2) make 23 rows with `local`
    ok(cli.run(["context", "add", "c1", "--endpoint", f"https://{SUBNET}.11:7400", "--api-key-stdin"], key + "\n"), "context add c1")
    for i in range(1, 22):
        ok(cli.run(["context", "add", f"ctx{i:02d}", "--endpoint", f"https://{SUBNET}.12:7400", "--api-key-stdin"], key + "\n"), f"context add ctx{i:02d}")
    say("contexts: 23 rows with local")

    # secrets
    ok(cli.run(["secret", "set", "wk", "--value-stdin"], "whsec-cor025-0123456789"), "secret wk")
    for i in range(1, N + 1):
        ok(cli.run(["secret", "set", f"s{i:02d}", "--value-stdin"], f"value-{i:02d}"), f"secret s{i:02d}")
    say("secrets: wk + 23")

    # keep every local volume off machine 3: a machine that stores local volume slots cannot drain or leave, and the
    # state checks drain, leave and remove machine 3. Machines 1, 2 and 4 get `pool=core`; `pods23` requires it.
    ms = json.loads(ok(cli.run(["machine", "list", "--json"]), "machine list").text)["items"]
    for m in ms:
        if m["address"].split(":")[0] != f"{SUBNET}.13":
            ok(cli.run(["machine", "label", m["id"], "pool=core"]), f"label {m['id']}")
    say("machines other than .13 labelled pool=core")

    # the batch
    res = [app("target", command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], port=8080)]
    for i in range(1, N + 1):
        res.append(app(f"a{i:02d}", connects_to=["target"]))
    res.append(app("pods23", scale=N, requires={"pool": "core"}, volumes={"/data": {"name": "data", "type": "local", "size": MiB, "retain": True}}))
    res.append(app("hist23", env={"REV": "1"}))
    res.append(app("ticker", command=["sh", "-c", "i=0; while true; do i=$((i+1)); echo tick-$i; sleep 1; done"]))
    res.append(app("quiet", command=["sh", "-c", "i=1; while [ $i -le 20 ]; do echo quiet-line-$i; i=$((i+1)); done; sleep 86400"]))
    for i in range(1, N + 1):
        res.append(job(f"j{i:02d}", ["true"], labels={"cor025": "yes"}))
    res.append(job("runs23", ["sh", "-c", "echo run-output; sleep 1"]))
    res.append(job("longjob", ["sh", "-c", "i=0; while [ $i -lt 300 ]; do i=$((i+1)); echo long-$i; sleep 1; done"], timeout=400000))
    for i in range(1, N + 1):
        # wh01 is subscribed to `app.updated`, which the 22 redeploys of hist23 and 3 of ticker cause: its delivery log
        # fills with attempts at a receiver that refuses the connection. The other webhooks wait for an event that
        # nothing here causes.
        res.append({"kind": "webhook", "spec": {"id": f"wh{i:02d}", "url": f"https://{SUBNET}.30:9443/hook",
                                                "events": ["app.updated" if i == 1 else "app.deleted"], "secret": {"secret": "wk"}}})
    res.append({"kind": "prices", "spec": {"currency": "USD", "basis": "reserved+burst", "rules": [
        {"match": {}, "cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0.1"}]}})
    res.append({"kind": "machine_scale", "spec": {"min": 1, "max": 5}})
    f = work / "batch.json"
    f.write_text(json.dumps({"resources": res}))
    ok(cli.run(["deploy", "-f", str(f)]), "deploy batch")
    say(f"deployed {len(res)} declarations")

    # 22 more revisions of hist23
    for rev in range(2, N + 1):
        f.write_text(json.dumps({"resources": [app("hist23", env={"REV": str(rev)})]}))
        ok(cli.run(["deploy", "-f", str(f)]), f"hist23 rev {rev}")
    say("hist23: 23 revisions")
    for rev in range(2, 5):
        f.write_text(json.dumps({"resources": [app("ticker", env={"REV": str(rev)}, command=[
            "sh", "-c", "i=0; while true; do i=$((i+1)); echo tick-$i; sleep 1; done"])]}))
        ok(cli.run(["deploy", "-f", str(f)]), f"ticker rev {rev}")
    say("ticker: 3 more revisions (25 app.updated events in all)")

    # 23 runs of runs23
    run_ids = []
    for i in range(N):
        r = ok(cli.run(["job", "trigger", "runs23"]), f"trigger {i}")
        run_ids.append(r.text.split()[1] if len(r.text.split()) > 1 else "?")
    say("runs23: 23 triggered")

    # tokens (the keys go to /dev/null: nothing is kept)
    for i in range(N):
        ok(cli.run(["token", "create", "--scope", "read", "--expires-in", "2h"]), f"token {i}")
    say("tokens: 23 read keys")

    # certificates
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)

        def ssl_(*args):
            subprocess.run(["openssl", *args], cwd=t, check=True, capture_output=True)
        ssl_("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
             "-days", "30", "-subj", "/O=COR025 CA/CN=cor025-ca", "-addext", "basicConstraints=critical,CA:TRUE",
             "-addext", "keyUsage=critical,keyCertSign,cRLSign")
        for i in range(1, N + 1):
            n = f"c{i:02d}"
            ssl_("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", f"{n}.key")
            ssl_("req", "-new", "-key", f"{n}.key", "-out", f"{n}.csr", "-subj", f"/CN={n}.edge.test")
            (t / f"{n}.ext").write_text(f"basicConstraints=CA:FALSE\nkeyUsage=digitalSignature\nextendedKeyUsage=serverAuth\n"
                                        f"subjectAltName=DNS:{n}.edge.test\n")
            ssl_("x509", "-req", "-in", f"{n}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", f"{n}.pem",
                 "-days", "20", "-extfile", f"{n}.ext")
            ok(cli.run(["cert", "add", str(t / f"{n}.pem"), str(t / f"{n}.key"), str(t / "ca.pem")]), f"cert add {n}")
    say("certificates: 23")

    # daemon-local webhooks lw01..lw23, and 23 test deliveries on lw01 (`webhook test` of a cluster webhook records none)
    for i in range(1, N + 1):
        ok(lib.machine_run("m1", ["local-webhook", "create", "--name", f"lw{i:02d}", "--url", f"http://{SUBNET}.30:9443/hook",
                                  "--events", "daemon.stopping"]), f"local-webhook create {i}")
    for i in range(N):
        ok(lib.machine_run("m1", ["local-webhook", "test", "lw01"]), f"local-webhook test {i}")
    say("local webhooks: 23, 23 test deliveries on lw01")

    # wait: every app ready, every run finished, no event for 45 s
    apps = ["target", "pods23", "hist23", "ticker", "quiet"] + [f"a{i:02d}" for i in range(1, N + 1)]

    def settled():
        for a_ in apps:
            st, body = api.get(f"/v3/apps/{a_}/status")
            if st != 200 or json.loads(body).get("state") != "ready":
                return False
        runs = api.pages("/v3/runs")[0]["items"]
        return len(runs) >= N and all(r["state"] in ("succeeded", "failed", "cancelled", "skipped") for r in runs)

    deadline = time.monotonic() + 600
    while not settled():
        if time.monotonic() > deadline:
            raise SystemExit("not settled after 600 s")
        time.sleep(5)
    say("apps ready, runs finished")
    last, since = None, time.monotonic()
    while time.monotonic() - since < 45:
        ev = api.pages("/v3/events")[0]["items"]
        newest = ev[-1]["id"] if ev else 0
        if newest != last:
            last, since = newest, time.monotonic()
        time.sleep(3)
    import datetime
    d = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
    deadline = time.monotonic() + 900
    rows = 0
    while time.monotonic() < deadline:
        rows = len(api.pages(f"/v3/usage?start={d}&end={d}&label=cor025%3Dyes")[0]["items"])
        if rows >= 23:
            break
        time.sleep(15)
    say("usage rows for the labelled apps:", rows)
    info = {"newest_event": last, "usage_rows": rows, "run_ids": run_ids[:3], "load": open("/proc/loadavg").read().strip()}
    (work / "fixtures.json").write_text(json.dumps(info))
    say("quiet; newest event", last, "load", info["load"])


if __name__ == "__main__":
    main()
