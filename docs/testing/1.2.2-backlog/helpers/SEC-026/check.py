#!/usr/bin/env python3
"""SEC-026 on a live fleet (host side): no plaintext credentials at rest.

    check.py OUT_DIR [--label product|control]

The fleet (``fleet.sh up`` with FLEET_SIZE=4, nothing enrolled): m1, m2, m3 become the three controllers, m4 stays fresh for the
restore. The expectations are in ``expectations.md`` and were fixed before the first run. Stages:

  1. fixtures (outside the repository, in $LIVE_WORK): a throwaway CA, a private registry with basic auth whose password is
     sentinel S3, a webhook receiver (client container) that verifies the signature with sentinel S4
  2. machines trust the CA (registry through certs.d, webhook receiver through the system store) and get the compaction
     setting ``snapshot_logs_since_last = 30``; m1 init, m2 and m3 join as controllers
  3. secrets: plain-key = S1, rotated-key = V0 then V1 then S2 (two rotations), reg-pass = S3, hook-key = S4, gone = R (then removed)
  4. three apps, one per controller, each pulling the image from the private registry with ``Login(password=Secret("reg-pass"))``
     and started with S1 and the rotated secret in their environment; one Webhook signing with ``Secret("hook-key")``
  5. the rotations roll the pods; the webhook delivers; 1100 more writes make the log compact (snapshot and purge)
  6. API reads (``apps.history`` and the rest) are kept in memory; ``nca cluster backup`` on m1
  7. all three daemons stop; every file under /var/lib/nca, /etc/nca, /run/nca of each machine, the journal of each machine,
     the backup file and the API bodies are searched for each sentinel in raw, hex, base64 and base64url form (scan 1)
  8. positive control: a sentinel in each of the four forms is planted in a file under /var/lib/nca and must be found
  9. the daemons start again, run, stop again; scan 2
 10. restore of the backup on m4; stop; scan 3 of m4
 11. every file this run wrote is searched for the sentinels

Nothing prints or stores a sentinel value: logs go through ``redact``. ``--label control`` is the same run on the mutant binary
that stores the secret ``plain-key`` unsealed; its exit status says whether the check failed the way the record names.
"""
from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import http.client
import ipaddress
import json
import os
import re
import secrets
import ssl
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
sys.path.insert(0, str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import scan as S  # noqa: E402
from nabedra_container_apps import App, Cluster, Login, PrivateImage, Secret, Webhook  # noqa: E402

P, SUBNET = R.P, R.SUBNET
NET = f"{P}-net"
WORK = Path(R.WORK) / "sec026"
REG_IP, REG_PORT = f"{SUBNET}.27", 5001
REG_HOST = f"{REG_IP}:{REG_PORT}"
CLIENT_IP = f"{SUBNET}.30"
HOOK_URL = f"https://{CLIENT_IP}:8443/hook"
CONTROLLERS = ("m1", "m2", "m3")
SCAN_DIRS = ("var/lib/nca", "etc/nca", "run/nca")
FILLER = int(os.environ.get("SEC026_FILLER", "1100"))  # more entries than the 1000 the log keeps behind a snapshot (daemon/src/raft/mod.rs max_in_snapshot_log_to_keep); a development run of the harness sets a small number
SNAPSHOT_EVERY = 30
# 82 printable ASCII characters that no JSON writer escapes (no quote, backslash, slash, <, > or &). A development run showed that the
# container runtime's own file (Go's encoder) writes < and > as \u003c and \u003e, so a sentinel with them would hide from a raw scan there.
ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#%*+,-.=?@^_~[]{}()"
APP_COMMAND = ["sh", "-c", 'a=$(printf %s "$PLAIN" | sha256sum | cut -d" " -f1); b=$(printf %s "$ROTATED" | sha256sum | cut -d" " -f1); '
               'echo "env-hash plain=$a rotated=$b"; trap "exit 0" TERM; while :; do sleep 1; done']

OUT: Path
LOGF = None
SENT: dict[str, str] = {}      # label -> value; in memory only
REDACT: list[str] = []
CHECKS: list[dict] = []
OBS: dict = {}
T0 = time.time()


# ---- output ------------------------------------------------------------------------------------------------------

def redact(text: str) -> str:
    for v in REDACT:
        text = text.replace(v, "<sentinel>")
    return text


def log(msg: str) -> None:
    line = redact(f"{datetime.datetime.now(datetime.timezone.utc).strftime('%H:%M:%S')} {msg}")
    print(line, flush=True)
    if LOGF:
        LOGF.write(line + "\n")
        LOGF.flush()


def expect(name: str, ok: bool, **data) -> bool:
    CHECKS.append({"name": name, "ok": bool(ok), "data": json.loads(redact(json.dumps(data, default=str)))})
    log(f"{'ok  ' if ok else 'FAIL'} {name} {redact(json.dumps(data, default=str))[:400]}")
    return bool(ok)


def note(name: str, **data) -> None:
    OBS[name] = json.loads(redact(json.dumps(data, default=str)))
    log(f"note {name} {redact(json.dumps(data, default=str))[:400]}")


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def uptime(tag: str) -> None:
    line = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    log(f"uptime {tag}: {line}")
    OBS.setdefault("uptime", {})[tag] = line


# ---- small helpers -----------------------------------------------------------------------------------------------

def sh(*cmd, input=None, check=True, timeout=300, env=None) -> bytes:
    r = subprocess.run(list(cmd), input=input, capture_output=True, timeout=timeout, env={**os.environ, **(env or {})})
    if check and r.returncode:
        raise RuntimeError(redact(f"{cmd[0]} {cmd[1] if len(cmd) > 1 else ''} exited {r.returncode}: {r.stderr.decode(errors='replace')[-400:]}"))
    return r.stdout


def draw() -> str:
    """32 random ASCII characters (32 bytes) over 82 printable characters, redrawn until the standard and the URL-safe base64
    of the value differ, so that the two forms are two different texts."""
    while True:
        s = "".join(secrets.choice(ALPHABET) for _ in range(32))
        if base64.b64encode(s.encode()) != base64.urlsafe_b64encode(s.encode()):
            return s


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Raw:
    """Raw GET and PUT on the admin API over one kept-alive connection; returns (status, bytes)."""

    def __init__(self, host, key):
        self.host, self.key = host, key
        self.ctx = ssl.create_default_context(cadata=R.ca_pem(key))
        self.conn = None

    def call(self, method, path, body=None, timeout=30):
        for attempt in (0, 1):
            try:
                if self.conn is None:
                    self.conn = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=timeout)
                headers = {"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3"}
                data = None
                if body is not None:
                    data = json.dumps(body).encode()
                    headers["Content-Type"] = "application/json"
                self.conn.request(method, path, body=data, headers=headers)
                r = self.conn.getresponse()
                return r.status, r.read()
            except (http.client.HTTPException, OSError):
                self.conn = None
                if attempt:
                    raise


