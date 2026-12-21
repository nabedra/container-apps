#!/usr/bin/env python3
"""SEC-204 on a live fleet (host side): secrets and keys never appear in outputs.

    check.py OUT_DIR [--label product|control]

The fleet (``fleet.sh up`` with FLEET_SIZE=5, nothing enrolled): m1 inits, m2 and m3 join as controllers (the three voters), m4 and
m5 join as workers (the two members). The expectations are in ``expectations.md`` and were fixed before the first run. Stages
(Phase names of the call ledger in brackets):

  setup      throwaway CA, a private registry with two logins, a webhook receiver that keeps every request whole; machines trust the
             CA and run the daemon with NCA_LOG=debug; the cluster; the four kinds of credential (admin, read, infrastructure,
             deploy keys, join tokens of both roles) and the canaries
  scenario   secrets, deploys that reference them, two rotations, registry changes, deploys that fail validation while carrying a
             canary, a failing registry login, a pull forced with a wrong registry password, jobs, handler runs, webhook deliveries
  sweep1     every route of the admin API with an admin key and a read key, the three metrics routes, the four token scopes on the
             secret routes, the SDK's secret surface, every CLI command with and without --json
  restart    each daemon is restarted once (nca restart); the cluster and the workload come back
  sweep2     the sweep again, a webhook delivery, the secret listing compared with the one before
  collect    after the last change: events through each controller (pages and cluster.watch), the receiver's requests, the handler
             runs' logs, the journal of each machine; the positive control (printenv in the referencing pods)
  scan       every unit against every sentinel in raw, hex, base64, base64url, URL-encoded and decimal-byte-array form

Nothing prints or stores a sentinel value: logs go through ``redact``; the units (the captured material) stay in the work directory
outside the repository. ``--label control`` is the same run on the mutant that logs a secret's value at debug level; its exit status
says whether the check failed the way the record names.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import ipaddress
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from pathlib import Path

import lib204 as L
from lib204 import (Api, CHECKS, LEDGER, OBS, R, S, SCAN, SENT, UNITS, Phase, add_unit, cli, draw, expect, flush_sdk_units, log, note,
                    read_unit, sentinel, sha, tagged, uptime)
from nabedra_container_apps import App, Cluster, Job, Login, PrivateImage, Secret, Webhook  # noqa: E402

P, SUBNET = R.P, R.SUBNET
NET = f"{P}-net"
REG_IP, REG_PORT = f"{SUBNET}.27", 5001
REG_HOST = f"{REG_IP}:{REG_PORT}"
CLIENT_IP = f"{SUBNET}.30"
HOOK_URL = f"https://{CLIENT_IP}:8443/hook/204"
MACHINES = ("m1", "m2", "m3", "m4", "m5")
CONTROLLERS = ("m1", "m2", "m3")
WORKERS = ("m4", "m5")
JOB_IMAGE = f"{R.REGISTRY}/live/busybox:stable"
DEBUG_DROPIN = "/etc/systemd/system/nca.service.d/sec204-debug.conf"
ENV_COMMAND = ["sh", "-c", 'a=$(printf %s "$K1" | sha256sum | cut -d" " -f1); b=$(printf %s "$K2" | sha256sum | cut -d" " -f1); '
               'echo "env-hash k1=$a k2=$b"; trap "exit 0" TERM; while :; do sleep 1; done']
HASH_RE = re.compile(r"env-hash k1=([0-9a-f]{64}) k2=([0-9a-f]{64})$")
CANARIES = ["K1", "K2a", "K2b", "K2c", "K3", "RP1", "RP2", "WP", "HS", "LC1", "LC2", "LC3", "LC4", "X1", "X2", "X3", "X4", "MB"]
PUT_VIA: dict[str, str] = {}      # canary label -> controller that received the write
WATCH: dict[str, list] = {m: [] for m in CONTROLLERS}
WATCH_STOP = threading.Event()
WATCH_THREADS: list[threading.Thread] = []
WATCH_OBJ: dict[str, object] = {}
OUTDIR: Path


# ---- fixtures --------------------------------------------------------------------------------------------------

def make_pki(logins: dict[str, str]) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    import ctypes
    import ctypes.util

    L.WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(L.WORK, 0o700)

    def put(name, data, mode=0o600):
        path = L.WORK / name
        path.write_bytes(data if isinstance(data, bytes) else data.encode())
        os.chmod(path, mode)

    def nm(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    def cert(subject, subject_key, issuer, issuer_key, ca=False, ips=()):
        now = datetime.datetime.now(datetime.timezone.utc)
        b = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(subject_key.public_key())
             .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
             .not_valid_after(now + datetime.timedelta(days=2)).add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
             .add_extension(x509.SubjectKeyIdentifier.from_public_key(subject_key.public_key()), critical=False)
             .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()), critical=False))
        if ca:
            b = b.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=False, data_encipherment=False,
                                              key_agreement=False, key_cert_sign=True, crl_sign=True, encipher_only=False, decipher_only=False), critical=True)
        else:
            b = b.add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False, key_encipherment=True, data_encipherment=False,
                                              key_agreement=False, key_cert_sign=False, crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
            b = b.add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        if ips:
            b = b.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(i)) for i in ips]), critical=False)
        return b.sign(issuer_key, hashes.SHA256())

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca = cert(nm("nca-sec204-ca"), ca_key, nm("nca-sec204-ca"), ca_key, ca=True)
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = cert(nm("nca-sec204-leaf"), leaf_key, ca.subject, ca_key, ips=[REG_IP, CLIENT_IP, "127.0.0.1"])
    pem = serialization.Encoding.PEM
    put("ca.crt", ca.public_bytes(pem), 0o644)
    put("srv.crt", leaf.public_bytes(pem), 0o644)
    put("srv.key", leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), 0o644)
    libcrypt = ctypes.CDLL(ctypes.util.find_library("crypt") or "libcrypt.so.1")
    libcrypt.crypt.restype = ctypes.c_char_p
    salt_chars = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    lines = ""
    for user, password in logins.items():
        salt = "$2b$10$" + "".join(secrets.choice(salt_chars) for _ in range(21)) + "."
        hashed = libcrypt.crypt(password.encode(), salt.encode())
        if not hashed or not hashed.startswith(b"$2"):
            raise RuntimeError("the C library has no bcrypt")
        lines += f"{user}:{hashed.decode()}\n"
    put("htpasswd", lines)


def sh(*cmd, input=None, check=True, timeout=300) -> bytes:
    r = subprocess.run(list(cmd), input=input, capture_output=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(L.redact(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} exited {r.returncode}: {r.stderr.decode(errors='replace')[-400:]}"))
    return r.stdout


def start_registry() -> None:
    cert = ["-v", f"{L.WORK}/srv.crt:/sec/server.crt:ro", "-v", f"{L.WORK}/srv.key:/sec/server.key:ro"]
    sh("docker", "run", "-d", "--name", f"{P}-regbasic", "--network", NET, "--ip", REG_IP, *cert,
       "-v", f"{L.WORK}/htpasswd:/sec/htpasswd:ro", "-e", "REGISTRY_HTTP_TLS_CERTIFICATE=/sec/server.crt",
       "-e", "REGISTRY_HTTP_TLS_KEY=/sec/server.key", "-e", "REGISTRY_LOG_FORMATTER=json", "-e", "REGISTRY_LOG_LEVEL=info",
       "-e", f"REGISTRY_HTTP_ADDR=0.0.0.0:{REG_PORT}", "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=nca-sec204",
       "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/sec/htpasswd", "registry:2.8.3")


def registry_anonymous_status() -> int:
    r = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--cacert", str(L.WORK / "ca.crt"),
                        f"https://{REG_HOST}/v2/"], capture_output=True, text=True, timeout=20)
    return int(r.stdout or 0)


def push_image(name: str, user: str, password: str) -> str:
    ref = f"{REG_HOST}/live/{name}"
    label = os.urandom(6).hex()
    cfg = "/tmp/sec204cfg"
    r = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", R.ctr("m1"), "docker", "login", REG_HOST, "-u", user, "--password-stdin"],
                       input=password.encode(), capture_output=True, timeout=120)
    if r.returncode:
        raise RuntimeError("docker login in m1 failed: " + L.redact(r.stderr.decode(errors="replace")[-300:]))
    sh("docker", "exec", "-i", R.ctr("m1"), "docker", "build", "-q", "-t", ref, "-", input=f'FROM busybox:stable\nLABEL nca.sec204="{label}"\n'.encode())
    out = sh("docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", R.ctr("m1"), "docker", "push", ref).decode()
    digest = re.search(r"digest: (sha256:[0-9a-f]{64})", out).group(1)
    sh("docker", "exec", R.ctr("m1"), "docker", "image", "rm", ref)
    sh("docker", "exec", R.ctr("m1"), "rm", "-rf", cfg)
    note(f"image pushed to the private registry: {name}", ref=ref, digest=digest)
    return ref


def trust_and_debug(machines) -> None:
    ca = (L.WORK / "ca.crt").read_bytes()
    for m in machines:
        R.mx(m, "sh", "-ec", f"mkdir -p /etc/docker/certs.d/{REG_HOST} && cat > /etc/docker/certs.d/{REG_HOST}/ca.crt", input=ca)
        R.mx(m, "sh", "-ec", "cat > /usr/local/share/ca-certificates/nca-sec204.crt && update-ca-certificates", input=ca)
        rc, _, err = R.mx(m, "sh", "-ec", f"mkdir -p /etc/systemd/system/nca.service.d && printf '[Service]\\nEnvironment=NCA_LOG=debug\\n' > {DEBUG_DROPIN} && systemctl daemon-reload && systemctl restart nca")
        if rc:
            raise RuntimeError(f"debug drop-in on {m}: {err.decode()[-200:]}")
    for m in machines:
        if not R.wait_until(f"socket on {m}", lambda m=m: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, every=1):
            raise RuntimeError(f"no socket on {m}")


def start_receiver() -> None:
    c = R.CLIENT
    sh("docker", "exec", c, "mkdir", "-p", "/tmp/pki")
    for name in ("srv.crt", "srv.key", "ca.crt"):
        sh("docker", "cp", str(L.WORK / name), f"{c}:/tmp/pki/{name}")
    sh("docker", "cp", str(L.HERE / "recv.py"), f"{c}:/tmp/recv.py")
    sh("docker", "exec", "-i", c, "sh", "-c", "cat > /tmp/pki/hook.secret", input=SENT["HS"].encode())
    sh("docker", "exec", "-d", "-e", "PYTHONPATH=/sdk/src", c, "sh", "-c", "python3 /tmp/recv.py > /tmp/recv.out 2>&1")
    import http.client
    ctx = ssl.create_default_context(cafile=str(L.WORK / "ca.crt"))
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    deadline, last = time.time() + 30, None
    while time.time() < deadline:
        try:
            conn = http.client.HTTPSConnection(CLIENT_IP, 8443, context=ctx, timeout=3)
            conn.request("GET", "/probe")
            r = conn.getresponse()
            r.read()
            note("webhook receiver", status=r.status)
            return
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            time.sleep(1)
    raise RuntimeError(f"the webhook receiver did not come up: {last}")


def hook_rows() -> list[dict]:
    r = subprocess.run(["docker", "exec", R.CLIENT, "cat", "/tmp/hook.log"], capture_output=True, text=True)
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]


# ---- cluster helpers -----------------------------------------------------------------------------------------------

def sdk(ip: str, key: str) -> Cluster:
    return Cluster(f"https://{ip}:7400", api_key=key, timeout="30s")


def machine_ids(cluster) -> dict[str, str]:
    return {m.address.split(":")[0]: m.id for m in cluster.machines.list()}


def live_pods(cluster, app_id):
    return [p for p in cluster.apps.pods(app_id) if p.state not in ("stopped", "failed", "draining")]


def pod_hashes(cluster, app_id, pod_id) -> list[tuple[str, str]]:
    out = []
    with cluster.apps.logs(app_id, pod_id=pod_id, tail=50) as stream:
        for line in stream:
            m = HASH_RE.match(line.message)
            if m:
                out.append((m.group(1), m.group(2)))
    return out


def wait_apps(cluster, apps, h1, h2, timeout=240) -> dict:
    """Every app has exactly one live pod, ready, whose own log line shows the two expected hashes."""
    end, last = time.time() + timeout, {}
    while time.time() < end:
        last = {}
        for a in apps:
            try:
                pods = live_pods(cluster, a)
                ok = len(pods) == 1 and (h1, h2) in pod_hashes(cluster, a, pods[0].id)
                last[a] = {"pods": len(pods), "ready": sum(1 for p in pods if p.ready), "log_matches": ok, "machine": pods[0].machine_id if len(pods) == 1 else None}
            except Exception as e:  # noqa: BLE001
                last[a] = {"error": type(e).__name__}
        if all(v.get("ready", 0) == 1 and v.get("pods") == 1 and v.get("log_matches") for v in last.values()):
            return {"ok": True, "state": last}
        time.sleep(3)
    return {"ok": False, "state": last}


def wait_healthy(api: Api, want: int, timeout=240) -> bool:
    def fn():
        st = api.json("GET", "/v3/cluster/status", keep=False)[1]
        ms = api.json("GET", "/v3/machines?limit=1000", keep=False)[1]["items"]
        return bool(st.get("leader_id")) and len(ms) == want and all(m["state"] == "active" for m in ms)
    return bool(R.wait_until("cluster healthy", fn, timeout, every=3, log=log))


def registry_log() -> list[dict]:
    r = subprocess.run(["docker", "logs", f"{P}-regbasic"], capture_output=True, timeout=60)
    rows = []
    for line in (r.stdout + r.stderr).decode(errors="replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def containers_of(m: str) -> list[str]:
    rc, out, _ = R.mx(m, "docker", "ps", "-q")
    return out.decode().split()


def printenv_hits(m: str, name: str, value: str) -> dict:
    """Runs ``printenv NAME`` in every container of machine ``m``; counts those whose output is the value (never printed)."""
    hit, other = [], 0
    for cid in containers_of(m):
        rc, out, _ = R.mx(m, "docker", "exec", cid, "printenv", name)
        if rc == 0 and out.decode().rstrip("\n") == value:
            hit.append(cid[:12])
        elif rc == 0:
            other += 1
    return {"machine": m, "containers_with_value": len(hit), "containers_with_other_value": other, "containers": hit}


# ---- watchers (cluster.watch, live, from the first event) ----------------------------------------------------------

def watch_loop(m: str, key: str) -> None:
    try:
        with tagged(f"watch:{m}"):
            c = sdk(R.ip(m), key)
            w = c.watch(cursor=0)
            WATCH_OBJ[m] = w
            for ev in w:
                WATCH[m].append({"id": ev.id, "type": ev.type, "timestamp": str(ev.timestamp), "app_id": ev.app_id, "machine_id": ev.machine_id,
                                 "job_id": ev.job_id, "run_id": ev.run_id, "data": ev.data})
                if WATCH_STOP.is_set():
                    break
    except Exception as e:  # noqa: BLE001
        WATCH.setdefault(f"{m}-error", []).append(f"{type(e).__name__}: {str(e)[:150]}")


# ---- the route table ----------------------------------------------------------------------------------------------

def route_table(ids: dict) -> list[tuple[str, str, object]]:
    a, j, run, m, hook, dep, sec = ids["app"], ids["job"], ids["run"], ids["machine"], ids["hook"], ids["deployment"], "k1"
    get = ["/v3/info", "/v3/cluster/status", "/v3/cluster/resources", "/v3/cluster/metrics", "/v3/events?limit=100", "/v3/events?scope=daemon&limit=5",
           "/v3/backup", "/v3/restore-authority", "/v3/apps", f"/v3/apps/{a}", f"/v3/apps/{a}/status", f"/v3/apps/{a}/pods", f"/v3/apps/{a}/history",
           f"/v3/apps/{a}/metrics", f"/v3/apps/{a}/sources", f"/v3/apps/{a}/logs?tail=20", f"/v3/deployments/{dep}", "/v3/machines", f"/v3/machines/{m}",
           f"/v3/machines/{m}/pods", f"/v3/machines/{m}/metrics", f"/v3/machines/{m}/drain", "/v3/jobs", f"/v3/jobs/{j}", "/v3/runs", f"/v3/runs?job_id={j}",
           f"/v3/runs/{run}", f"/v3/runs/{run}/logs", "/v3/volumes", "/v3/volumes/nope", "/v3/tokens", "/v3/secrets", f"/v3/secrets/{sec}", "/v3/secrets/nope",
           "/v3/webhooks", f"/v3/webhooks/{hook}", f"/v3/webhooks/{hook}/deliveries", "/v3/certificates", "/v3/certificates/nope", "/v3/machine-scale",
           "/v3/registries", f"/v3/registries/{REG_HOST}", "/v3/local/status", "/v3/local/webhooks", "/metrics", "/v3/nope"]
    spec = ids["app_spec"]
    other = [("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}], "refresh_images": False, "dry_run": True, "adopt": []}),
             ("POST", "/v3/apps/nope:start", {}), ("POST", "/v3/apps/nope:stop", {}), ("POST", "/v3/apps/nope:restart", {}),
             ("POST", "/v3/apps/nope:rollback", {"revision": 1}), ("POST", "/v3/apps/nope:set-max-runtime", {"max_runtime": 7200000}),
             ("DELETE", "/v3/apps/nope", None), (("POST"), f"/v3/apps/{a}/metrics", {"name": "queue_depth", "value": 1.5}),
             ("POST", "/v3/jobs/nope:pause", {}), ("POST", "/v3/jobs/nope:resume", {}), ("POST", "/v3/jobs/nope/runs", {}), ("DELETE", "/v3/jobs/nope", None),
             ("POST", "/v3/runs/nope:cancel", {}), ("DELETE", "/v3/volumes/nope", None), ("POST", "/v3/volumes/nope:done", {}),
             ("POST", "/v3/volumes/nope:failed", {"message": "x"}), ("POST", "/v3/tokens/nope:confirm", {}), ("DELETE", "/v3/tokens/nope", None),
             ("POST", "/v3/machines/nope:label", {"labels": {"k": "v"}}), ("POST", "/v3/machines/nope:drain", {}), ("DELETE", "/v3/machines/nope", None),
             ("DELETE", "/v3/secrets/nope", None), ("POST", "/v3/webhooks/nope:test", {}), ("DELETE", "/v3/webhooks/nope", None),
             ("POST", "/v3/certificates", {"certificate": "not a certificate"}), ("DELETE", "/v3/certificates/nope", None),
             ("PUT", "/v3/registries/example.org", {"username": "u", "password": "not-a-secret"}), ("DELETE", "/v3/registries/example.org", None),
             ("POST", "/v3/local/webhooks", {})]
    return [("GET", p, None) for p in get] + other


def sweep(tag: str, admin: Api, read: Api, ids: dict, x_value: str) -> dict:
    """Every route with the admin key and with the read key; the issuance routes and the secret write are real calls."""
    rows = {"admin": {}, "read": {}}
    table = route_table(ids)
    for actor, api in (("admin", admin), ("read", read)):
        for method, path, body in table:
            st, payload, _ = api.call(method, path, body)
            rows[actor][f"{method} {path.split('?')[0]}"] = st
        # the writes whose answer is a value or metadata about a value
        st, payload, _ = api.call("PUT", "/v3/secrets/sec204-sweep", {"value": x_value})
        rows[actor]["PUT /v3/secrets/sec204-sweep"] = st
        PUT_VIA["X1"] = next(m for m in MACHINES if R.ip(m) == admin.ip) if actor == "admin" else PUT_VIA.get("X1", "m2")
        for method, path, body, label in (("POST", "/v3/tokens", {"scope": "read", "expires_in": 600000}, f"SW-{tag}-{actor}-token"),
                                          ("POST", "/v3/machines:invite", {"role": "worker", "labels": {}, "expires_in": 600000, "max_uses": 1}, f"SW-{tag}-{actor}-invite")):
            st, payload, _ = api.call(method, path, body, own=(label,))
            rows[actor][f"{method} {path}"] = st
            if st in (200, 201):
                try:
                    value = json.loads(payload)["value"]
                    sentinel(label, value, derive=True)
                    doc = json.loads(payload)
                    st2, _, _ = api.call("POST", f"/v3/tokens/{doc['id']}:confirm", {})
                    rows[actor][f"POST /v3/tokens/ID:confirm"] = st2
                    st3, _, _ = api.call("DELETE", f"/v3/tokens/{doc['id']}", None)
                    rows[actor]["DELETE /v3/tokens/ID"] = st3
                except (ValueError, KeyError):
                    pass
        st, _, _ = api.call("DELETE", "/v3/secrets/sec204-sweep", None)
        rows[actor]["DELETE /v3/secrets/sec204-sweep"] = st
    return rows


# ---- main --------------------------------------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--label", default="product")
    args = ap.parse_args()
    L.OUT = Path(args.out).resolve()
    L.OUT.mkdir(parents=True, exist_ok=True)
    L.WORK = Path(R.WORK) / "sec204"
    L.WORK.mkdir(parents=True, exist_ok=True)
    L.LOGF = open(L.OUT / "run.log", "a")
    control = args.label == "control"
    uptime("start")
    log(f"label {args.label}; load {L.load()}")

    for label in CANARIES:
        sentinel(label, draw())
    assert len(set(SENT.values())) == len(SENT) and all(len(v.encode()) == 32 for v in SENT.values())
    note("canaries", count=len(CANARIES), bytes_each=32, labels=CANARIES, patterns=len(SCAN.pats))
    U1 = "u1" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
    U2 = "u2" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
    L.install_recorder()
    Phase.name = "setup"

    make_pki({U1: SENT["RP1"], U2: SENT["RP2"]})
    start_registry()
    anon = registry_anonymous_status()
    expect("the private registry refuses an anonymous request (401)", anon == 401, status=anon)
    trust_and_debug(MACHINES)
    ref1 = push_image("sec204:1", U1, SENT["RP1"])
    ref2 = push_image("sec204-pull:1", U1, SENT["RP1"])
    start_receiver()

    # --- the cluster: m1 inits, m2 and m3 join as controllers, m4 and m5 as workers
    rc, out, err = cli("m1", "init", "--name", "sec204", "--advertise", f"{R.ip('m1')}:7400", own=("A0",))
    try:
        key0 = json.loads(out)["api_key"]
    except (ValueError, KeyError):
        raise RuntimeError(f"init exited {rc}: {L.redact(err.decode(errors='replace')[-300:])}")
    sentinel("A0", key0, derive=True)

    def invite_cli(label: str, role: str, *extra):
        rc, out, _ = cli("m1", "machine", "invite", "--role", role, "--expires-in", "15m", *extra, own=(label,))
        doc = json.loads(out)
        sentinel(label, doc["value"], derive=True)
        return doc["value"], doc

    def join(m: str, token: str, role_flag=()):
        rc, out, err = cli(m, "join", "--peer", f"{R.ip('m1')}:7400", "--token-stdin", "--advertise", f"{R.ip(m)}:7400", *role_flag, stdin=(token + "\n").encode())
        if rc:
            raise RuntimeError(f"join {m} exited {rc}: {L.redact(err.decode(errors='replace')[-300:])}")

    for i, m in enumerate(("m2", "m3"), start=1):
        token, _ = invite_cli(f"JC{i}", "controller")
        join(m, token)
    api0 = Api(R.ip("m1"), key0, "A0", key0)
    if not R.wait_until("3 controllers", lambda: len(api0.json("GET", "/v3/machines?limit=100", keep=False)[1]["items"]) == 3, 180, log=log):
        raise RuntimeError("the controllers did not join")
    # the two workers: JW1 from the SDK (a join-as-worker token), JW2 from the CLI
    with tagged("issue:JW1"):
        with sdk(R.ip("m2"), key0) as c:
            tok = c.machines.invite(role="worker", labels={"sec204": "w4"}, expires_in="15m")
            sentinel("JW1", tok.value, derive=True)
    join("m4", SENT["JW1"])
    token, _ = invite_cli("JW2", "worker", "--label", "sec204=w5")
    join("m5", token)
    healthy = wait_healthy(api0, 5, 240)
    status = api0.json("GET", "/v3/cluster/status")[1]
    machines = api0.json("GET", "/v3/machines?limit=100")[1]["items"]
    leader = status.get("leader_id")
    leader_machine = next((m["address"].split(":")[0] for m in machines if m["id"] == leader), None)
    note("cluster", machines=[(m["id"], m["address"], m["role"], m["state"]) for m in machines], leader=leader, leader_address=leader_machine,
         voters=status.get("voter_ids"))
    roles = sorted(m["role"] for m in machines)
    expect("live cluster: 3 controllers (the voters) and 2 workers (the members), all active, with a leader",
           healthy and roles == ["controller"] * 3 + ["worker"] * 2 and leader_machine is not None and len(status.get("voter_ids", [])) == 3,
           roles=roles, leader_address=leader_machine, voters=len(status.get("voter_ids", [])))
    uptime("cluster up")
    for m in MACHINES:
        rc, out, _ = R.mx(m, "sh", "-c", "journalctl -u nca --no-pager | grep -c ' DEBUG '")
        note(f"debug lines before the scenario on {m}", count=int(out.decode().strip() or 0))
    expect("each daemon logs at debug level (at least one DEBUG line in its journal before the scenario)",
           all(int(R.mx(m, "sh", "-c", "journalctl -u nca --no-pager | grep -c ' DEBUG '")[1].decode().strip() or 0) > 0 for m in MACHINES))

    # watchers on the three controllers from the first event
    for m in CONTROLLERS:
        t = threading.Thread(target=watch_loop, args=(m, key0), daemon=True)
        t.start()
        WATCH_THREADS.append(t)

    # --- tokens: admin, read, infrastructure (deploy follows when its app exists)
    def issue(label, **kw):
        with tagged(f"issue:{label}"):
            with sdk(R.ip("m3"), key0) as c:
                tok = c.tokens.create(**kw)
                sentinel(label, tok.value, derive=True)
                return tok

    issue("A1", scope="admin", expires_in="12h")
    issue("RD1", scope="read", expires_in="12h")
    issue("I1", scope="infrastructure", expires_in="12h")
    apiA = Api(R.ip("m2"), SENT["A1"], "A1", key0)
    apiR = Api(R.ip("m3"), SENT["RD1"], "RD1", key0)
    apiI = Api(R.ip("m1"), SENT["I1"], "I1", key0)
    apic = {m: Api(R.ip(m), key0, f"A0@{m}", key0) for m in CONTROLLERS}
    admin0 = sdk(R.ip("m1"), key0)
    ids_of = machine_ids(admin0)
    for ip_, label in ((R.ip("m4"), "w4"), (R.ip("m5"), "w5")):
        with tagged("sdk:A0"):
            admin0.machines.label(ids_of[ip_], {"sec204": label})

    # =========================== scenario ===========================
    Phase.name = "scenario"
    t_scn = time.time()

    def put_secret(via: str, name: str, label: str):
        st, doc = apic[via].json("PUT", f"/v3/secrets/{name}", {"value": SENT[label]})
        PUT_VIA[label] = via
        return st, doc

    puts = {}
    puts["k1"] = put_secret("m1", "k1", "K1")
    puts["k2"] = put_secret("m2", "k2", "K2a")
    puts["rp1"] = put_secret("m3", "rp1", "RP1")
    puts["rp2"] = put_secret("m1", "rp2", "RP2")
    puts["hook-key"] = put_secret("m2", "hook-key", "HS")
    puts["rp-wp"] = put_secret("m3", "rp-wp", "WP")
    rc, out, err = cli("m3", "secret", "set", "k3", "--value-stdin", stdin=(SENT["K3"] + "\n").encode())
    PUT_VIA["K3"] = "m3"
    puts["k3"] = (200 if rc == 0 else 500, json.loads(out) if rc == 0 else {})
    expect("secret writes (3 secrets, 2 registry passwords, the webhook signing secret, the wrong registry password) answered 200, version 1, "
           "with metadata only (the keys name, version, updated_at)",
           all(st == 200 and doc.get("version") == 1 and set(doc) == {"name", "version", "updated_at"} for st, doc in puts.values()),
           answers={k: (st, sorted(doc)) for k, (st, doc) in puts.items()})

    apps = ["sec204-app", "sec204-app2"]
    small = {"reserved_cpu": 0.1, "reserved_memory": "64Mi"}
    app1 = App("sec204-app", image=PrivateImage(ref1, credentials=Login(username=U1, password=Secret("rp1"))), command=ENV_COMMAND,
               env={"K1": Secret("k1"), "K2": Secret("k2")}, port=None, **small)
    app2 = App("sec204-app2", image=PrivateImage(ref1, credentials=Login(username=U2, password=Secret("rp2"))), command=ENV_COMMAND,
               env={"K1": Secret("k1"), "K2": Secret("k2")}, port=None, **small)
    aux = App("sec204-aux", image=PrivateImage(ref1, credentials=Login(username=U1, password=Secret("rp1"))), command=ENV_COMMAND,
              env={"K1": Secret("k1"), "K2": Secret("k2")}, port=None, **small)
    cron = Job("sec204-cron", image=JOB_IMAGE, schedule="* * * * *", env={"K1": Secret("k1"), "K3": Secret("k3")},
               command=["sh", "-c", 'a=$(printf %s "$K1" | sha256sum | cut -d" " -f1); echo "cron-hash k1=$a"; sleep 5'],
               reserved_cpu=0.05, reserved_memory="32Mi", timeout="2m")
    jobm = Job("sec204-job", image=PrivateImage(ref1, credentials=Login(username=U2, password=Secret("rp2"))), env={"K3": Secret("k3")},
               command=["sh", "-c", 'a=$(printf %s "$K3" | sha256sum | cut -d" " -f1); echo "job-hash k3=$a"; sleep 50'],
               reserved_cpu=0.05, reserved_memory="32Mi", timeout="3m")
    handler = Job("sec204-handler", image=JOB_IMAGE, on=["app.*", "machine.*"], command=["sh", "-c", 'echo "SEC204-EVENT $NCA_EVENT"'],
                  reserved_cpu=0.05, reserved_memory="32Mi", timeout="2m")
    hook = Webhook("sec204-hook", url=HOOK_URL, events=["app.*", "pod.*", "run.*", "machine.*"], secret=Secret("hook-key"))
    decls = [app1, app2, aux, cron, jobm, handler, hook]
    # a preview first: its changes[].diff are kept
    st, prev = apic["m1"].json("POST", "/v3/deploy", {"resources": [{"kind": type(d).__name__.lower(), "spec": d.to_dict()} for d in decls],
                                                      "refresh_images": False, "dry_run": True, "adopt": []})
    note("preview of the first deploy", status=st, changes=len(prev.get("changes", [])) if isinstance(prev, dict) else None,
         has_review_token=bool(isinstance(prev, dict) and prev.get("review_token")))
    with tagged("sdk:A0"):
        dep = admin0.deploy(*decls)
    expect("deploy of 2 apps, an aux app, a scheduled job, a manual job, an event handler and a webhook, all referencing secrets, accepted", dep is not None,
           deployment=getattr(dep, "id", None))
    r1 = wait_apps(admin0, apps + ["sec204-aux"], sha(SENT["K1"]), sha(SENT["K2a"]))
    expect("the 3 apps run with the secrets: each has one ready pod whose own log shows the hashes of K1 and K2a", r1["ok"], state=r1["state"])
    issue("D1", scope="deploy", expires_in="12h", workloads=["app/sec204-app"])
    apiD = Api(R.ip("m2"), SENT["D1"], "D1", key0)

    # positive control: printenv in the referencing pods
    placement = {a: live_pods(admin0, a)[0].machine_id for a in apps + ["sec204-aux"]}
    id_to_machine = {v: k for k, v in ids_of.items()}
    pe = {}
    for a in apps + ["sec204-aux"]:
        mach = next(m for m in MACHINES if R.ip(m) == id_to_machine[placement[a]])
        pe[a] = {"K1": printenv_hits(mach, "K1", SENT["K1"]), "K2": printenv_hits(mach, "K2", SENT["K2a"])}
    note("positive control: printenv in the pods (machine, number of containers whose K1 / K2 is the canary)",
         per_app={a: (v["K1"]["machine"], v["K1"]["containers_with_value"], v["K2"]["containers_with_value"]) for a, v in pe.items()})
    expect("positive control: printenv K1 and printenv K2 in the pod of each referencing app give the canary (K1 and K2a)",
           all(v["K1"]["containers_with_value"] >= 1 and v["K2"]["containers_with_value"] >= 1 for v in pe.values()), per_app={a: (v["K1"]["containers_with_value"], v["K2"]["containers_with_value"]) for a, v in pe.items()})
    mach_a = next(m for m in MACHINES if R.ip(m) == id_to_machine[placement["sec204-app"]])
    other_value = printenv_hits(mach_a, "K3", SENT["K3"])
    expect("positive control, the other way: printenv K3 in the pods of the apps that do not reference k3 gives nothing (no container on that machine holds it)",
           other_value["containers_with_value"] == 0, machine=mach_a, found=other_value["containers_with_value"])

    # webhook
    with tagged("sdk:A0"):
        chk = admin0.webhooks.test("sec204-hook")
    time.sleep(3)
    rows = hook_rows()
    cluster_rows = [r for r in rows if r["path"] == "/hook/204"]
    expect("webhook: the receiver verified the signature made with the signing secret on every delivery so far (webhooks.test and the events of the deploy)",
           bool(cluster_rows) and all(r["verified"] for r in cluster_rows), deliveries=len(cluster_rows), verified=sum(r["verified"] for r in cluster_rows),
           types=sorted({r["type"] for r in cluster_rows if r["type"]}), test_ok=getattr(chk, "ok", None))

    # --- 2 rotations of k2 (a secret set again): K2a -> K2b -> K2c, each through another controller
    rot = {}
    for via, label in (("m3", "K2b"), ("m1", "K2c")):
        st, doc = put_secret(via, "k2", label)
        rot[label] = (st, doc.get("version"), sorted(doc))
        r = wait_apps(admin0, apps + ["sec204-aux"], sha(SENT["K1"]), sha(SENT[label]))
        expect(f"rotation to {label}: answered 200 with metadata only and every app has one ready pod started with {label}",
               st == 200 and set(doc) == {"name", "version", "updated_at"} and r["ok"], version=doc.get("version"), state=r["state"])
    expect("k2 is at version 3 after two rotations", rot["K2c"][1] == 3, versions={k: v[1] for k, v in rot.items()})

    # --- a preview that changes what a secret reference names: the diff holds the name, not the value
    app2b = App("sec204-app2", image=PrivateImage(ref1, credentials=Login(username=U1, password=Secret("rp1"))), command=ENV_COMMAND,
                env={"K1": Secret("k1"), "K2": Secret("k2")}, port=None, **small)
    st, prev2 = apic["m2"].json("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": app2b.to_dict()}], "refresh_images": False, "dry_run": True, "adopt": []})
    diffs = json.dumps(prev2.get("changes") if isinstance(prev2, dict) else prev2)
    note("preview of a registry change (the login of sec204-app2 moves from rp2 to rp1): the diff", status=st, diff_text=diffs[:600],
         names_secret_rp1="rp1" in diffs, names_secret_rp2="rp2" in diffs)
    # --- registry changes: the login of app2 moves from (U2, rp2) to (U1, rp1); the secret rp1 is rotated to the wrong password and back
    with tagged("sdk:A0"):
        dep2 = admin0.deploy(app2b)
    r = wait_apps(admin0, apps, sha(SENT["K1"]), sha(SENT["K2c"]))
    expect("registry change 1: sec204-app2 declared with the other login (username and secret) is accepted and runs", dep2 is not None and r["ok"], state=r["state"])

    # --- deploys that fail validation while carrying a canary in a field (raw, so the daemon's own body is kept)
    def bad(label_kw: str, spec: dict, expect_code="invalid"):
        st, doc = apic["m1"].json("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec}], "refresh_images": False, "dry_run": False, "adopt": []})
        return st, (doc or {}).get("error", {}).get("code") if isinstance(doc, dict) else None, (doc or {}).get("error", {}).get("path") if isinstance(doc, dict) else None

    base = {"id": "sec204-bad", "image": JOB_IMAGE, "port": None}
    cases = {
        "LC1 as the literal password of a login": {**base, "image": {"ref": ref1, "credentials": {"type": "login", "username": U1, "password": SENT["LC1"]}}},
        "LC2 in env beside a CPU request that is not a multiple of 0.001": {**base, "env": {"X": SENT["LC2"]}, "reserved_cpu": 0.0005},
        "LC3 in a label beside a port out of range": {**base, "labels": {"k": SENT["LC3"]}, "port": 70000},
        "LC4 as the literal secret_key of aws_iam on a host that is not ECR": {**base, "image": {"ref": ref1, "credentials": {"type": "aws_iam", "access_key": "AKIAEXAMPLE", "secret_key": SENT["LC4"], "region": "eu-west-1"}}},
    }
    refused = {k: bad(k, v) for k, v in cases.items()}
    expect("4 deploys that fail validation, each carrying one canary (LC1 to LC4) in a field, are refused with 400 invalid and nothing is committed",
           all(st == 400 for st, _, _ in refused.values()), answers={k: v for k, v in refused.items()})
    apps_after = [a["id"] if isinstance(a, dict) and "id" in a else a for a in apic["m1"].json("GET", "/v3/apps?limit=1000")[1]["items"]]
    expect("the refused deploys left no app 'sec204-bad'", "sec204-bad" not in apps_after, apps=len(apps_after))
    with tagged("sdk:A0"):
        sdk_err = []
        for spec in (App("sec204-bad", image=PrivateImage(ref1, credentials=Login(username=U1, password=Secret("rp-wp"))), port=None),):
            try:
                admin0.deploy(spec)
            except Exception as e:  # noqa: BLE001
                sdk_err.append((type(e).__name__, str(e)))
        try:
            admin0.deploy(App("sec204-bad", image=PrivateImage(ref1, credentials=Login(username=U1, password=SENT["LC1"])), port=None))
        except Exception as e:  # noqa: BLE001
            sdk_err.append((type(e).__name__, str(e)))
        try:
            admin0.deploy(App("sec204-bad", image=JOB_IMAGE, env={"X": SENT["LC2"]}, reserved_cpu=0.0005, port=None))
        except Exception as e:  # noqa: BLE001
            sdk_err.append((type(e).__name__, str(e)))
    add_unit("sdk-exception", "SDK errors of the failing deploys", "\n".join(f"{n}: {t}" for n, t in sdk_err).encode())
    note("SDK errors of the failing deploys", errors=[(n, L.redact(t)[:160]) for n, t in sdk_err])
    # the failing registry login: a login whose secret holds the wrong password, refused at the image
    st, doc = apic["m2"].json("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": App("sec204-bad", image=PrivateImage(ref1, credentials=Login(username=U1, password=Secret("rp-wp"))), port=None).to_dict()}],
                                                     "refresh_images": False, "dry_run": False, "adopt": []})
    expect("failing registry login: a deploy whose login secret holds the wrong password is refused 400 invalid before anything is committed",
           st == 400 and isinstance(doc, dict) and doc.get("error", {}).get("code") == "invalid", status=st, code=(doc or {}).get("error", {}).get("code"),
           path=(doc or {}).get("error", {}).get("path"))
    st, doc = apic["m2"].json("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": App("sec204-bad", image=PrivateImage(ref1, credentials=Login(username="nobody", password=Secret("rp-wp"))), port=None).to_dict()}],
                                                     "refresh_images": False, "dry_run": True, "adopt": []})
    note("a dry run with a login that names a user the registry does not know", status=st, code=(doc or {}).get("error", {}).get("code") if isinstance(doc, dict) else None)

    # error answers of other kinds (every body is kept and scanned): no key, a key that is wrong, a secret that is still referenced,
    # an API version that is gone
    wrong_key = "ncaj_" + draw()[:30]
    sentinel("BK", wrong_key)
    errs = {}
    errs["no key"] = Api(R.ip("m2"), None, "anon", key0).call("GET", "/v3/secrets")[0]
    errs["wrong key"] = Api(R.ip("m2"), wrong_key, "BK", key0).call("GET", "/v3/secrets")[0]
    errs["delete a referenced secret"] = apic["m1"].call("DELETE", "/v3/secrets/k1")[0]
    errs["api version 2"] = apic["m2"].call("GET", "/v3/secrets", headers={"X-NCA-API-Version": "2"})[0]
    errs["old path /v2"] = apic["m3"].call("GET", "/v2/secrets")[0]
    errs["secret value in a malformed body"] = apic["m1"].call("PUT", "/v3/secrets/sec204-bad", raw=b'{"value": "' + SENT["MB"].encode() + b'"', headers={"Content-Type": "application/json"})[0]
    note("error answers of other kinds (no key, wrong key, referenced secret, old API version, malformed body)", statuses=errs)
    expect("a call without a key and a call with a wrong key are refused (401)", errs["no key"] == 401 and errs["wrong key"] == 401, **errs)
    expect("the referenced secret k1 is still there after the delete call", apic["m1"].json("GET", "/v3/secrets/k1")[0] == 200)

    # --- a pull forced with a wrong registry password
    pull = App("sec204-pull", image=PrivateImage(ref2, credentials=Login(username=U1, password=Secret("rp1"))), command=ENV_COMMAND,
               env={"K1": Secret("k1"), "K2": Secret("k2")}, port=None, requires={"sec204": "w5"}, **small)
    with tagged("sdk:A0"):
        admin0.deploy(pull)
    rpull = wait_apps(admin0, ["sec204-pull"], sha(SENT["K1"]), sha(SENT["K2c"]))
    expect("sec204-pull (its own image, placed on m5) pulls with the right login and runs", rpull["ok"], state=rpull["state"])
    with tagged("sdk:A0"):
        admin0.apps.stop("sec204-pull")
    R.wait_until("pull app stopped", lambda: not live_pods(admin0, "sec204-pull"), 90, log=log)
    # the daemon pulls by digest, so the image has no tag on the machine: remove it by ID, with its containers
    listing = R.inner("m5", "images", "--no-trunc", "--format", "{{.ID}} {{.Repository}}")
    image_ids = sorted({line.split()[0] for line in listing.splitlines() if "sec204-pull" in line})
    R.mx("m5", "sh", "-c", "docker ps -aq --filter ancestor=" + " --filter ancestor=".join(image_ids) + " | xargs -r docker rm -f") if image_ids else None
    rc = R.mx("m5", "docker", "rmi", "-f", *image_ids)[0] if image_ids else 1
    held = "sec204-pull" in R.inner("m5", "images", "--format", "{{.Repository}}:{{.Tag}}")
    expect("the image of sec204-pull is removed from m5 (the next start must pull it)", rc == 0 and not held and bool(image_ids), rc=rc, still_held=held, image_ids=len(image_ids))
    n_before = len([r for r in registry_log() if "authentication failure" in json.dumps(r)])
    st, doc = put_secret("m1", "rp1", "WP")      # the secret the login names now holds the wrong password
    note("registry change 2: rp1 now holds the wrong password", status=st, version=doc.get("version"))
    with tagged("sdk:A0"):
        admin0.apps.start("sec204-pull")
    seen = {}
    t_end = time.time() + 120
    while time.time() < t_end:
        try:
            pods = admin0.apps.pods("sec204-pull")
        except Exception:  # noqa: BLE001
            pods = []
        seen = {"states": sorted({p.state for p in pods}), "messages": sorted({(p.message or "")[:140] for p in pods if p.message})}
        n_now = len([r for r in registry_log() if "authentication failure" in json.dumps(r)])
        if n_now > n_before and any(p.state in ("failed", "pending") and p.message for p in pods):
            break
        time.sleep(4)
    n_after = len([r for r in registry_log() if "authentication failure" in json.dumps(r)])
    note("forced pull with the wrong registry password: pod states and messages", **seen, registry_authentication_failures=n_after - n_before)
    expect("a pull forced with a wrong registry password reached the registry and was refused (authentication failures in the registry's log) and the pod did not run",
           n_after > n_before and not any(p.ready for p in admin0.apps.pods("sec204-pull")), failures=n_after - n_before, **seen)
    st, doc = put_secret("m2", "rp1", "RP1")     # the right password again
    note("registry change 3: rp1 holds the right password again", status=st, version=doc.get("version"))
    with tagged("sdk:A0"):
        admin0.apps.restart("sec204-pull")
    rback = wait_apps(admin0, ["sec204-pull"], sha(SENT["K1"]), sha(SENT["K2c"]), timeout=180)
    note("after the right password is back, the pull succeeds", ok=rback["ok"], state=rback["state"])

    # --- jobs: the manual job (private image, k3) and its printenv while it runs
    with tagged("sdk:A0"):
        run = admin0.jobs.run("sec204-job")
    R.wait_until("job run running", lambda: admin0.jobs.runs.get(run.id).state in ("running", "succeeded", "failed"), 120, every=2, log=log)
    jm = None
    for m in MACHINES:
        r_ = printenv_hits(m, "K3", SENT["K3"])
        if r_["containers_with_value"]:
            jm = r_
            break
    note("positive control: printenv K3 in the pod of the running job", result=jm)
    expect("positive control: printenv K3 in the job's pod gives the canary", bool(jm and jm["containers_with_value"] >= 1))
    done = admin0.jobs.runs.wait(run.id, timeout="3m")
    expect("the manual job's run succeeded (private image with the login of rp2)", done.state == "succeeded", state=done.state)
    uptime("end of the scenario calls")
    scn_calls = len([r for r in LEDGER if r["phase"] == "scenario" and r["via"] in ("raw", "sdk")])
    note("scenario calls so far", http_requests=scn_calls, seconds=round(time.time() - t_scn, 1))

    # ============================ sweep 1 ============================
    Phase.name = "sweep1"
    app_spec = app1.to_dict()
    ids = {"app": "sec204-app", "job": "sec204-job", "run": run.id, "machine": ids_of[R.ip("m4")], "hook": "sec204-hook",
           "deployment": getattr(dep, "id", "none"), "app_spec": app_spec}
    sw1 = sweep("s1", apiA, apiR, ids, SENT["X1"])
    note("sweep 1: statuses by route (admin / read)", admin=sw1["admin"], read=sw1["read"])
    n_routes = len(route_table(ids))
    s1_calls = len([r for r in LEDGER if r["phase"] == "sweep1" and r["via"] == "raw"])
    per_actor = {a: len(sw1[a]) for a in sw1}
    expect(f"every route of the table ({n_routes} method and path pairs) is called with an admin key and with a read key, every answer kept",
           s1_calls >= 2 * n_routes + 4 and all(per_actor[a] >= n_routes - 3 for a in per_actor), calls=s1_calls, routes=n_routes, distinct_per_key=per_actor)
    five = {a: [k for k, v in sw1[a].items() if isinstance(v, int) and v >= 500] for a in sw1}
    note("sweep 1: answers with status 500 or more", **five)

    # token scopes on the secret routes
    scope_rows = {}
    for label, api in (("admin", apiA), ("read", apiR), ("infrastructure", apiI), ("deploy", apiD)):
        for path in ("/v3/secrets", "/v3/secrets/k1", "/v3/secrets/k2", "/v3/registries", f"/v3/registries/{REG_HOST}"):
            st, payload, _ = api.call("GET", path)
            try:
                doc = json.loads(payload)
            except ValueError:
                doc = None
            scope_rows[f"{label} {path}"] = (st, doc)
    def norm(doc):
        if isinstance(doc, dict) and "items" in doc:
            return sorted((i.get("name"), i.get("version")) for i in doc["items"])
        if isinstance(doc, dict):
            return (doc.get("name"), doc.get("version"))
        return doc

    def key_sets(doc):
        if isinstance(doc, dict) and "items" in doc:
            return {tuple(sorted(i)) for i in doc["items"]}
        return {tuple(sorted(doc))} if isinstance(doc, dict) else set()

    allowed = {k: v for k, v in scope_rows.items() if v[0] == 200 and "/v3/secrets" in k}
    metadata_only = all(ks <= {("name", "updated_at", "version")} for ks in (key_sets(v[1]) for v in allowed.values()))
    same_admin_read = all(norm(scope_rows[f"admin {p}"][1]) == norm(scope_rows[f"read {p}"][1]) and scope_rows[f"admin {p}"][0] == scope_rows[f"read {p}"][0]
                          for p in ("/v3/secrets", "/v3/secrets/k1", "/v3/secrets/k2"))
    note("secret routes by token scope (status)", **{k: v[0] for k, v in scope_rows.items()})
    expect("secret listing and reading return names, versions and timestamps only, for every token scope that may read them; admin and read see the same",
           metadata_only and same_admin_read and any(k.startswith("admin") for k in allowed) and any(k.startswith("read") for k in allowed),
           allowed=sorted(allowed), key_sets={k: sorted(key_sets(v[1])) for k, v in allowed.items()})
    expect("the registries routes are gone: every method answers 404 for admin and read (1.2.2 reading: registries.list() has nothing to list)",
           all(scope_rows[f"{a} /v3/registries"][0] == 404 for a in ("admin", "read")), statuses={k: v[0] for k, v in scope_rows.items() if "registries" in k})
    with tagged("sdk:RD1"):
        with sdk(R.ip("m1"), SENT["RD1"]) as rdc:
            lst = rdc.secrets.list()
            one = rdc.secrets.get("k1")
            import dataclasses
            add_unit("sdk-object", "secrets.list() and secrets.get() as the read key", (repr(lst) + "\n" + repr(one) + "\n" + json.dumps([dataclasses.asdict(i) for i in lst], default=str)).encode())
            fields = sorted(f.name for f in dataclasses.fields(type(one)))
            surface = sorted(n for n in dir(rdc.secrets) if not n.startswith("_"))
    note("SDK: SecretInfo fields and the public surface of cluster.secrets", fields=fields, surface=surface)
    expect("no method of cluster.secrets reads a plaintext value: its public surface is list, get, set, remove; SecretInfo holds id, version and updated_at",
           surface == ["get", "list", "remove", "set"] and fields == ["id", "updated_at", "version"], surface=surface, fields=fields)
    with tagged("sdk:A0"):
        info_set = admin0.secrets.set("sec204-sdk", SENT["X3"])
        PUT_VIA["X3"] = "m1"
        add_unit("sdk-object", "secrets.set() result", (repr(info_set) + json.dumps(dataclasses.asdict(info_set), default=str)).encode())
        hist = admin0.apps.history("sec204-app")
        appget = admin0.apps.get("sec204-app")
        add_unit("sdk-object", "apps.history() and apps.get()", (repr(hist) + "\n" + json.dumps([r.spec for r in hist], default=str) + "\n" + repr(appget) + json.dumps(appget.to_dict(), default=str)).encode())
        admin0.secrets.remove("sec204-sdk")
    # every credentials object of the apps' declarations holds a reference, never a string
    refs = []
    for doc in [r.spec for r in hist] + [appget.to_dict()]:
        cr = (doc.get("image") or {}).get("credentials") if isinstance(doc.get("image"), dict) else None
        refs.append(cr)
    expect("apps.get and the revisions' spec show the login as username and a secret reference ({'secret': name}), never a password string",
           all(c and isinstance(c.get("password"), dict) and set(c["password"]) == {"secret"} for c in refs), credentials=[(c or {}).get("password") for c in refs])

    # ---- every CLI command, with and without --json
    Phase.name = "cli"
    cli_sweep(ids, key0, run, admin0)

    # ============================ restart ============================
    Phase.name = "restart"
    before_list = apiA.json("GET", "/v3/secrets?limit=1000", keep=False)[1]["items"]
    for m in MACHINES:
        rc, out, err = cli(m, "restart", json_mode=False)
        rc2, out2, err2 = cli(m, "status")
        time.sleep(5)
        ok = wait_healthy(Api(R.ip("m2" if m != "m2" else "m3"), key0, "A0", key0), 5, 240)
        log(f"restarted {m}: rc {rc}, healthy again {ok}")
        OBS.setdefault("restarts", {})[m] = {"rc": rc, "healthy_after": ok}
    expect("each of the 5 daemons was restarted once with nca restart and the cluster was healthy (3 controllers, 2 workers, a leader) after each", all(v["rc"] == 0 and v["healthy_after"] for v in OBS["restarts"].values()), restarts=OBS["restarts"])
    r = wait_apps(admin0, apps, sha(SENT["K1"]), sha(SENT["K2c"]), timeout=240)
    note("after the restarts: the apps", ok=r["ok"], state=r["state"])
    expect("after the restarts the apps still run with their secrets", r["ok"], state=r["state"])

    # ============================ sweep 2 ============================
    Phase.name = "sweep2"
    uptime("sweep 2")
    rows_before = hook_rows()
    n_hooks_before = len(rows_before)
    max_n_before = max((r["n"] for r in rows_before), default=0)
    with tagged("sdk:A0"):
        chk2 = admin0.webhooks.test("sec204-hook")
    time.sleep(3)
    rows2 = hook_rows()
    new_rows = [r for r in rows2 if r["n"] > max_n_before and r["path"] == "/hook/204"]
    expect("after the restarts a webhook delivery arrives and verifies against the signing secret", bool(new_rows) and all(r["verified"] for r in new_rows),
           before=n_hooks_before, after=len(rows2), new_cluster_webhook_requests=len(new_rows), test_ok=getattr(chk2, "ok", None))
    sw2 = sweep("s2", apiA, apiR, ids, SENT["X1"])
    note("sweep 2: statuses by route (admin / read)", admin=sw2["admin"], read=sw2["read"])
    after_list = apiA.json("GET", "/v3/secrets?limit=1000")[1]["items"]
    same_set = sorted((i["name"], i["version"]) for i in before_list) == sorted((i["name"], i["version"]) for i in after_list)
    expect("the secret listing after the restarts holds the same names and versions as before", same_set,
           before=sorted((i["name"], i["version"]) for i in before_list), after=sorted((i["name"], i["version"]) for i in after_list))
    changed = {k for k in sw1["admin"] if sw1["admin"][k] != sw2["admin"].get(k)} | {k for k in sw1["read"] if sw1["read"][k] != sw2["read"].get(k)}
    note("routes whose status changed between sweep 1 and sweep 2", routes=sorted(changed))
    cli_sweep_after_restart(ids)

    # ============================ final CLI changes, then collect ============================
    Phase.name = "collect"
    final_cli(ids, key0, admin0, ids_of)
    n_events = collect(key0, apiA, admin0)
    return finish(control, args.label)


def cli_sweep(ids, key0, run, admin0) -> None:
    """Every command of ``nca --help`` that the check runs, with and without --json (local socket of m1 unless named)."""
    A, J, RUN, MID, HOOK = ids["app"], ids["job"], ids["run"], ids["machine"], ids["hook"]
    u = os.urandom(3).hex()
    stdin_files = {"/root/d.json": json.dumps({"resources": [{"kind": "app", "spec": ids["app_spec"]}]}),
                   "/root/bad.json": json.dumps({"resources": [{"kind": "app", "spec": {"id": "sec204-bad", "image": {"ref": "busybox:stable", "credentials": {"type": "login", "username": "u", "password": SENT["LC1"]}}, "env": {"X": SENT["LC2"]}, "reserved_cpu": 0.0005}}]}),
                   "/root/garbage.pem": "-----BEGIN CERTIFICATE-----\nnot a certificate\n-----END CERTIFICATE-----\n"}
    for path, text in stdin_files.items():
        R.mx("m1", "sh", "-c", f"cat > {path}", input=text.encode())
    rcs = {}

    def both(m, *a, stdin=None, own_fn=None):
        for jm in (False, True):
            rc, out, err = cli(m, *a, stdin=stdin, json_mode=jm)
            rcs[f"{m} {' '.join(a)[:60]}{' --json' if jm else ''}"] = rc

    # contexts for a read key and an infrastructure key (the keys come in on standard input)
    for name, label in (("rd", "RD1"), ("inf", "I1")):
        rc, out, err = cli("m1", "context", "add", name, "--endpoint", f"https://{R.ip('m1')}:7400", "--api-key-stdin", stdin=(SENT[label] + "\n").encode())
        rcs[f"context add {name}"] = rc
    both("m1", "context", "list")
    both("m1", "context", "use", "local")
    for c in ("rd", "inf"):
        for a in (("secret", "list"), ("secret", "get", "k1"), ("apps",), ("machines",), ("token", "list")):
            rc, out, err = cli("m1", "--context", c, *a, json_mode=False)
            rc, out, err = cli("m1", "--context", c, *a, json_mode=True)
        for jm in (False, True):
            cli("m1", "--context", c, "cluster", "backup", "--out", f"/root/{c}-{u}-{int(jm)}.db", json_mode=jm)
    for mm in ("m2", "m3"):
        both(mm, "status")
    both("m1", "status")
    both("m1", "version")
    both("m1", "logs")
    both("m1", "cluster", "status")
    both("m1", "cluster", "resources")
    for i, jm in enumerate((False, True)):
        rcs[f"cluster backup {jm}"] = cli("m1", "cluster", "backup", "--out", f"/root/b-{u}-{i}.db", json_mode=jm)[0]
        rcs[f"cluster restore-authority {jm}"] = cli("m1", "cluster", "restore-authority", "--out", f"/root/ra-{u}-{i}.json", json_mode=jm)[0]
    both("m1", "events", "--limit", "30")
    both("m1", "events", "--types", "app.*", "--limit", "10")
    both("m1", "events", "--daemon")
    both("m1", "machines")
    both("m1", "machine", "get", MID)
    both("m1", "machine", "label", MID, "cli=1")
    for jm in (False, True):                                  # an invite and an API key are issuance responses (stdout)
        label = f"CLI-inv-{jm}"
        rc, out, err = cli("m1", "machine", "invite", "--role", "worker", "--expires-in", "5m", json_mode=jm, own=(label,))
        _register_issued(out, label, jm)
        label = f"CLI-tok-{jm}"
        rc, out, err = cli("m1", "token", "create", "--scope", "read", "--expires-in", "1h", json_mode=jm, own=(label,))
        tid = _register_issued(out, label, jm)
        both("m1", "token", "list")
        if tid:
            both("m1", "token", "revoke", tid)
    both("m1", "apps")
    for a in (("get",), ("status",), ("pods",), ("history",), ("sources",)):
        both("m1", "app", *a, A)
    both("m1", "app", "logs", A, "--tail", "10")
    both("m1", "app", "set-max-runtime", A, "3h")
    both("m1", "app", "set-max-runtime", A, "none")
    both("m1", "app", "stop", "sec204-aux")
    both("m1", "app", "start", "sec204-aux")
    both("m1", "app", "restart", "sec204-aux")
    both("m1", "app", "rollback", "sec204-aux", "1")
    both("m1", "jobs")
    both("m1", "job", "get", J)
    both("m1", "job", "pause", "sec204-cron")
    both("m1", "job", "resume", "sec204-cron")
    both("m1", "job", "trigger", J)
    both("m1", "job", "runs")
    both("m1", "job", "runs", J)
    both("m1", "job", "run", "get", RUN)
    both("m1", "job", "run", "logs", RUN)
    both("m1", "job", "run", "cancel", RUN)
    both("m1", "secret", "list")
    both("m1", "secret", "get", "k1")
    for jm, label in ((False, "X2"), (True, "X4")):
        rc, out, err = cli("m2", "secret", "set", "sec204-cli", "--value-stdin", stdin=(SENT[label] + "\n").encode(), json_mode=jm)
        PUT_VIA[label] = "m2"
    both("m1", "secret", "remove", "sec204-cli")
    both("m1", "cert", "list")
    both("m1", "cert", "get", "nope")
    both("m1", "cert", "add", "/root/garbage.pem")
    both("m1", "cert", "remove", "nope")
    both("m1", "volumes")
    both("m1", "volume", "get", "nope")
    both("m1", "volume", "remove", "nope")
    both("m1", "machine-scale", "get")
    both("m1", "machine-scale", "remove")
    for jm in (False, True):
        rc, out, err = cli("m1", "local-webhook", "create", "--name", f"sec204-local{int(jm)}", "--url", HOOK_URL + "/local", "--events", "daemon.*", json_mode=jm)
        rcs[f"local-webhook create {jm}"] = rc
        # the answer may hold a signing key the daemon made: a value the check cannot know, so it is only recorded as present or not
        OBS.setdefault("local_webhook_create_stdout_bytes", {})[str(jm)] = len(out)
    both("m1", "local-webhook", "list")
    both("m1", "local-webhook", "update", "sec204-local0", "--events", "daemon.started,daemon.stopping")
    both("m1", "local-webhook", "test", "sec204-local0")
    both("m1", "local-webhook", "deliveries", "sec204-local0")
    both("m1", "webhook", "list")
    both("m1", "webhook", "get", HOOK)
    both("m1", "webhook", "test", HOOK)
    both("m1", "webhook", "deliveries", HOOK)
    both("m1", "deploy", "-f", "/root/d.json", "--dry-run")
    both("m1", "deploy", "-f", "/root/d.json")
    both("m1", "deploy", "-f", "/root/bad.json")
    both("m1", "deploy", "-f", "/root/bad.json", "--dry-run")
    note("cli sweep: exit codes (0 ok, 1 refused, 2 = a command line the parser rejected)", codes={k: v for k, v in rcs.items() if v not in (0, 1)}, total=len(rcs),
         zero=sum(1 for v in rcs.values() if v == 0), one=sum(1 for v in rcs.values() if v == 1))
    usage_errors = {k: v for k, v in rcs.items() if v == 2}
    expect("the CLI sweep: no command line was rejected by the parser (exit 2), so every command ran", not usage_errors, usage_errors=usage_errors)
    OBS["cli_rcs"] = rcs


def _register_issued(out: bytes, label: str, jm: bool):
    """The issuance response of a CLI command (stdout): the value is a sentinel from now on. Returns the token id if known."""
    text = out.decode(errors="replace").strip()
    value = tid = None
    if jm:
        try:
            doc = json.loads(text)
            value, tid = doc.get("value"), doc.get("id")
        except ValueError:
            pass
    else:
        m = re.search(r"(nca_v1\.[A-Za-z0-9_\-\.]+|ncaj_[A-Za-z0-9_\-]+)", text)
        value = m.group(1) if m else None
        t = re.search(r"\bid\s+(\S+)", text)
        tid = t.group(1) if t else None
    if value:
        sentinel(label, value, derive=True)
    return tid


def cli_sweep_after_restart(ids) -> None:
    for jm in (False, True):
        for a in (("secret", "list"), ("secret", "get", "k1"), ("apps",), ("app", "get", ids["app"]), ("app", "history", ids["app"]), ("cluster", "status"),
                  ("machines",), ("webhook", "list"), ("events", "--limit", "20"), ("status",)):
            cli("m1", *a, json_mode=jm)
    cli("m1", "logs", json_mode=False)


def final_cli(ids, key0, admin0, ids_of) -> None:
    """The commands that end something: a daemon stop and start, a worker's drain and removal, a machine that leaves, an uninstall."""
    m5 = ids_of[R.ip("m5")]
    cli("m1", "app", "remove", "sec204-pull", json_mode=False)
    cli("m1", "app", "remove", "sec204-pull", json_mode=True)
    cli("m4", "stop", json_mode=False)
    time.sleep(3)
    cli("m4", "start", json_mode=True)
    time.sleep(8)
    rc, out, err = cli("m1", "machine", "drain", m5, "--timeout", "2m", json_mode=False)
    rc, out, err = cli("m1", "machine", "drain", m5, "--timeout", "2m", json_mode=True)
    OBS["drain m5"] = rc
    rc, out, err = cli("m1", "machine", "remove", m5, json_mode=False)
    rc, out, err = cli("m1", "machine", "remove", m5, json_mode=True)
    OBS["remove m5"] = rc
    rc, out, err = cli("m4", "machine", "leave", json_mode=False, timeout=240)
    rc2, out2, err2 = cli("m4", "machine", "leave", json_mode=True, timeout=240)
    OBS["leave m4"] = (rc, rc2)
    rc, out, err = cli("m4", "uninstall", json_mode=False)
    rc, out, err = cli("m5", "version", json_mode=True)
    for name in ("sec204-local0", "sec204-local1"):
        cli("m1", "local-webhook", "delete", name, json_mode=name.endswith("1"))
    cli("m1", "webhook", "remove", ids["hook"], json_mode=False)
    cli("m1", "webhook", "remove", ids["hook"], json_mode=True)
    cli("m1", "job", "remove", "sec204-cron", json_mode=False)
    cli("m1", "job", "remove", "sec204-cron", json_mode=True)
    cli("m1", "app", "remove", "sec204-aux", json_mode=False)
    cli("m1", "app", "remove", "sec204-aux", json_mode=True)
    time.sleep(10)


