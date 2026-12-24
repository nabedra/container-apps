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
  them (apps 28, jobs 25, tokens 27, secrets 24).

  Added for the second attempt (the first had 4 machines, 2 webhook deliveries and 10 daemon events):
  * webhook deliveries: a test CA is installed in the system trust store of the four machines and an HTTPS receiver
    (`receiver.py`, answers 200) runs in the client container, so that the webhook `wh01` (subscribed to `app.updated`)
    is delivered for each of the events that the redeploys cause and its delivery log holds one row per event;
  * daemon events: the daemon of machine 1 writes `daemon.stopping`, `daemon.started` and `daemon.ready` itself, so it is
    restarted (`systemctl restart nca`) until `nca events --daemon` lists 23 or more;
  * machines: 19 identities are enrolled against machine 1 with `POST /v3/join` (a worker join token with 19 uses, a
    certificate request of a fresh P-256 key and a made-up machine description for each), after everything else has
    settled; each is listed as `joining`.

It then waits until every app is ready, every run has finished and no event arrives for 45 s.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from lib import REGISTRY_IMAGE as IMG, SUBNET, say  # noqa: E402

N = int(os.environ.get("COR025_N", "23"))  # 23, the record's count; a smaller number only to shake the harness out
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


def install_receiver(work: Path):
    """A throwaway test CA, trusted by the system store of the four machines, and an HTTPS receiver at <subnet>.30:9443."""
    pki = work / "pki"
    pki.mkdir(exist_ok=True)

    def ssl_(*args):
        subprocess.run(["openssl", *args], cwd=pki, check=True, capture_output=True)
    ssl_("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
         "-days", "2", "-subj", "/CN=cor025-receiver-ca", "-addext", "basicConstraints=critical,CA:TRUE",
         "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    ssl_("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", "srv.key")
    ssl_("req", "-new", "-key", "srv.key", "-out", "srv.csr", "-subj", "/CN=cor025-receiver")
    (pki / "ext").write_text(f"subjectAltName=IP:{SUBNET}.30\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n")
    ssl_("x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.crt", "-days", "2",
         "-extfile", "ext")
    for m in ("m1", "m2", "m3", "m4"):
        c = lib.live.container(m)
        subprocess.run(["docker", "cp", str(pki / "ca.crt"), f"{c}:/usr/local/share/ca-certificates/cor025-receiver-ca.crt"], check=True, capture_output=True)
        subprocess.run(["docker", "exec", c, "update-ca-certificates"], check=True, capture_output=True)
    client = lib.live.container("client")
    subprocess.run(["docker", "exec", client, "sh", "-c", "rm -rf /tmp/cor025 /tmp/receiver.log /tmp/receiver.ready; mkdir -p /tmp/cor025"], check=True)
    for f in ("srv.crt", "srv.key"):
        subprocess.run(["docker", "cp", str(pki / f), f"{client}:/tmp/cor025/{f}"], check=True, capture_output=True)
    subprocess.run(["docker", "cp", str(HERE / "receiver.py"), f"{client}:/tmp/cor025/receiver.py"], check=True, capture_output=True)
    subprocess.run(["docker", "exec", "-d", client, "python3", "/tmp/cor025/receiver.py", "/tmp/cor025/srv.crt", "/tmp/cor025/srv.key"], check=True)
    for _ in range(30):
        if subprocess.run(["docker", "exec", client, "test", "-e", "/tmp/receiver.ready"], capture_output=True).returncode == 0:
            break
        time.sleep(1)
    else:
        raise SystemExit("the receiver did not start")
    say(f"receiver at {SUBNET}.30:9443; test CA in the system store of m1..m4")


def wait_cluster(api, secs=180):
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        try:
            ms = [m for m in api.pages("/v3/machines")[0]["items"] if m["address"].split(":")[0] in {f"{SUBNET}.1{i}" for i in (1, 2, 3, 4)}]
            if len(ms) == 4 and all(m["state"] == "active" for m in ms):
                return
        except Exception:
            pass
        time.sleep(3)
    raise SystemExit("the four machines are not active again")


def daemon_events(n_wanted):
    """Restart the daemon of machine 1 until `nca events --daemon` lists n_wanted events or more; returns the count."""
    count = 0
    for i in range(12):
        r = lib.machine_run("m1", ["events", "--daemon", "--json"])
        count = len(json.loads(r.text)["items"]) if r.rc == 0 else 0
        say(f"daemon events on m1: {count}")
        if count >= n_wanted:
            return count
        subprocess.run(["docker", "exec", lib.live.container("m1"), "systemctl", "restart", "nca"], check=True, capture_output=True, timeout=120)
        for _ in range(60):
            if lib.machine_run("m1", ["status", "--json"]).rc == 0:
                break
            time.sleep(2)
        time.sleep(5)
    raise SystemExit(f"only {count} daemon events after 12 restarts")


def enrol_identities(cli, api, work: Path, n: int):
    """n identities enrolled against machine 1 with `POST /v3/join`: listed as `joining`. Nothing of the answers is kept."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    import uuid
    ver = json.loads(ok(cli.run(["version", "--json"]), "version").text)["version"]
    inv = json.loads(ok(cli.run(["machine", "invite", "--role", "worker", "--max-uses", str(n), "--expires-in", "2h",
                                 "--label", "cor025=identity", "--json"]), "machine invite").text)
    d = work / "join"
    d.mkdir(exist_ok=True)
    os.chmod(d, 0o700)
    hdr = d / "headers"
    # the token `ncaj_<base64url of a JSON object>` carries the bearer that the join route wants
    tok = inv["value"]
    bearer = json.loads(base64.urlsafe_b64decode(tok[len("ncaj_"):] + "=" * (-len(tok) % 4)))["bearer"]
    hdr.write_text(f"Authorization: Bearer {bearer}\nX-NCA-API-Version: 3\nx-nca-daemon-version: {ver}\nContent-Type: application/json\n")
    os.chmod(hdr, 0o600)
    ids = []
    for i in range(1, n + 1):
        key = ec.generate_private_key(ec.SECP256R1())
        csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).sign(key, hashes.SHA256())
        ip = f"{SUBNET}.{200 + i}"
        body = {"install_id": str(uuid.uuid4()), "csr_pem": csr.public_bytes(serialization.Encoding.PEM).decode(),
                "info": {"hostname": f"cor025-id{i:02d}", "addresses": [ip], "advertise": f"{ip}:7400", "architecture": "x86_64",
                         "operating_system": "linux", "daemon_version": ver,
                         "capacity": {"cpu_milli": 2000, "memory_bytes": 3 << 30, "disk_bytes": 20 << 30, "gpu": 0},
                         "allocatable": {"cpu_milli": 1900, "memory_bytes": 2 << 30, "disk_bytes": 18 << 30, "gpu": 0},
                         "labels": {}, "cell": None, "ingress": False, "facts": {}, "reserve": {}}}
        bf = d / "body.json"
        bf.write_text(json.dumps(body))
        r = subprocess.run(["curl", "-s", "--cacert", str(api.ca), "-H", f"@{hdr}", "-X", "POST", "--data-binary", f"@{bf}", "-o", str(d / "answer"),
                            "-w", "%{http_code}", "--max-time", "60", f"{api.base}/v3/join"], capture_output=True, text=True)
        if r.stdout != "200":
            raise SystemExit(f"POST /v3/join #{i}: {r.stdout} {lib.redact((d / 'answer').read_text()[:200])}")
        ids.append(json.loads((d / "answer").read_text())["machine"])
        (d / "answer").unlink()
    bf.unlink()
    hdr.unlink()
    ms = api.pages("/v3/machines")[0]["items"]
    states = {}
    for m in ms:
        states[m["state"]] = states.get(m["state"], 0) + 1
    say(f"{n} identities enrolled; machines listed {len(ms)}; states {states}")
    return {"identities": ids, "machines_listed": len(ms), "states": states, "enrolled_at": time.time()}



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

    # the receiver that makes the delivery log of a webhook fill, and the daemon's own events
    install_receiver(work)
    wait_cluster(api)
    ev_daemon = daemon_events(N)
    wait_cluster(api)

    # secrets
    ok(cli.run(["secret", "set", "wk", "--value-stdin"], "whsec-cor025-0123456789"), "secret wk")
    for i in range(1, N + 1):
        ok(cli.run(["secret", "set", f"s{i:02d}", "--value-stdin"], f"value-{i:02d}"), f"secret s{i:02d}")
    say("secrets: wk + 23")

    # keep every local volume off machine 3: a machine that stores local volume slots cannot drain or leave, and the
    # state checks drain, leave and remove machine 3. Machines 1, 2 and 4 get `pool=core`; `pods23` requires it.
    ms = json.loads(ok(cli.run(["machines", "--json"]), "machines").text)["items"]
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
        # wh01 is subscribed to `app.updated`, which the 22 redeploys of hist23 and 3 of ticker cause: each is delivered
        # to the receiver (200) and its delivery log gets a row. The other webhooks wait for an event that nothing here
        # causes.
        res.append({"kind": "webhook", "spec": {"id": f"wh{i:02d}", "url": f"https://{SUBNET}.30:9443/hook",
                                                "events": ["app.updated" if i == 1 else "app.deleted"], "secret": {"secret": "wk"}}})
    res.append({"kind": "usage_webhook", "spec": {"url": f"https://{SUBNET}.30:9443/usage", "secret": {"secret": "wk"}, "every": 60000}})
    res.append({"kind": "machine_scale", "spec": {"min": 1, "max": 5}})
    f = work / "batch.json"
    f.write_text(json.dumps({"resources": res}))
    ok(cli.run(["deploy", "-f", str(f)]), "deploy batch")
    say(f"deployed {len(res)} declarations")

    # quotas: one on the label of every app (so it holds something), N - 2 on values nothing carries, and a `*` quota
    ok(cli.run(["quota", "set", "cor025=yes", "--cpu", "100", "--memory", "100Gi", "--pods", "1000"]), "quota cor025=yes")
    for i in range(1, N - 1):
        ok(cli.run(["quota", "set", f"cor025q=v{i:02d}", "--pods", str(i)]), f"quota v{i:02d}")
    ok(cli.run(["quota", "set", "cor025q=*", "--cpu", "0.5", "--memory", "512Mi"]), "quota *")
    say(f"quotas: {N}")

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

    # the delivery log of wh01: one row per delivered `app.updated` event; more redeploys of `ticker` (not `hist23`, whose
    # 23 revisions are a fixture) if the 25 so far did not all arrive
    def deliveries():
        return len(api.pages("/v3/webhooks/wh01/deliveries")[0]["items"])
    extra = 0
    deadline = time.monotonic() + 180
    while deliveries() < N and time.monotonic() < deadline:
        time.sleep(5)
    while deliveries() < N and extra < 6:
        extra += 1
        f.write_text(json.dumps({"resources": [app("ticker", env={"REV": str(4 + extra)}, command=[
            "sh", "-c", "i=0; while true; do i=$((i+1)); echo tick-$i; sleep 1; done"])]}))
        ok(cli.run(["deploy", "-f", str(f)]), f"ticker extra rev {extra}")
        time.sleep(20)
    say(f"wh01 deliveries: {deliveries()} (extra redeploys: {extra})")

    # identities on top of the 4 machines, so that the list holds N
    enrol = enrol_identities(cli, api, work, max(1, N - 4))
    last, since = None, time.monotonic()
    while time.monotonic() - since < 45:
        ev = api.pages("/v3/events")[0]["items"]
        newest = ev[-1]["id"] if ev else 0
        if newest != last:
            last, since = newest, time.monotonic()
        time.sleep(3)
    info = {"newest_event": last, "daemon_events_m1": ev_daemon, "enrol": enrol, "run_ids": run_ids[:3], "load": open("/proc/loadavg").read().strip()}
    (work / "fixtures.json").write_text(json.dumps(info))
    say("quiet; newest event", last, "load", info["load"])


if __name__ == "__main__":
    main()