# ---- fixtures ---------------------------------------------------------------------------------------------------

def make_pki(htpasswd_user: str, password: str) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    import ctypes
    import ctypes.util

    WORK.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(WORK, 0o700)

    def put(name, data, mode=0o600):
        path = WORK / name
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
    ca = cert(nm("nca-sec026-ca"), ca_key, nm("nca-sec026-ca"), ca_key, ca=True)
    leaf_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    leaf = cert(nm("nca-sec026-leaf"), leaf_key, ca.subject, ca_key, ips=[REG_IP, CLIENT_IP, "127.0.0.1"])
    pem = serialization.Encoding.PEM
    put("ca.crt", ca.public_bytes(pem), 0o644)
    put("srv.crt", leaf.public_bytes(pem), 0o644)
    put("srv.key", leaf_key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()), 0o644)
    libcrypt = ctypes.CDLL(ctypes.util.find_library("crypt") or "libcrypt.so.1")
    libcrypt.crypt.restype = ctypes.c_char_p
    salt_chars = "./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    salt = "$2b$10$" + "".join(secrets.choice(salt_chars) for _ in range(21)) + "."
    hashed = libcrypt.crypt(password.encode(), salt.encode())
    if not hashed or not hashed.startswith(b"$2"):
        raise RuntimeError("the C library has no bcrypt")
    put("htpasswd", f"{htpasswd_user}:{hashed.decode()}\n")


def start_registry() -> None:
    cert = ["-v", f"{WORK}/srv.crt:/sec/server.crt:ro", "-v", f"{WORK}/srv.key:/sec/server.key:ro"]
    sh("docker", "run", "-d", "--name", f"{P}-regbasic", "--network", NET, "--ip", REG_IP, *cert,
       "-v", f"{WORK}/htpasswd:/sec/htpasswd:ro", "-e", "REGISTRY_HTTP_TLS_CERTIFICATE=/sec/server.crt",
       "-e", "REGISTRY_HTTP_TLS_KEY=/sec/server.key", "-e", "REGISTRY_LOG_FORMATTER=json", "-e", "REGISTRY_LOG_LEVEL=info",
       "-e", f"REGISTRY_HTTP_ADDR=0.0.0.0:{REG_PORT}", "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=nca-sec026",
       "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/sec/htpasswd", "registry:2.8.3")


def registry_anonymous_status() -> int:
    r = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--cacert", str(WORK / "ca.crt"),
                        f"https://{REG_HOST}/v2/"], capture_output=True, text=True, timeout=20)
    return int(r.stdout or 0)


def push_image(user: str, password: str) -> str:
    ref = f"{REG_HOST}/live/sec026:1"
    label = os.urandom(6).hex()
    cfg = "/tmp/sec026cfg"
    r = subprocess.run(["docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", R.ctr("m1"), "docker", "login", REG_HOST, "-u", user, "--password-stdin"],
                       input=password.encode(), capture_output=True, timeout=120)
    if r.returncode:
        raise RuntimeError("docker login in m1 failed: " + redact(r.stderr.decode(errors="replace")[-300:]))
    sh("docker", "exec", "-i", R.ctr("m1"), "docker", "build", "-q", "-t", ref, "-", input=f'FROM busybox:stable\nLABEL nca.sec026="{label}"\n'.encode())
    out = sh("docker", "exec", "-i", "-e", f"DOCKER_CONFIG={cfg}", R.ctr("m1"), "docker", "push", ref).decode()
    digest = re.search(r"digest: (sha256:[0-9a-f]{64})", out).group(1)
    sh("docker", "exec", R.ctr("m1"), "docker", "image", "rm", ref)
    sh("docker", "exec", R.ctr("m1"), "rm", "-rf", cfg)
    note("image pushed to the private registry", ref=ref, digest=digest)
    return ref