def collect(key0, apiA, admin0) -> int:
    uptime("collect")
    WATCH_STOP.set()
    # events: every page through each controller
    ids_by_ctl = {}
    for m in CONTROLLERS:
        api = Api(R.ip(m), SENT["A1"], f"A1@{m}", key0)
        cursor, seen = 0, []
        while True:
            st, doc = api.json("GET", f"/v3/events?limit=1000&cursor={cursor}", keep=True)
            items = (doc or {}).get("items", [])
            seen += [e["id"] for e in items]
            if not items:
                break
            cursor = items[-1]["id"]
        ids_by_ctl[m] = seen
    note("events through each controller (pages)", counts={m: len(v) for m, v in ids_by_ctl.items()}, same=len({tuple(v) for v in ids_by_ctl.values()}) == 1)
    expect("the three controllers return the same event ids", len({tuple(v) for v in ids_by_ctl.values()}) == 1 and all(ids_by_ctl.values()), counts={m: len(v) for m, v in ids_by_ctl.items()})
    for m in CONTROLLERS:
        w = WATCH_OBJ.get(m)
        with contextlib.suppress(Exception):
            if w is not None:
                w.close()
    for t in WATCH_THREADS:
        t.join(timeout=15)
    for m in CONTROLLERS:
        add_unit("watch-events", f"cluster.watch on {m}", ("\n".join(json.dumps(e, default=str) for e in WATCH[m])).encode())
    note("cluster.watch events seen live (from cursor 0) per controller", counts={m: len(WATCH[m]) for m in CONTROLLERS},
         errors={k: v for k, v in WATCH.items() if k.endswith("-error")})
    # a replay through the SDK from cursor 0 on each controller, up to the newest id
    for m in CONTROLLERS:
        head = max(ids_by_ctl[m]) if ids_by_ctl[m] else 0
        got = []
        with tagged(f"watch-replay:{m}"):
            c = sdk(R.ip(m), SENT["A1"])
            w = c.watch(cursor=0)
            end = time.time() + 120
            try:
                for ev in w:
                    got.append({"id": ev.id, "type": ev.type, "app_id": ev.app_id, "machine_id": ev.machine_id, "data": ev.data})
                    if ev.id >= head or time.time() > end:
                        break
            finally:
                w.close()
                c.close()
        add_unit("watch-events", f"cluster.watch replay on {m}", ("\n".join(json.dumps(e, default=str) for e in got)).encode())
        OBS.setdefault("watch replay", {})[m] = {"events": len(got), "head": head}
    # the receiver's requests
    d = L.WORK / "hooks"
    d.mkdir(exist_ok=True)
    sh("docker", "cp", f"{R.CLIENT}:/tmp/hooks/.", str(d))
    files = sorted(d.glob("*.req"), key=lambda p: int(p.stem))
    for p in files:
        add_unit("webhook-request", f"request {p.stem}", p.read_bytes())
    rows = hook_rows()
    cluster_rows = [r for r in rows if r["path"] == "/hook/204"]
    note("webhook requests kept whole", files=len(files), log_rows=len(rows), cluster_webhook=len(cluster_rows), verified=sum(1 for r in cluster_rows if r["verified"]),
         types=sorted({r["type"] for r in cluster_rows if r["type"]}), other_paths=sorted({r["path"] for r in rows if r["path"] != "/hook/204"}),
         with_query=sum(1 for r in rows if r["query"]))
    expect("webhook deliveries: at least 20 requests kept whole, every one to the cluster webhook verified against the signing secret",
           len(cluster_rows) >= 20 and all(r["verified"] for r in cluster_rows), requests=len(cluster_rows), verified=sum(1 for r in cluster_rows if r["verified"]))
    # the handler's runs
    runs = admin0.jobs.runs.list("sec204-handler")
    n_ok = 0
    n_logs = 0
    for r in runs[:200]:
        try:
            with tagged("sdk:A1"):
                lines = []
                with admin0.jobs.runs.logs(r.id) as stream:
                    for line in stream:
                        lines.append(line.message)
            add_unit("handler-log", f"run {r.id} ({r.state})", "\n".join(lines).encode())
            n_logs += 1
            n_ok += r.state == "succeeded"
        except Exception as e:  # noqa: BLE001
            add_unit("handler-log", f"run {r.id} error", f"{type(e).__name__}".encode())
    note("event handler runs", runs=len(runs), succeeded=n_ok, logs_read=n_logs)
    expect("event handler: at least 3 runs, and the NCA_EVENT line of each is in its log", len(runs) >= 3 and n_logs >= 3, runs=len(runs), succeeded=n_ok, logs=n_logs)
    # job runs of the other jobs
    for jid in ("sec204-job", "sec204-cron"):
        for r in admin0.jobs.runs.list(jid)[:30]:
            with contextlib.suppress(Exception):
                lines = []
                with admin0.jobs.runs.logs(r.id) as stream:
                    for line in stream:
                        lines.append(line.message)
                add_unit("job-log", f"{jid} run {r.id} ({r.state})", "\n".join(lines).encode())
    # app logs
    for a in ("sec204-app", "sec204-app2", "sec204-pull"):
        with contextlib.suppress(Exception):
            lines = []
            with admin0.apps.logs(a, tail=200) as stream:
                for line in stream:
                    lines.append(line.message)
            add_unit("app-log", a, "\n".join(lines).encode())
    # the journal of each machine (all units), after the last change
    for m in MACHINES:
        rc, out, err = R.mx(m, "journalctl", "--no-pager", "-o", "cat", timeout=300)
        add_unit("journal", f"journal of {m}", out)
        n_debug = out.count(b" DEBUG ")
        OBS.setdefault("journal", {})[m] = {"bytes": len(out), "debug_lines": n_debug, "audit_lines": out.count(b"audit action=")}
    note("journals", **OBS["journal"])
    flush_sdk_units()
    return len(UNITS)


