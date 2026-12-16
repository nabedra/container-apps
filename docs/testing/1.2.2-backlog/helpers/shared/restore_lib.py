#!/usr/bin/env python3
"""Host-side helpers for checks that back up a cluster, restore it on a fresh machine and join another one
(REC-027, REC-028). Standard library only; runs on the WSL host beside a fleet made by ``fleet.sh``.

The cluster is chosen by the environment: ``LIVE_PREFIX`` (``nca-bl-xxx``), ``LIVE_SUBNET_PREFIX`` (``172.31.N``),
``LIVE_WORK`` (default ``~/nca123/live-$LIVE_PREFIX``; keys and backup files are kept there, mode 0600, and never
printed or copied into a log). Machine ``mK`` is the container ``<prefix>-mK`` at ``<subnet>.1K``; the client
container ``<prefix>-client`` holds the SDK (``/sdk/src``).

    import restore_lib as R
    key = R.init_cluster("m1", "name")                  # nca init; the admin key goes to $LIVE_WORK/key-<tag>
    R.join("m2", "m1", role="controller")               # invite on m1, join on m2 (token stays in memory)
    api = R.Api(R.ip("m1"), key)                        # raw /v3 client (TLS with the CA carried in the key)
    b = R.backup("m1", "tag")                           # nca cluster backup + restore-authority -> files in $LIVE_WORK
    r = R.restore("m4", b, "restored-name", "tag")      # nca init --restore on a fresh machine
    R.join("m5", "m4", role="worker", labels={"k": "v"})    # a machine joins the restored cluster
    R.sdk(R.ip("m4"), r["key"], "print(len(cluster.machines.list()))")   # a snippet through the SDK, in the client

A key is only ever held in a Python variable or written under ``$LIVE_WORK``; nothing here logs one.
"""
import base64
import hashlib
import http.client
import json
import os
import ssl
import subprocess
import time

P = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{P}"))
CLIENT = f"{P}-client"
REGISTRY = f"{SUBNET}.29:5000"
os.makedirs(WORK, exist_ok=True)


def ip(m):
    return f"{SUBNET}.1{m[1:]}"


def ctr(m):
    return f"{P}-{m}"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def load():
    return open("/proc/loadavg").read().split()[0]


def run(cmd, input=None, timeout=300, env=None):
    r = subprocess.run(cmd, input=input, capture_output=True, timeout=timeout, env=env)
    return r.returncode, r.stdout, r.stderr


def mx(m, *cmd, input=None, timeout=300):
    """A command inside machine ``m``'s container: (rc, stdout bytes, stderr bytes)."""
    return run(["docker", "exec", "-i", ctr(m), *cmd], input=input, timeout=timeout)


def inner(m, *cmd, timeout=120):
    """A command of the machine's inner Docker (``docker ...`` inside the container): stdout text."""
    rc, out, err = mx(m, "docker", *cmd, timeout=timeout)
    if rc:
        raise RuntimeError(f"{m}: docker {' '.join(cmd)} exited {rc}: {err.decode(errors='replace')[:200]}")
    return out.decode()


def nca(m, *args, input=None, timeout=300):
    """``nca --json ARGS`` on machine ``m``: (rc, parsed JSON, or the text of stdout + stderr)."""
    rc, out, err = mx(m, "nca", "--json", *args, input=input, timeout=timeout)
    try:
        return rc, json.loads(out)
    except ValueError:
        return rc, out.decode(errors="replace").strip() + err.decode(errors="replace").strip()


def wait_until(what, fn, timeout, every=2, log=None):
    """Call ``fn`` every ``every`` s until it returns something true (returned), or None after ``timeout`` s."""
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001 - the cluster may still be coming up
            last = repr(e)[:120]
        time.sleep(every)
    if log:
        log(f"TIMEOUT {what}: {last}")
    return None


# ---- the raw admin API ------------------------------------------------------------------------------------

def key_meta(key):
    meta = key.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))