def trust_and_config(machines) -> None:
    ca = (WORK / "ca.crt").read_bytes()
    for m in machines:
        R.mx(m, "sh", "-ec", f"mkdir -p /etc/docker/certs.d/{REG_HOST} && cat > /etc/docker/certs.d/{REG_HOST}/ca.crt", input=ca)
        R.mx(m, "sh", "-ec", "cat > /usr/local/share/ca-certificates/nca-sec026.crt && update-ca-certificates", input=ca)
        if m in CONTROLLERS:
            rc, out, err = R.mx(m, "sed", "-i", f's/"snapshot_logs_since_last": 10000/"snapshot_logs_since_last": {SNAPSHOT_EVERY}/', "/etc/nca/config.json")
            if rc:
                raise RuntimeError(f"config edit on {m}: {err.decode()[-200:]}")
        rc, out, err = R.mx(m, "systemctl", "restart", "nca")
        if rc:
            raise RuntimeError(f"restart nca on {m}: {err.decode()[-200:]}")
    for m in machines:
        if not R.wait_until(f"socket on {m}", lambda m=m: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, every=1):
            raise RuntimeError(f"no socket on {m}")
    for m in CONTROLLERS:
        rc, out, _ = R.mx(m, "grep", "snapshot_logs_since_last", "/etc/nca/config.json")
        note(f"config of {m}", line=out.decode().strip())


def start_receiver() -> None:
    c = R.CLIENT
    sh("docker", "exec", c, "mkdir", "-p", "/tmp/pki")
    for name, dst in (("srv.crt", "srv.crt"), ("srv.key", "srv.key"), ("ca.crt", "ca.crt")):
        sh("docker", "cp", str(WORK / name), f"{c}:/tmp/pki/{dst}")
    sh("docker", "cp", str(HERE / "recv.py"), f"{c}:/tmp/recv.py")
    sh("docker", "exec", "-i", c, "sh", "-c", "cat > /tmp/pki/hook.secret", input=SENT["S4"].encode())
    sh("docker", "exec", "-d", "-e", "PYTHONPATH=/sdk/src", c, "sh", "-c", "python3 /tmp/recv.py > /tmp/recv.out 2>&1")
    ctx = ssl.create_default_context(cafile=str(WORK / "ca.crt"))
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT

    # the handler has only do_POST: a GET gets a 501 answer, which is enough to show TLS and the server are up
    deadline = time.time() + 30
    last = None
    while time.time() < deadline:
        try:
            conn = http.client.HTTPSConnection(CLIENT_IP, 8443, context=ctx, timeout=3)
            conn.request("GET", "/")
            r = conn.getresponse()
            r.read()
            note("webhook receiver", status=r.status)
            return
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
            time.sleep(1)
    out = subprocess.run(["docker", "exec", c, "cat", "/tmp/recv.out"], capture_output=True, text=True).stdout[-400:]
    raise RuntimeError(f"the webhook receiver did not come up: {last}; receiver output: {out}")


def hook_rows() -> list[dict]:
    r = subprocess.run(["docker", "exec", R.CLIENT, "cat", "/tmp/hook.log"], capture_output=True, text=True)
    return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]


# ---- cluster ----------------------------------------------------------------------------------------------------

def machine_ids(cluster) -> dict[str, str]:
    return {m.address.split(":")[0]: m.id for m in cluster.machines.list()}


def pods_of(cluster, app_id):
    return cluster.apps.pods(app_id)


def pod_hashes(cluster, app_id, pod_id) -> list[tuple[str, str]]:
    """(plain hash, rotated hash) read from the 'env-hash' line of one pod's log."""
    out = []
    with cluster.apps.logs(app_id, pod_id=pod_id, tail=50) as stream:
        for line in stream:
            m = re.match(r"env-hash plain=([0-9a-f]{64}) rotated=([0-9a-f]{64})$", line.message)
            if m:
                out.append((m.group(1), m.group(2)))
    return out


def wait_apps(cluster, apps, plain_hash, rotated_hash, timeout=240) -> dict:
    """Waits until every app has exactly one live pod, ready, whose own log line shows the two expected hashes."""
    end = time.time() + timeout
    last = {}
    while time.time() < end:
        last = {}
        for a in apps:
            try:
                pods = [p for p in pods_of(cluster, a) if p.state not in ("stopped", "failed", "draining")]
                matches = False
                if len(pods) == 1:
                    matches = (plain_hash, rotated_hash) in pod_hashes(cluster, a, pods[0].id)
                last[a] = {"pods": len(pods), "ready": sum(1 for p in pods if p.ready), "pod_log_matches": matches,
                           "machine": pods[0].machine_id if len(pods) == 1 else None}
            except Exception as e:  # noqa: BLE001
                last[a] = {"error": type(e).__name__}
        if all(v.get("ready", 0) == 1 and v.get("pods") == 1 and v.get("pod_log_matches") for v in last.values()):
            return {"ok": True, "state": last}
        time.sleep(3)
    return {"ok": False, "state": last}


def api_bodies(raw: Raw, apps, hooks) -> list[tuple[str, bytes]]:
    paths = ["/v3/apps", "/v3/secrets", "/v3/webhooks", "/v3/machines", "/v3/cluster/status", "/v3/events", "/v3/tokens",
             "/v3/jobs", "/v3/volumes", "/v3/certificates"]
    for a in apps:
        paths += [f"/v3/apps/{a}", f"/v3/apps/{a}/history", f"/v3/apps/{a}/status", f"/v3/apps/{a}/pods"]
    for h in hooks:
        paths += [f"/v3/webhooks/{h}", f"/v3/webhooks/{h}/deliveries"]
    for n in ("plain-key", "rotated-key", "reg-pass", "hook-key"):
        paths.append(f"/v3/secrets/{n}")
    out = []
    for p in paths:
        st, body = raw.call("GET", p)
        out.append((f"{p} -> {st}", body))
    return out


# ---- scanning ---------------------------------------------------------------------------------------------------