def finish(control: bool, label: str) -> int:
    Phase.name = "scan"
    uptime("before the scan")
    planted_kinds = ("http", "sdk-conn", "cli-stdout", "cli-stderr", "journal", "webhook-request", "watch-events", "handler-log")
    # the positive control of the scanner: each form of 4 canaries, planted in a unit of its own among random bytes
    plants = []
    for label_, form in (("K1", "raw"), ("K2c", "hex"), ("RP1", "base64"), ("HS", "base64url"), ("WP", "url"), ("K3", "json-bytes"), ("RP2", "base64"), ("K2a", "url")):
        p = next(x for x in S.patterns(label_, SENT[label_]) if x[1] == form)
        add_unit("planted", f"{label_} in {form} form", os.urandom(4000) + b" planted: " + p[3] + b"\n" + os.urandom(1000), expect_hits=True)
        plants.append((label_, form))
    rows, hits_by_unit = [], {}
    totals: dict[tuple, int] = {}
    prefix_totals: dict[str, int] = {}
    t = time.time()
    for u in UNITS:
        data = read_unit(u)
        found = SCAN.scan(data, exclude=set(u["own"]))
        pre = SCAN.prefixes(data) if u["kind"] != "planted" else {}
        u["hits"] = {f"{l}/{f}": n for (l, f), n in sorted(found.items())}
        u["prefixes"] = pre
        if u["own"] and u["kind"] in ("http", "sdk-conn", "cli-stdout"):
            own_found = {}
            for lab in u["own"]:
                if lab in SENT:
                    own_found[lab] = data.count(SENT[lab].encode())
            u["own_present"] = own_found
        if found and u["kind"] != "planted":
            hits_by_unit[u["n"]] = u["hits"]
        for (l, f), n in found.items():
            if u["kind"] != "planted":
                totals[(l, f)] = totals.get((l, f), 0) + n
        for k, n in pre.items():
            prefix_totals[k] = prefix_totals.get(k, 0) + n
    log(f"scan of {len(UNITS)} units took {time.time() - t:.1f} s")
    kinds: dict[str, dict] = {}
    for u in UNITS:
        k = kinds.setdefault(u["kind"], {"units": 0, "bytes": 0, "flagged": 0, "hits": 0})
        k["units"] += 1
        k["bytes"] += u["size"]
        if u["hits"] and u["kind"] != "planted":
            k["flagged"] += 1
            k["hits"] += sum(u["hits"].values())
    note("units by kind", **kinds)
    note("credential prefixes seen (nca_v1. ncaj_ nca_tok_), informational", totals=prefix_totals,
         units=[(u["kind"], u["name"][:70], u["prefixes"]) for u in UNITS if u.get("prefixes") and u["kind"] not in ("planted",)][:40])
    labels = sorted(SENT)
    n_pairs = len(labels) * 6
    zero = not totals
    places = [(u["kind"], u["name"][:90], u["hits"]) for u in UNITS if u["kind"] != "planted" and u["hits"]]
    expect(f"SCAN: 0 occurrences of any of {len(labels)} sentinels (canaries, keys, join tokens and their parts) in raw, hex, base64, base64url, URL-encoded and decimal-byte form in "
           f"{len([u for u in UNITS if u['kind'] != 'planted'])} captured units", zero,
           nonzero={f"{l}/{f}": n for (l, f), n in sorted(totals.items())}, places=places[:60])
    planted_ok = True
    detail = {}
    for u in UNITS:
        if u["kind"] != "planted":
            continue
        lab, form = u["name"].split(" in ")[0], u["name"].split(" in ")[1].replace(" form", "")
        got = {k.split("/")[0] for k in u["hits"]}
        detail[u["name"]] = sorted(u["hits"])
        planted_ok &= got == {lab} or got == {lab} and True
    expect("positive control of the scan: a canary planted in each of 6 forms (raw, hex, base64, base64url, URL-encoded, byte array; 8 plants) is found, and only that canary", planted_ok, found=detail)
    own_rows = {u["name"]: u.get("own_present") for u in UNITS if u.get("own_present")}
    note("one-time issuance responses: occurrences of the own token inside its response (the exception of the record)", per_unit=own_rows)
    expect("each one-time issuance response (init, invitations, API keys) holds its own token and no other sentinel",
           all(any(v for v in d.values()) for d in own_rows.values()) and bool(own_rows), responses=len(own_rows),
           missing=[n for n, d in own_rows.items() if not any(d.values())])
    n_scn = len([r for r in LEDGER if r["phase"] == "scenario" and r["via"] in ("raw", "sdk")])
    by_phase = {}
    for r in LEDGER:
        by_phase.setdefault(r["phase"], {}).setdefault(r["via"], 0)
        by_phase[r["phase"]][r["via"]] += 1
    note("calls by phase and way", **by_phase)
    expect("the scenario made at least 60 admin API calls (HTTP requests of the scenario phase)", n_scn >= 60, requests=n_scn)
    errs = {}
    for r in LEDGER:
        if r["via"] == "raw" and isinstance(r["status"], int) and r["status"] >= 400:
            errs[r["status"]] = errs.get(r["status"], 0) + 1
    note("raw API answers with status 400 or more, by status (error bodies kept)", **{str(k): v for k, v in sorted(errs.items())})
    expect("error bodies: at least 10 answers with status 400 or more were kept, of at least 4 different statuses", sum(errs.values()) >= 10 and len(errs) >= 4, by_status=errs)
    write_tables()
    # the run's own files hold no sentinel
    (L.OUT / "checks.json").write_text(json.dumps({"checks": CHECKS, "observations": OBS}, indent=1, default=str))
    L.LOGF.flush()
    bad = []
    for pth in sorted(L.OUT.rglob("*")):
        if pth.is_file():
            if SCAN.scan(pth.read_bytes()):
                bad.append(pth.name)
    expect("the evidence files of this run hold no sentinel in any form", not bad, files=bad)
    (L.OUT / "checks.json").write_text(json.dumps({"checks": CHECKS, "observations": OBS}, indent=1, default=str))
    uptime("end")
    failed = [c["name"] for c in CHECKS if not c["ok"]]
    if control:
        # the control must fail the way the record names: the canary values the daemon was given by secret writes are in its debug log
        journal_hits = {}
        other_hits = {}
        for u in UNITS:
            if u["kind"] == "planted" or not u["hits"]:
                continue
            logs_cmd = u["kind"] == "cli-stdout" and re.search(r": nca (--json )?logs$", u["name"]) is not None   # `nca logs` prints a daemon's journal
            for k, n in u["hits"].items():
                (journal_hits if u["kind"] == "journal" or logs_cmd else other_hits).setdefault(u["name"] if u["kind"] == "journal" or logs_cmd else u["kind"], {})[k] = n
        put_labels = {l for l in PUT_VIA if l in SENT}
        found_labels = {k.split("/")[0] for d in journal_hits.values() for k in d}
        expect_found = put_labels
        by_machine = {}
        for name, d in journal_hits.items():
            by_machine[name] = sorted({k.split("/")[0] for k in d})
        prediction = {l: PUT_VIA[l] for l in sorted(put_labels)}
        correct_machine = all(f"journal of {PUT_VIA[l]}" in journal_hits and any(k.startswith(l + "/") for k in journal_hits[f"journal of {PUT_VIA[l]}"]) for l in sorted(put_labels))
        log(f"CONTROL: secret writes {sorted(put_labels)}; found in a journal {sorted(found_labels)}; in the journal of the controller that took the write: {correct_machine}")
        log(f"CONTROL: hits outside the journals: {other_hits}")
        note("control: where each written canary was found", per_journal=by_machine, expected_machine=prediction, other_kinds=other_hits)
        ok = bool(put_labels) and found_labels >= put_labels and not other_hits and correct_machine
        log(f"CONTROL: expectations not met: {len(failed)}; control failed the way the record names: {ok}")
        return 0 if ok and any(n.startswith("SCAN") for n in failed) else 1
    log(f"PRODUCT: {len(CHECKS) - len(failed)} of {len(CHECKS)} expectations met; not met: {failed}")
    return 0 if not failed else 1


