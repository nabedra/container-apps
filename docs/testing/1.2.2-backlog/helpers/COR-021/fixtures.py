#!/usr/bin/env python3
"""COR-021 step 1: give the live cluster 37 items of every kind whose list route the record names.

    LIVE_PREFIX=nca-bl-cor021 LIVE_SUBNET_PREFIX=172.31.243 python3 -I fixtures.py --bin NCA --work DIR

Everything is made with the `nca` command line of the binary under test, from the host, except the certificates (openssl) and
the receiver of the webhook deliveries (installed as in COR-025). What it makes, and how many of each the list route holds:

  apps (37)         `target` (3 local volumes), `v01`..`v34` (1 local volume each), `pods37` (scale 37), `hist37`
  volumes (37)      3 on `target` and 1 on each of `v01`..`v34`: 37 across 35 apps
  pods (37)         `pods37` at `scale=37`
  history (37)      `hist37`: 1 first revision and 36 redeploys
  jobs (37)         `j01`..`j36` (manual) and `run37`
  runs (37)         `run37` triggered 37 times
  secrets (37)      `wk` (the webhook signing key) and `s01`..`s36`
  webhooks (37)     `wh01`..`wh37`; `wh01` is subscribed to `app.updated`
  deliveries (37)   the delivery log of `wh01`: one row per `app.updated` event (36 redeploys of `hist37` and one of `v01`)
  tokens (37)       the admin key counts; read keys are made until the list holds 37
  certificates (37) an extra route (the record does not name it)
  machines (4)      3 controllers and 1 worker of the fixture
  events            whatever the above caused (more than 37)

`connects_to`: every app but `target` declares `connects_to=["target"]` (the 1.2 form of a connection). No registry exists: the
registries collection was removed in 1.2.2.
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

N = 37
MiB = 1024 * 1024


def app(id, **kw):
    d = {"id": id, "image": IMG, "command": ["sleep", "86400"], "port": None, "scale": 1, "reserved_cpu": 0.01,
         "reserved_memory": 8 * MiB, "stop_timeout": 2000, "labels": {"cor021": "yes"}}
    d.update(kw)
    return {"kind": "app", "spec": d}


def job(id, command, **kw):
    d = {"id": id, "image": IMG, "command": command, "reserved_cpu": 0.01, "reserved_memory": 8 * MiB, "stop_timeout": 2000}
    d.update(kw)
    return {"kind": "job", "spec": d}


def vol(name):
    return {"name": name, "type": "local", "size": MiB, "retain": True}


def ok(r, what):
    if r.rc != 0:
        raise SystemExit(f"{what}: exit {r.rc}: {lib.redact(r.etext)[:300]}")
    return r


def install_receiver(work: Path):
    """A throwaway test CA, trusted by the system store of the four machines, and an HTTPS receiver at <subnet>.30:9443."""
    pki = work / "pki"
    pki.mkdir(exist_ok=True)

    def ssl_(*args):
        subprocess.run(["openssl", *args], cwd=pki, check=True, capture_output=True)
    ssl_("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
         "-days", "2", "-subj", "/CN=cor021-receiver-ca", "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    ssl_("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", "srv.key")
    ssl_("req", "-new", "-key", "srv.key", "-out", "srv.csr", "-subj", "/CN=cor021-receiver")
    (pki / "ext").write_text(f"subjectAltName=IP:{SUBNET}.30\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n")
    ssl_("x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.crt", "-days", "2",
         "-extfile", "ext")
    for m in ("m1", "m2", "m3", "m4"):
        c = lib.live.container(m)
        subprocess.run(["docker", "cp", str(pki / "ca.crt"), f"{c}:/usr/local/share/ca-certificates/cor021-receiver-ca.crt"], check=True, capture_output=True)
        subprocess.run(["docker", "exec", c, "update-ca-certificates"], check=True, capture_output=True)
    client = lib.live.container("client")
    subprocess.run(["docker", "exec", client, "sh", "-c", "rm -rf /tmp/cor021 /tmp/receiver.log /tmp/receiver.ready; mkdir -p /tmp/cor021"], check=True)
    for f in ("srv.crt", "srv.key"):
        subprocess.run(["docker", "cp", str(pki / f), f"{client}:/tmp/cor021/{f}"], check=True, capture_output=True)
    subprocess.run(["docker", "cp", str(HERE / "receiver.py"), f"{client}:/tmp/cor021/receiver.py"], check=True, capture_output=True)
    subprocess.run(["docker", "exec", "-d", client, "python3", "/tmp/cor021/receiver.py", "/tmp/cor021/srv.crt", "/tmp/cor021/srv.key"], check=True)
    for _ in range(30):
        if subprocess.run(["docker", "exec", client, "test", "-e", "/tmp/receiver.ready"], capture_output=True).returncode == 0:
            break
        time.sleep(1)
    else:
        raise SystemExit("the receiver did not start")
    say(f"receiver at {SUBNET}.30:9443; test CA in the system store of m1..m4")


def count(api, path):
    return len(api.pages(path)[0]["items"])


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

    ok(cli.run(["context", "add", "c1", "--endpoint", f"https://{SUBNET}.11:7400", "--api-key-stdin"], key + "\n"), "context add c1")
    install_receiver(work)

    ok(cli.run(["secret", "set", "wk", "--value-stdin"], "whsec-cor021-0123456789"), "secret wk")
    for i in range(1, N):
        ok(cli.run(["secret", "set", f"s{i:02d}", "--value-stdin"], f"value-{i:02d}"), f"secret s{i:02d}")
    say("secrets: wk + 36")

    res = [app("target", command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], port=8080,
               volumes={"/d1": vol("d1"), "/d2": vol("d2"), "/d3": vol("d3")})]
    for i in range(1, 35):
        res.append(app(f"v{i:02d}", connects_to=["target"], volumes={"/data": vol("data")}))
    res.append(app("pods37", scale=N, connects_to=["target"]))
    res.append(app("hist37", env={"REV": "1"}, connects_to=["target"]))
    for i in range(1, N):
        res.append(job(f"j{i:02d}", ["true"], labels={"cor021": "yes"}))
    res.append(job("run37", ["sh", "-c", "echo run-output; sleep 1"]))
    for i in range(1, N + 1):
        res.append({"kind": "webhook", "spec": {"id": f"wh{i:02d}", "url": f"https://{SUBNET}.30:9443/hook",
                                                "events": ["app.updated" if i == 1 else "app.deleted"], "secret": {"secret": "wk"}}})
    f = work / "batch.json"
    f.write_text(json.dumps({"resources": res}))
    ok(cli.run(["deploy", "-f", str(f)]), "deploy batch")
    say(f"deployed {len(res)} declarations")

    for rev in range(2, N + 1):
        f.write_text(json.dumps({"resources": [app("hist37", env={"REV": str(rev)}, connects_to=["target"])]}))
        ok(cli.run(["deploy", "-f", str(f)]), f"hist37 rev {rev}")
    say("hist37: 37 revisions")
    f.write_text(json.dumps({"resources": [app("v01", env={"REV": "2"}, connects_to=["target"], volumes={"/data": vol("data")})]}))
    ok(cli.run(["deploy", "-f", str(f)]), "v01 redeploy")
    say("v01: redeployed once (37 app.updated events in all)")

    run_ids = []
    for i in range(N):
        r = ok(cli.run(["job", "trigger", "run37"]), f"trigger {i}")
        run_ids.append(r.text.split()[1] if len(r.text.split()) > 1 else "?")
    say("run37: 37 triggered")

    have = count(api, "/v3/tokens")
    for i in range(max(0, N - have)):
        ok(cli.run(["token", "create", "--scope", "read", "--expires-in", "2h"]), f"token {i}")
    say(f"tokens: {have} before, {count(api, '/v3/tokens')} now")

    with tempfile.TemporaryDirectory() as t:
        t = Path(t)

        def ssl_(*args):
            subprocess.run(["openssl", *args], cwd=t, check=True, capture_output=True)
        ssl_("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key", "-out", "ca.pem",
             "-days", "30", "-subj", "/O=COR021 CA/CN=cor021-ca", "-addext", "basicConstraints=critical,CA:TRUE",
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
    say("certificates: 37")

    apps = ["target", "pods37", "hist37"] + [f"v{i:02d}" for i in range(1, 35)]

    def settled():
        for a_ in apps:
            st, body = api.get(f"/v3/apps/{a_}/status")
            if st != 200 or json.loads(body).get("state") != "ready":
                return False
        runs = api.pages("/v3/runs")[0]["items"]
        return len(runs) >= N and all(r["state"] in ("succeeded", "failed", "cancelled", "skipped") for r in runs)

    deadline = time.monotonic() + 900
    while not settled():
        if time.monotonic() > deadline:
            raise SystemExit("not settled after 900 s")
        time.sleep(5)
    say("apps ready, runs finished")

    def deliveries():
        return count(api, "/v3/webhooks/wh01/deliveries")
    deadline = time.monotonic() + 180
    while deliveries() < N and time.monotonic() < deadline:
        time.sleep(5)
    say(f"wh01 deliveries: {deliveries()}")

    last, since = None, time.monotonic()
    while time.monotonic() - since < 45:
        ev = api.pages("/v3/events")[0]["items"]
        newest = ev[-1]["id"] if ev else 0
        if newest != last:
            last, since = newest, time.monotonic()
        time.sleep(3)
    counts = {}
    for name, path in [("machines", "/v3/machines"), ("apps", "/v3/apps"), ("pods", "/v3/apps/pods37/pods"),
                       ("history", "/v3/apps/hist37/history"), ("volumes", "/v3/volumes"), ("jobs", "/v3/jobs"),
                       ("runs", "/v3/runs"), ("secrets", "/v3/secrets"), ("tokens", "/v3/tokens"), ("webhooks", "/v3/webhooks"),
                       ("deliveries", "/v3/webhooks/wh01/deliveries"), ("events", "/v3/events"), ("certificates", "/v3/certificates")]:
        counts[name] = count(api, path)
    say("counts", json.dumps(counts))
    info = {"newest_event": last, "counts": counts, "run_ids": run_ids[:3], "load": open("/proc/loadavg").read().strip()}
    (work / "fixtures.json").write_text(json.dumps(info))
    say("quiet; newest event", last, "load", info["load"])


if __name__ == "__main__":
    main()