def stop_daemon(m):
    rc, _, err = R.mx(m, "systemctl", "stop", "nca", timeout=180)
    state = R.mx(m, "systemctl", "is-active", "nca")[1].decode().strip()
    return rc, state


def start_daemon(m):
    rc, _, err = R.mx(m, "systemctl", "start", "nca", timeout=120)
    return rc


def scan_machine(m, pats, extra=()):
    dirs = list(SCAN_DIRS)
    with tempfile.TemporaryFile() as errf:
        p = subprocess.Popen(["docker", "exec", R.ctr(m), "tar", "-C", "/", "-cf", "-", *dirs, *extra], stdout=subprocess.PIPE, stderr=errf)
        files, others = S.scan_tar(pats, p.stdout)
        p.stdout.close()
        rc = p.wait()
        errf.seek(0)
        err = errf.read().decode(errors="replace")
    return {"machine": m, "tar_rc": rc, "tar_stderr": redact(err[-400:]), "files": files, "others": others}


def scan_unit(name, pats, data):
    fs = S.scan_bytes(pats, data)
    return {"unit": name, "size": fs.size, "sha256": fs.sha.hexdigest(), "hits": fs.hits()}


def journal_of(m) -> bytes:
    rc, out, err = R.mx(m, "journalctl", "--no-pager", "-o", "cat", timeout=180)
    return out


def full_scan(tag, machines, pats, backup_path, api_units, with_journal=True):
    """One scan: returns {unit: hits-by-form}, the raw per-file results, and the inventory."""
    res = {"tag": tag, "machines": {}, "units": [], "dirs_missing": []}
    for m in machines:
        r = scan_machine(m, pats)
        res["machines"][m] = r
        res["units"].append({"unit": f"{m}:files", "files": len(r["files"]), "bytes": sum(f["size"] for f in r["files"]),
                             "hits": merge([f["hits"] for f in r["files"]])})
        if with_journal:
            j = journal_of(m)
            res["units"].append(scan_unit(f"{m}:journal", pats, j))
    if backup_path:
        res["units"].append(scan_unit("backup-file", pats, Path(backup_path).read_bytes()))
    for name, data in api_units:
        res["units"].append(scan_unit(f"api:{name}", pats, data))
    return res


def merge(hit_dicts):
    out = {}
    for h in hit_dicts:
        for k, v in h.items():
            out[k] = out.get(k, 0) + v
    return out


def summarise(scan_res, labels):
    """{(label, form): count} over all units, and the list of places (unit or file) that hold a hit."""
    totals, places = {}, []
    for u in scan_res["units"]:
        for (label, form), n in S.by_form(u["hits"]).items():
            totals[(label, form)] = totals.get((label, form), 0) + n
    for m, r in scan_res["machines"].items():
        for f in r["files"]:
            for (label, form), n in S.by_form(f["hits"]).items():
                places.append({"machine": m, "file": f["path"], "sentinel": label, "form": form, "count": n})
    for u in scan_res["units"]:
        if not u["unit"].endswith(":files") and u["hits"]:
            for (label, form), n in S.by_form(u["hits"]).items():
                places.append({"unit": u["unit"], "sentinel": label, "form": form, "count": n})
    return totals, places


def write_scan(tag, scan_res):
    with open(OUT / f"inventory-{tag}.tsv", "w") as f:
        f.write("machine\tfile\tsize\tsha256\n")
        for m, r in scan_res["machines"].items():
            for x in r["files"]:
                f.write(f"{m}\t{x['path']}\t{x['size']}\t{x['sha256']}\n")
    with open(OUT / f"units-{tag}.tsv", "w") as f:
        f.write("unit\tsize_or_files\tsha256\thit_sentinel_forms\n")
        for u in scan_res["units"]:
            hits = ",".join(f"{l}/{fm}={n}" for (l, fm), n in sorted(S.by_form(u["hits"]).items())) or "-"
            f.write(f"{u['unit']}\t{u.get('size', u.get('bytes'))}\t{u.get('sha256', '')}\t{hits}\n")


def judge_zero(tag, scan_res, labels, forms=("raw", "hex", "base64", "base64url", "json-bytes")):
    totals, places = summarise(scan_res, labels)
    rows = {f"{l}/{fm}": totals.get((l, fm), 0) for l in labels for fm in forms}
    nonzero = {k: v for k, v in rows.items() if v}
    nfiles = sum(len(r["files"]) for r in scan_res["machines"].values())
    nbytes = sum(f["size"] for r in scan_res["machines"].values() for f in r["files"])
    expect(f"{tag}: 0 hits for every sentinel in every form ({len(labels)} sentinels x {len(forms)} forms)", not nonzero,
           searched_files=nfiles, searched_bytes=nbytes, units=len(scan_res["units"]), nonzero=nonzero, places=places[:40])
    return nonzero, places


# ---- main -------------------------------------------------------------------------------------------------------