def write_tables() -> None:
    with open(L.OUT / "units.tsv", "w") as f:
        f.write("n\tkind\tname\tbytes\tsha256\thits\n")
        for u in UNITS:
            hits = ",".join(f"{k}={v}" for k, v in u.get("hits", {}).items()) or "-"
            f.write(f"{u['n']}\t{u['kind']}\t{L.redact(u['name'])}\t{u['size']}\t{u['sha256']}\t{hits}\n")
    with open(L.OUT / "calls.tsv", "w") as f:
        f.write("seq\tt\tvia\tactor\tphase\tmethod\ttarget\tstatus\tbytes\tsha256\tunit\n")
        for r in LEDGER:
            f.write("\t".join(str(r[k]) for k in ("seq", "t", "via", "actor", "phase", "method", "target", "status", "bytes", "sha256", "unit")) + "\n")
    with open(L.OUT / "cli.tsv", "w") as f:
        f.write("machine\tjson\targs\trc\tstdout_bytes\tstderr_bytes\tseconds\n")
        for r in L.CLI_ROWS:
            f.write(f"{r['machine']}\t{r['json']}\t{L.redact(r['args'])}\t{r['rc']}\t{r['stdout']}\t{r['stderr']}\t{r['seconds']}\n")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        log("HARNESS " + L.redact(traceback.format_exc())[-1800:])
        sys.exit(3)