def ca_pem(key):
    ca = key_meta(key)["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    return "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(base64.b64decode(ca)).decode() + "-----END CERTIFICATE-----\n"


class Api:
    """``https://host:7400`` with the key as bearer and the CA of ``ca_from`` (default: the key itself) as the only trust anchor."""

    def __init__(self, host, key, ca_from=None):
        self.host, self.key = host, key
        self.ctx = ssl.create_default_context(cadata=ca_pem(ca_from or key))

    def call(self, method, path, params=None, body=None, timeout=30):
        if params:
            path += "?" + "&".join(f"{k}={v}" for k, v in params.items())
        c = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=timeout)
        try:
            headers = {"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3"}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                headers["Content-Type"] = "application/json"
            c.request(method, path, body=data, headers=headers)
            r = c.getresponse()
            raw = r.read()
            try:
                return r.status, json.loads(raw)
            except ValueError:
                return r.status, raw.decode(errors="replace")[:300]
        finally:
            c.close()

    def get(self, path, params=None, timeout=30):
        st, body = self.call("GET", path, params, timeout=timeout)
        if st != 200:
            raise RuntimeError(f"GET {path} -> {st} {str(body)[:200]}")
        return body

    def items(self, path, params=None):
        params = dict(params or {}, limit=1000)
        out = []
        while True:
            body = self.get(path, params)
            out += body["items"]
            if not body.get("next_page_token"):
                return out
            params["page_token"] = body["next_page_token"]


# ---- the SDK in the client container ------------------------------------------------------------------------

def sdk(endpoint_ip, key, code, image=None, timeout=600):
    """Run a Python snippet in the client container with ``cluster`` (an SDK ``Cluster``) bound to the endpoint.
    Returns (rc, stdout, stderr) as text. ``NCA_FIXTURE_IMAGE`` is ``image`` if given."""
    env = dict(os.environ, NCA_ENDPOINT=f"https://{endpoint_ip}:7400", NCA_API_KEY=key, PYTHONPATH="/sdk/src")
    if image:
        env["NCA_FIXTURE_IMAGE"] = image
    prog = ("from nabedra_container_apps import *\nimport nabedra_container_apps as nca_sdk, json, sys, time\n"
            "with Cluster.from_env() as cluster:\n" + "".join("    " + line + "\n" for line in code.splitlines()))
    rc, out, err = run(["docker", "exec", "-i", "-e", "NCA_ENDPOINT", "-e", "NCA_API_KEY", "-e", "PYTHONPATH",
                        *(["-e", "NCA_FIXTURE_IMAGE"] if image else []), CLIENT, "python3", "-"],
                       input=prog.encode(), timeout=timeout, env=env)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


# ---- cluster life: init, join, backup, restore ----------------------------------------------------------------

def keyfile(tag):
    return os.path.join(WORK, f"key-{tag}")


