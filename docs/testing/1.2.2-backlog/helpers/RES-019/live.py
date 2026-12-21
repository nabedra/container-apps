#!/usr/bin/env python3
"""Small helpers for live checks against a Docker fixture cluster (``~/nca123/bin/live``).

Run on the WSL host, standard library only. The cluster is chosen by the same environment
variables as ``live``: ``LIVE_PREFIX`` (container prefix), ``LIVE_SUBNET_PREFIX`` (``172.31.<n>``)
and ``LIVE_WORK`` (default ``~/nca123/live-$LIVE_PREFIX``, where ``live enroll`` keeps ``api_key``).

    import live
    live.ip_of("m2")                              # "172.31.241.12"
    live.cli("m1", "machines")                    # `nca --json machines` on machine m1, parsed
    live.mx("m1", "ip", "-o", "addr")             # a command in machine m1's container, stdout text
    live.wait_until("4 machines", lambda: len(live.cli("m1", "machines")["items"]) == 4, 120)
    ca = live.ca_pem()                            # the cluster CA from the admin API key
    live.ADMIN_PORT                               # 7400, the admin and peer API

Machines are named m1..m7 and sit at ``<subnet>.1<n>``; the machine containers are
``<prefix>-m<n>``. Nothing here prints or logs the API key.
"""

import base64
import json
import os
import subprocess
import time

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl")
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.240")
WORK = os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}"))
ADMIN_PORT = 7400


def ip_of(machine):
    """Address of machine ``m<n>`` (n = 1..7): ``<subnet>.1<n>``."""
    return f"{SUBNET}.1{int(machine[1:])}"


def container(machine):
    return f"{PREFIX}-{machine}"


def mx(machine, *cmd, input=None, timeout=120, check=True):
    """Run ``cmd`` inside the machine's container (``docker exec``); return stdout as text.
    Raises ``RuntimeError`` with stderr on a non-zero exit when ``check`` is true."""
    r = subprocess.run(["docker", "exec", "-i", container(machine), *cmd], input=input,
                       capture_output=True, text=True, timeout=timeout)
    if check and r.returncode:
        raise RuntimeError(f"{machine}: {' '.join(cmd)} exited {r.returncode}: {r.stderr.strip()}")
    return r.stdout


def cli(machine, *args, timeout=120):
    """``nca --json <args>`` on the machine; the parsed JSON, or the text if it is not JSON."""
    out = mx(machine, "nca", "--json", *args, timeout=timeout)
    try:
        return json.loads(out)
    except ValueError:
        return out


def wait_until(description, predicate, timeout=120, every=3):
    """Call ``predicate`` every ``every`` seconds until it returns true; ``TimeoutError`` after
    ``timeout`` seconds. An exception inside the predicate counts as false."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            if predicate():
                return
        except Exception:  # the cluster may still be coming up
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{description}: not true after {timeout} s")
        time.sleep(every)


def api_key():
    """The admin API key written by ``live enroll``. Never print it."""
    with open(os.path.join(WORK, "api_key")) as f:
        return f.read().strip()


def ca_pem():
    """The cluster CA certificate (PEM) carried in the admin API key's metadata, which is what
    a client holds as its only trust anchor."""
    meta = api_key().split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    der = base64.b64decode(ca)
    body = base64.encodebytes(der).decode()
    return f"-----BEGIN CERTIFICATE-----\n{body}-----END CERTIFICATE-----\n"
