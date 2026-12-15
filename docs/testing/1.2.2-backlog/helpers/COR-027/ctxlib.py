"""COR-027 helpers: direct admin API reads with a given key, and commands in the client container.
Standard library only, run on the WSL host. Keys are read from files under $LIVE_WORK and are never
printed or put on a command line (the client gets them on stdin)."""

import base64
import hashlib
import http.client
import json
import os
import ssl
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import live  # noqa: E402

PREFIX = live.PREFIX
SUBNET = live.SUBNET
WORK = live.WORK
CLIENT = f"{PREFIX}-cli"
NCA_IN_CLIENT = "/usr/local/bin/nca"


def read_key(name):
    with open(os.path.join(WORK, name)) as f:
        return f.read().strip()


def ca_of(key):
    meta = key.split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    body = base64.encodebytes(base64.b64decode(ca)).decode()
    return f"-----BEGIN CERTIFICATE-----\n{body}-----END CERTIFICATE-----\n"


def api(machine, key, method, path, body=None, headers=None):
    """One request straight to the machine's admin API, trusting only the CA inside the key.
    Returns (status, parsed JSON or text)."""
    ctx = ssl.create_default_context(cadata=ca_of(key))
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx, timeout=60)
    h = {"Authorization": "Bearer " + key, "X-NCA-API-Version": "3"}
    h.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        raw = r.read().decode(errors="replace")
    finally:
        conn.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw


def sh(argv, input=None, timeout=120):
    """Run a host command; return (exit code, stdout, stderr). Never logs argv or input."""
    r = subprocess.run(argv, input=input, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def cx(user, *cmd, input=None, timeout=120):
    """Run a command in the client container as `user` (root or a login name) with its own HOME."""
    home = "/root" if user == "root" else f"/home/{user}"
    return sh(["docker", "exec", "-i", "-u", user, "-e", f"HOME={home}", CLIENT, *cmd],
              input=input, timeout=timeout)


def nca(user, *args, input=None, timeout=120):
    return cx(user, NCA_IN_CLIENT, *args, input=input, timeout=timeout)


def nca_json(user, *args, input=None):
    rc, out, err = nca(user, "--json", *args, input=input)
    try:
        return rc, json.loads(out), err
    except ValueError:
        return rc, out, err


def read_file(container, path):
    rc, out, err = sh(["docker", "exec", container, "cat", path])
    if rc:
        raise FileNotFoundError(f"{container}:{path}: {err.strip()}")
    return out


def sha256_config(machine):
    """sha256 of /etc/nca/config.json on a machine (the file is never printed)."""
    rc, out, err = sh(["docker", "exec", live.container(machine), "sha256sum", "/etc/nca/config.json"])
    if rc:
        raise RuntimeError(f"{machine}: {err.strip()}")
    return out.split()[0]


def contexts_summary(container, home):
    """Report a contexts.json without any secret: whether it parses, its mode, the context names,
    the current mark, and the endpoint of each name. Returns a dict."""
    path = f"{home}/.config/nca/contexts.json"
    rc, out, err = sh(["docker", "exec", container, "stat", "-c", "%a %U", path])
    if rc:
        return {"exists": False}
    mode, owner = out.split()
    raw = read_file(container, path)
    summary = {"exists": True, "mode": mode, "owner": owner, "sha256": hashlib.sha256(raw.encode()).hexdigest()}
    try:
        doc = json.loads(raw)
    except ValueError as e:
        summary["parses"] = False
        summary["error"] = str(e)[:80]
        return summary
    summary["parses"] = True
    summary["shape"] = shape(doc)
    ctxs = doc.get("contexts", doc) if isinstance(doc, dict) else doc
    names = []
    if isinstance(ctxs, dict):
        names = sorted(ctxs)
        summary["endpoints"] = {n: (ctxs[n].get("endpoint") if isinstance(ctxs[n], dict) else None) for n in names}
    elif isinstance(ctxs, list):
        names = sorted(c.get("name") for c in ctxs if isinstance(c, dict))
        summary["endpoints"] = {c.get("name"): c.get("endpoint") for c in ctxs if isinstance(c, dict)}
    summary["names"] = names
    summary["current"] = doc.get("current") if isinstance(doc, dict) else None
    return summary


def shape(v):
    """The structure of a JSON value with every string replaced by its kind: keys only."""
    if isinstance(v, dict):
        return {k: shape(x) for k, x in v.items()}
    if isinstance(v, list):
        return [shape(x) for x in v[:2]]
    if isinstance(v, str):
        return "str"
    return type(v).__name__