def save_key(tag, key):
    with open(keyfile(tag), "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(key)


def read_key(tag):
    with open(keyfile(tag)) as f:
        return f.read().strip()


def init_cluster(m, name, tag="src", extra=()):
    """``nca init`` on ``m``. The admin key is saved as ``$LIVE_WORK/key-<tag>`` and returned."""
    rc, out, err = mx(m, "nca", "--json", "init", "--name", name, "--advertise", f"{ip(m)}:7400", *extra)
    try:
        key = json.loads(out)["api_key"]
    except (ValueError, KeyError):
        raise RuntimeError(f"init on {m} exited {rc}: {err.decode(errors='replace')[:200]}")
    save_key(tag, key)
    return key


def invite(peer, role="worker", labels=None, expires="15m"):
    """A join token issued on ``peer`` (printed once; returned, never logged). Labels only for a worker."""
    args = ["machine", "invite", "--role", role, "--expires-in", expires]
    for k, v in (labels or {}).items():
        args += ["--label", f"{k}={v}"]
    rc, body = nca(peer, *args)
    if rc or not isinstance(body, dict) or "value" not in body:
        raise RuntimeError(f"invite on {peer} exited {rc}: {str(body)[:120]}")
    return body["value"]


def join(m, peer, role="controller", labels=None, ingress=False):
    """Invite on ``peer`` and join ``m`` with the token. Returns (rc, result JSON or text, seconds the join took)."""
    token = invite(peer, role, labels)
    args = ["join", "--peer", f"{ip(peer)}:7400", "--token-stdin", "--advertise", f"{ip(m)}:7400"]
    if ingress:
        args.append("--ingress")
    t = time.time()
    rc, body = nca(m, *args, input=(token + "\n").encode())
    return rc, body, time.time() - t


def machines_active(api, n):
    ms = api.items("/v3/machines")
    return len(ms) == n and all(m["state"] == "active" for m in ms)


def backup(m, tag, name="b"):
    """A backup and the restore authority of the cluster ``m`` belongs to, written to ``$LIVE_WORK/<tag>-<name>.db`` and
    ``...-authority.json`` (0600). Returns the paths, sizes, sha256 of both files and the seconds it took."""
    t0 = time.time()
    rc_b, out_b = nca(m, "cluster", "backup", "--out", f"/root/{tag}-{name}.db")
    rc_a, out_a = nca(m, "cluster", "restore-authority", "--out", f"/root/{tag}-{name}-authority.json")
    took = time.time() - t0
    res = {"rc_backup": rc_b, "rc_authority": rc_a, "took": took, "tag": tag, "name": name}
    for suffix in (".db", "-authority.json"):
        path = os.path.join(WORK, f"{tag}-{name}{suffix}")
        rc, _, _ = run(["docker", "cp", f"{ctr(m)}:/root/{tag}-{name}{suffix}", path])
        os.chmod(path, 0o600)
        data = open(path, "rb").read()
        res["db" if suffix == ".db" else "authority"] = {"path": path, "bytes": len(data), "sha256": sha(data), "rc_cp": rc}
    res["authority_printed_ok"] = res["authority"]["sha256"] in json.dumps(out_a)
    return res


def restore(m, b, name, tag="restored"):
    """``nca init --restore`` on the fresh machine ``m`` with the files of ``backup()``. The new admin key is saved as
    ``$LIVE_WORK/key-<tag>``. Returns {rc, key, t_start, t_end (wall-clock seconds around the command), body (without
    the key), stderr}."""
    for src in (b["db"], b["authority"]):
        run(["docker", "cp", src["path"], f"{ctr(m)}:/root/{os.path.basename(src['path'])}"])
    t0 = time.time()
    rc, out, err = mx(m, "nca", "--json", "init", "--name", name, "--advertise", f"{ip(m)}:7400",
                      "--restore", f"/root/{os.path.basename(b['db']['path'])}",
                      "--restore-authority", f"/root/{os.path.basename(b['authority']['path'])}",
                      "--restore-authority-sha256", b["authority"]["sha256"])
    t1 = time.time()
    res = {"rc": rc, "key": None, "t_start": t0, "t_end": t1, "body": None, "stderr": err.decode(errors="replace")[-300:]}
    try:
        body = json.loads(out)
        res["key"] = body.pop("api_key", None)
        res["body"] = body
    except ValueError:
        res["body"] = out.decode(errors="replace")[:200]
    if res["key"]:
        save_key(tag, res["key"])
    return res


def inner_ps(m):
    """``docker ps -a`` of machine ``m``'s inner Docker: rows (name, status, image, labels dict), never an error (a
    stopped machine gives [])."""
    rc, out, _ = mx(m, "docker", "ps", "-a", "--no-trunc", "--format",
                    '{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Image}}\t{{.CreatedAt}}\t{{.Label "nca.alloc"}}', timeout=60)
    rows = []
    for line in out.decode(errors="replace").splitlines():
        f = line.split("\t")
        if len(f) >= 6:
            rows.append({"id": f[0], "name": f[1], "status": f[2], "image": f[3], "created": f[4], "alloc": f[5]})
    return rows