def main() -> int:
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--label", default="product")
    args = ap.parse_args()
    OUT = Path(args.out).resolve()
    OUT.mkdir(parents=True, exist_ok=True)
    LOGF = open(OUT / "run.log", "a")
    control = args.label == "control"
    uptime("start")
    log(f"label {args.label}; load {load()}")

    # sentinels: 4 named by the record, the two superseded values of the rotated secret, the removed secret's value
    for label in ("S1", "S2", "S3", "S4", "V0", "V1", "R"):
        SENT[label] = draw()
    REDACT.extend(SENT.values())
    assert len(set(SENT.values())) == len(SENT) and all(len(v.encode()) == 32 for v in SENT.values())
    pats = S.all_patterns(SENT)
    labels = list(SENT)
    note("sentinels", count=len(SENT), bytes_each=32, labels=labels, patterns=len(pats),
         forms_differ=all(base64.b64encode(v.encode()) != base64.urlsafe_b64encode(v.encode()) for v in SENT.values()))
    reg_user = "u" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(10))
    REDACT.append(reg_user)

    make_pki(reg_user, SENT["S3"])
    start_registry()
    note("registry anonymous GET /v2/", status=registry_anonymous_status())
    expect("private registry refuses an anonymous request (401)", OBS["registry anonymous GET /v2/"]["status"] == 401)

    all_m = ("m1", "m2", "m3", "m4")
    trust_and_config(all_m)
    ref = push_image(reg_user, SENT["S3"])
    start_receiver()
    held = {m: R.inner(m, "images", "--format", "{{.Repository}}:{{.Tag}}") for m in all_m}
    expect("no machine holds the app image before the deploy", not any("sec026" in v for v in held.values()), held={m: "sec026" in v for m, v in held.items()})

    # --- the cluster of 3
    key = R.init_cluster("m1", f"sec026-{args.label}")
    for m in ("m2", "m3"):
        rc, body, took = R.join(m, "m1", role="controller")
        if rc:
            raise RuntimeError(f"join {m} exited {rc}: {redact(str(body))[:200]}")
    api = R.Api(R.ip("m1"), key)
    ok = R.wait_until("3 active controllers", lambda: R.machines_active(api, 3), 180, log=log)
    status = api.get("/v3/cluster/status")
    machines = api.items("/v3/machines")
    leader = status.get("leader_id")
    note("cluster", machines=[(m["id"], m["address"], m["role"], m["state"]) for m in machines], leader=leader,
         revision=status.get("revision"), voters=status.get("voter_ids"))
    leader_machine = next((m["address"].split(":")[0] for m in machines if m["id"] == leader), None)
    expect("live cluster of 3 controllers, all active, with a leader", bool(ok) and len(machines) == 3 and all(m["role"] == "controller" for m in machines)
           and leader_machine is not None, leader_machine=leader_machine)
    uptime("cluster up")
    for m in CONTROLLERS:
        note(f"config of {m} after the cluster formed", line=R.mx(m, "grep", "snapshot_logs_since_last", "/etc/nca/config.json")[1].decode().strip())
    raw = Raw(R.ip("m1"), key)
    cluster = Cluster(f"https://{R.ip('m1')}:7400", api_key=key, timeout="30s")
    ids = machine_ids(cluster)
    for m in CONTROLLERS:
        cluster.machines.label(ids[R.ip(m)], {"sec026": m})

    # --- secrets
    def put_secret(name, value):
        st, body = raw.call("PUT", f"/v3/secrets/{name}", {"value": value})
        return st, json.loads(body or b"{}")

    s = {}
    s["plain-key"] = put_secret("plain-key", SENT["S1"])
    s["reg-pass"] = put_secret("reg-pass", SENT["S3"])
    s["hook-key"] = put_secret("hook-key", SENT["S4"])
    s["gone"] = put_secret("gone", SENT["R"])
    s["rotated-key"] = put_secret("rotated-key", SENT["V0"])
    expect("secrets.set of plain-key, reg-pass, hook-key, gone, rotated-key answered 200 (version 1 each)",
           all(st == 200 and b.get("version") == 1 for st, b in s.values()), answers={k: (v[0], v[1].get("version")) for k, v in s.items()})

    # --- apps with a private image, and the webhook
    apps = [f"sec026-{m}" for m in ("a", "b", "c")]
    declared = []
    for a, m in zip(apps, CONTROLLERS):
        declared.append(App(a, image=PrivateImage(ref, credentials=Login(username=reg_user, password=Secret("reg-pass"))),
                            command=APP_COMMAND, env={"PLAIN": Secret("plain-key"), "ROTATED": Secret("rotated-key")},
                            port=None, reserved_cpu=0.1, reserved_memory="64Mi", requires={"sec026": m}))
    t = time.time()
    dep = cluster.deploy(*declared)
    expect("deploy of 3 apps with PrivateImage(Login(password=Secret)) and secret environment accepted", dep is not None, took=round(time.time() - t, 1))
    r1 = wait_apps(cluster, apps, sha(SENT["S1"]), sha(SENT["V0"]))
    expect("workload started with the secrets: 3 apps, one ready pod each, the pod's own hash of PLAIN is S1 and of ROTATED is V0", r1["ok"], state=r1["state"])
    pods = {a: [(p.machine_id, p.ready, p.state) for p in pods_of(cluster, a)] for a in apps}
    expect("the three pods run on three different machines", len({p[0][0] for p in pods.values()}) == 3, pods=pods)
    pulled = {m: ("sec026" in R.inner(m, "images", "--format", "{{.Repository}}:{{.Tag}}")) for m in CONTROLLERS}
    expect("each of the 3 machines pulled the image from the private registry", all(pulled.values()), pulled=pulled)

    hook = Webhook("sec026-hook", url=HOOK_URL, events=["pod.*"], secret=Secret("hook-key"))
    cluster.deploy(hook)
    time.sleep(1)

    # --- rotations (two more sets of rotated-key), each one rolls the apps
    for label, want in (("V1", "V1"), ("S2", "S2")):
        st, body = put_secret("rotated-key", SENT[label])
        expect(f"secrets.set (rotation) of rotated-key to {label} answered 200", st == 200, version=body.get("version"))
        r = wait_apps(cluster, apps, sha(SENT["S1"]), sha(SENT[want]))
        expect(f"after the rotation to {label} every app has one ready pod started with {label}", r["ok"], state=r["state"])
    st, body = raw.call("GET", "/v3/secrets/rotated-key")
    expect("rotated-key is at version 3 (set three times)", json.loads(body).get("version") == 3, version=json.loads(body).get("version"))

    # --- webhook delivery
    t = cluster.webhooks.test("sec026-hook")
    note("webhooks.test", result=repr(t)[:200])
    time.sleep(3)
    rows = hook_rows()
    verified = [r for r in rows if r["verified"]]
    peers = sorted({r["peer"] for r in rows})
    pod_types = sorted({r["type"] for r in verified})
    expect("webhook delivered: the receiver verified the signature made with the hook-key secret on every delivery", rows and len(verified) == len(rows),
           deliveries=len(rows), verified=len(verified), types=pod_types, sender_addresses=peers)
    deliveries = cluster.webhooks.deliveries("sec026-hook")
    note("deliveries in the API", count=len(deliveries), states=sorted({getattr(d, "state", "?") for d in deliveries}))

    # --- remove
    cluster.secrets.remove("gone")
    names = sorted(x.id if hasattr(x, "id") else getattr(x, "name", "?") for x in cluster.secrets.list())
    expect("secrets.remove of gone: it is no longer listed", "gone" not in names, listed=names)

    # --- scan "pre": the daemons run and the log still holds the writes of the sentinels (extra; the PASS scan comes after compaction)
    scanpre = full_scan("scanpre", CONTROLLERS, pats, None, [], with_journal=False)
    write_scan("scanpre", scanpre)
    judge_zero("scan pre (extra: daemons running, before the log is compacted, the log still holds every write above)", scanpre, labels)
    pre = {m: compaction(m) for m in CONTROLLERS}
    note("raft.db before the filler writes: rows, lowest and highest index, purged id", per_machine={m: (c.get("log_rows_min_max_idx"), c.get("purged")) for m, c in pre.items()})

    # --- compaction: more writes than the log keeps behind a snapshot
    t = time.time()
    bad = 0
    for i in range(FILLER):
        st, _ = raw.call("PUT", "/v3/secrets/filler", {"value": os.urandom(12).hex() + f"-{i}"})
        bad += st != 200
    note("filler writes", count=FILLER, failed=bad, seconds=round(time.time() - t, 1), load=load())
    expect(f"{FILLER} further secret writes (log compaction) all answered 200", bad == 0, failed=bad)
    cluster.secrets.remove("filler")

    # --- reads kept in memory, backup
    history = {a: cluster.apps.history(a) for a in apps}
    note("apps.history", revisions={a: len(h) for a, h in history.items()},
         specs_hold_secret_references_only={a: all(("secret" in json.dumps(r.spec)) for r in h) for a, h in history.items()},
         sample_env={a: (history[a][0].spec.get("env") if history[a] else None) for a in apps[:1]})
    api_units = api_bodies(raw, apps, ["sec026-hook"])
    pst, pbody = raw.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": d.to_dict()} for d in declared], "refresh_images": False,
                                                 "dry_run": True, "adopt": []})
    api_units.append((f"preview of the 3 apps -> {pst}", pbody))
    note("preview of the 3 apps (dry run)", status=pst, bytes=len(pbody))
    reg_log = subprocess.run(["docker", "logs", f"{P}-regbasic"], capture_output=True, timeout=60)  # the registry logs to stderr
    reg_rows = []
    for line in (reg_log.stdout + reg_log.stderr).decode(errors="replace").splitlines():
        try:
            reg_rows.append(json.loads(line))
        except ValueError:
            pass
    pulls = {}
    for r in reg_rows:
        uri = r.get("http.request.uri", "")
        if r.get("http.request.method") == "GET" and ("/manifests/" in uri or "/blobs/" in uri) and r.get("http.response.status") == 200:
            ip_ = r.get("http.request.remoteaddr", "").rsplit(":", 1)[0]
            kind = "manifest" if "/manifests/" in uri else "blob"
            pulls[f"{ip_} {kind}"] = pulls.get(f"{ip_} {kind}", 0) + 1
    anon = sum(1 for r in reg_rows if r.get("http.response.status") == 401)
    note("private registry log: authenticated 200 GETs by source address and kind", pulls=pulls, answers_401=anon)
    expect("the registry served authenticated pulls to each of the 3 machines", all(any(k.startswith(R.ip(m) + " ") for k in pulls) for m in CONTROLLERS), pulls=pulls)

    b = R.backup("m1", "sec026")
    expect("nca cluster backup written (and the restore authority)", b["rc_backup"] == 0 and b["rc_authority"] == 0 and b["db"]["bytes"] > 0,
           bytes=b["db"]["bytes"], sha256=b["db"]["sha256"], took=round(b["took"], 1))
    uptime("before scan 1")

    # runtime record (a stated limitation): the workload's env is in the container runtime's own files
    limit = {}
    for m in CONTROLLERS:
        r = scan_machine_runtime(m, pats)
        limit[m] = r
    note("limitation: sentinel forms in the container runtime's data (not part of the 0-hit rule)", per_machine=limit)

    # --- scan 0 (extra): the same files while the daemons run, which also reaches /run/nca
    scan0 = full_scan("scan0", CONTROLLERS, pats, None, [], with_journal=False)
    write_scan("scan0", scan0)
    judge_zero("scan 0 (extra: the daemons still running; includes /run/nca)", scan0, labels)
    note("scan 0 inventory", names={m: sorted({"/".join(f["path"].split("/")[:4]) for f in r["files"]}) for m, r in scan0["machines"].items()},
         others={m: r["others"] for m, r in scan0["machines"].items()})

    # --- scan 1: daemons stopped
    for m in CONTROLLERS:
        rc, st = stop_daemon(m)
        expect(f"daemon stopped on {m}", st != "active", rc=rc, state=st)
    t = time.time()
    scan1 = full_scan("scan1", CONTROLLERS, pats, b["db"]["path"], api_units)
    note("scan 1 took", seconds=round(time.time() - t, 1), load=load())
    write_scan("scan1", scan1)
    nz1, places1 = judge_zero("scan 1 (after set, rotate, remove, registry login, webhook, workload, compaction, backup)", scan1, labels)
    missing = {m: [d for d in SCAN_DIRS if not any(f["path"].startswith(d) for f in r["files"])] for m, r in scan1["machines"].items()}
    note("scan 1 inventory", files={m: len(r["files"]) for m, r in scan1["machines"].items()},
         bytes={m: sum(f["size"] for f in r["files"]) for m, r in scan1["machines"].items()},
         dirs_without_files=missing, tar_rc={m: r["tar_rc"] for m, r in scan1["machines"].items()},
         tar_stderr={m: r["tar_stderr"] for m, r in scan1["machines"].items() if r["tar_stderr"].strip()},
         names={m: sorted({"/".join(f["path"].split("/")[:4]) for f in r["files"]}) for m, r in scan1["machines"].items()})
    comp = {m: compaction(m) for m in CONTROLLERS}
    note("compaction state of each controller's raft.db and snapshot.db", per_machine=comp)
    expect("log compaction happened on each controller (a purged log id and a snapshot file)", all(c.get("purged") and c.get("snapshot_file") for c in comp.values()), per_machine=comp)

    # --- positive control
    plants = [("m1", "raw", "S1"), ("m2", "hex", "S3"), ("m3", "base64", "S4"), ("m1", "base64url", "S2"), ("m2", "json-bytes", "V0")]
    planted = {}
    for m, form, label in plants:
        p = next(x for x in S.patterns(label, SENT[label]) if x[1] == form and x[2] in ("raw", "lower", "padded", "comma"))
        path = f"/var/lib/nca/sec026-planted-{form}"
        sh("docker", "exec", "-i", R.ctr(m), "sh", "-c", f"cat > {path}", input=b"planted by the check: " + p[3] + b"\n")
        planted[(m, path)] = (label, form)
    scanp = full_scan("plant", CONTROLLERS, pats, None, [], with_journal=False)
    found = {}
    for m, r in scanp["machines"].items():
        for f in r["files"]:
            if "sec026-planted" in f["path"]:
                found[(m, "/" + f["path"])] = {f"{l}/{fm}": n for (l, fm), n in S.by_form(f["hits"]).items()}
    detail = {f"{m}:{p}": found.get((m, p)) for (m, p) in planted}
    variants = {f"{m}:{path}": sorted(f"{l}/{fm}/{v}" for (l, fm, v) in f["hits"]) for m, r in scanp["machines"].items() for f in r["files"]
                for path in ["/" + f["path"]] if "sec026-planted" in f["path"]}
    note("variants matched in the planted files", variants=variants)
    exact = all(found.get((m, p)) is not None and set(found[(m, p)]) >= {f"{l}/{fm}"} and not any(k.split("/")[0] != l for k in found[(m, p)])
                for (m, p), (l, fm) in planted.items())
    expect("positive control: a sentinel planted in a file under /var/lib/nca is found, in each of the four forms, in the file it was planted in, and no other sentinel is reported in those files",
           exact, planted={f"{m}:{p}": f"{l}/{fm}" for (m, p), (l, fm) in planted.items()}, found=detail)
    other_nonzero = {}
    for m, r in scanp["machines"].items():
        for f in r["files"]:
            if "sec026-planted" not in f["path"] and f["hits"]:
                other_nonzero[f"{m}:{f['path']}"] = {f"{l}/{fm}": n for (l, fm), n in S.by_form(f["hits"]).items()}
    note("hits outside the planted files in the positive-control scan", files=other_nonzero)
    for (m, p) in planted:
        sh("docker", "exec", R.ctr(m), "rm", "-f", p)

    # --- scan 2: after a daemon restart
    for m in CONTROLLERS:
        start_daemon(m)

    def healthy():
        st = api.get("/v3/cluster/status")
        return st.get("leader_id") and R.machines_active(api, 3)
    h = R.wait_until("cluster after restart", healthy, 240, log=log)
    api = R.Api(R.ip("m1"), key)
    raw = Raw(R.ip("m1"), key)
    r2 = wait_apps(Cluster(f"https://{R.ip('m1')}:7400", api_key=key, timeout="30s"), apps, sha(SENT["S1"]), sha(SENT["S2"]), timeout=180)
    expect("after the restart of the 3 daemons the cluster is back (leader, 3 active) and the 3 apps run with their secrets", bool(h) and r2["ok"], state=r2["state"])
    time.sleep(5)
    api_units2 = api_bodies(raw, apps, ["sec026-hook"])
    for m in CONTROLLERS:
        stop_daemon(m)
    scan2 = full_scan("scan2", CONTROLLERS, pats, b["db"]["path"], api_units2)
    write_scan("scan2", scan2)
    judge_zero("scan 2 (after a restart of the daemons)", scan2, labels)
    uptime("after scan 2")

    # --- restore on m4 (the old daemons stay stopped)
    res = R.restore("m4", b, f"sec026-restored-{args.label}")
    expect("nca init --restore on a fresh machine succeeded", res["rc"] == 0 and res["key"], rc=res["rc"], stderr=redact(res["stderr"]), took=round(res["t_end"] - res["t_start"], 1))
    if res["key"]:
        rapi = R.Api(R.ip("m4"), res["key"])
        okr = R.wait_until("restored cluster answers", lambda: rapi.get("/v3/secrets"), 90, log=log)
        secs = sorted(x["id"] if "id" in x else x.get("name") for x in rapi.items("/v3/secrets")) if okr else None
        appl = sorted(x["id"] for x in rapi.items("/v3/apps")) if okr else None
        note("restored cluster", secrets=secs, apps=appl)
        expect("the restored cluster holds the secrets and the apps of the backup", okr and secs == ["hook-key", "plain-key", "reg-pass", "rotated-key"] and appl == apps,
               secrets=secs, apps=appl)
        rcluster = Cluster(f"https://{R.ip('m4')}:7400", api_key=res["key"], timeout="30s")
        try:
            rids = machine_ids(rcluster)
            rcluster.machines.label(rids[R.ip("m4")], {"sec026": "m1"})
            rr = wait_apps(rcluster, [apps[0]], sha(SENT["S1"]), sha(SENT["S2"]), timeout=180)
            note("restored cluster starts an app with the restored secrets and pulls with the restored registry password (observation)", result=rr)
        except Exception as e:  # noqa: BLE001
            note("restored cluster start of an app (observation)", error=redact(f"{type(e).__name__}: {e}")[:300])
        rapi_units = api_bodies(Raw(R.ip("m4"), res["key"]), apps, ["sec026-hook"])
    else:
        rapi_units = []
    stop_daemon("m4")
    scan3 = full_scan("scan3", ("m4",), pats, b["db"]["path"], rapi_units)
    write_scan("scan3", scan3)
    judge_zero("scan 3 (m4 after the restore)", scan3, labels)
    uptime("end")

    # --- the run's own files hold no sentinel
    (OUT / "checks.json").write_text(json.dumps({"checks": CHECKS, "observations": OBS}, indent=1, default=str))
    LOGF.flush()
    hits = []
    for pth in sorted(OUT.rglob("*")):
        if pth.is_file():
            fs = S.scan_bytes(pats, pth.read_bytes())
            if fs.hits():
                hits.append(str(pth.name))
    # the final scan comes after checks.json is written, so that the check covers it too
    expect("the evidence files of this run hold no sentinel in any form", not hits, files=hits)
    (OUT / "checks.json").write_text(json.dumps({"checks": CHECKS, "observations": OBS}, indent=1, default=str))

    failed = [c["name"] for c in CHECKS if not c["ok"]]
    zero_names = [c for c in CHECKS if c["name"].startswith("scan ") and "0 hits" in c["name"]]
    if control:
        s1_only = nz1 and all(k.startswith("S1/") for k in nz1) and "S1/raw" in nz1
        log(f"CONTROL: scan 1 hits {nz1}; places {len(places1)}; only S1 raw: {s1_only}")
        log(f"CONTROL: expectations not met: {len(failed)}")
        return 0 if (s1_only and any("scan 1" in n for n in failed)) else 1
    log(f"PRODUCT: {len(CHECKS) - len(failed)} of {len(CHECKS)} expectations met; not met: {failed}")
    return 0 if not failed else 1


def compaction(m) -> dict:
    out = {}
    q = lambda sql: R.mx(m, "sqlite3", "-readonly", "-separator", "|", "/var/lib/nca/raft.db", sql)[1].decode().strip()  # noqa: E731
    try:
        out["log_rows_min_max_idx"] = q("select count(*), min(idx), max(idx) from log")
        out["meta"] = q("select key, length(value) from meta order by key").split("\n")
        out["purged"] = q("select substr(value, 1, 200) from meta where key = 'purged'")
        out["snapshot_meta_len"] = q("select length(value) from meta where key = 'snapshot'")
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}"
    rc, o, _ = R.mx(m, "sh", "-c", "ls -l --time-style=+%H:%M:%S /var/lib/nca/snapshot.db 2>/dev/null | awk '{print $5, $6}'")
    out["snapshot_file"] = o.decode().strip()
    return out


def scan_machine_runtime(m, pats) -> dict:
    """Count of the sentinel forms in the container runtime's files of the workload (the stated limitation), by label and form."""
    with tempfile.TemporaryFile() as errf:
        p = subprocess.Popen(["docker", "exec", R.ctr(m), "tar", "-C", "/", "-cf", "-", "var/lib/docker/containers"], stdout=subprocess.PIPE, stderr=errf)
        files, _ = S.scan_tar(pats, p.stdout)
        p.stdout.close()
        p.wait()
    totals = {}
    for f in files:
        for (label, form), n in S.by_form(f["hits"]).items():
            totals[f"{label}/{form}"] = totals.get(f"{label}/{form}", 0) + 1
    return {"files_searched": len(files), "files_with_hit": totals}


if __name__ == "__main__":
    try:
        rc = main()
    except Exception as exc:  # noqa: BLE001
        msg = redact("".join(traceback.format_exception(exc))[-2500:])
        print("HARNESS EXCEPTION:\n" + msg, flush=True)
        if LOGF:
            LOGF.write("HARNESS EXCEPTION:\n" + msg + "\n")
            LOGF.flush()
        try:
            (OUT / "checks.json").write_text(json.dumps({"checks": CHECKS, "observations": OBS}, indent=1, default=str))
        except Exception:  # noqa: BLE001
            pass
        rc = 3
    sys.exit(rc)
