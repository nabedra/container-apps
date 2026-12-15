#!/usr/bin/env python3
"""Shared parts of prep.py and check.py (REC-013): the four apps, the machine helpers and the Docker listing format.

Apps (busybox from the fixture registry, each answers HTTP on 8080):
  web   stateless, scale 5   (slots 0..4; slot 4 is the one a scale of 4 removes)
  api   stateless, scale 4
  aux   stateless, scale 2
  db    stateful, scale 3, a ``local`` volume ``data`` at /data holding ``payload`` (256 KiB of random bytes) and its
        checksum file ``payload.sha256``, both written once, and ``boots`` (one line appended at every container start).
"""

import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))  # lib.py of COR-068: SDK client, config, events
import lib  # noqa: E402
from lib import live  # noqa: E402

MACHINES = ["m1", "m2", "m3"]
TARGET = "m2"
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
WEB_CMD = "mkdir -p /www; echo ok > /www/health; httpd -f -p 8080 -h /www & wait $!"
DB_CMD = ("mkdir -p /data; [ -f /data/payload ] || head -c 262144 /dev/urandom > /data/payload; "
          "[ -f /data/payload.sha256 ] || (cd /data && sha256sum payload > payload.sha256); "
          "echo \"boot $(date +%s)\" >> /data/boots; httpd -f -p 8080 -h /data & wait $!")
SCALES = {"web": 5, "api": 4, "aux": 2, "db": 3}
# one line per container: id, allocation label, state, generation label
FMT = '{{.ID}} {{.Label "nca.alloc"}} {{.State}} {{.Label "nca.generation"}}'


def mid(m):
    return "%016d" % int(m[1:])


def apps(web_scale=5):
    from nabedra_container_apps import App, Volume
    kw = dict(image=IMG, port=8080, command=["sh", "-c", WEB_CMD], reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    web = App("web", health="/health", scale=web_scale, **kw)
    api = App("api", health="/health", scale=SCALES["api"], **kw)
    aux = App("aux", health="/health", scale=SCALES["aux"], **kw)
    db = App("db", image=IMG, port=8080, health="/payload.sha256", scale=SCALES["db"], command=["sh", "-c", DB_CMD],
             volumes={"/data": Volume("data", type="local", size="64Mi")}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    return web, api, aux, db


def sh_in(machine, script, timeout=60):
    """Run a script (given on stdin, so no quoting) with ``sh`` inside the machine's container; (rc, stdout)."""
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "sh"], input=script, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout + (("\n[stderr] " + r.stderr) if r.stderr.strip() else "")


def parse_ps(lines):
    out = []
    for ln in lines:
        p = ln.split()
        if len(p) == 4 and "/" in p[1]:
            out.append({"id": p[0], "alloc": p[1], "state": p[2], "gen": p[3]})
    return out


def placement(c):
    """{(app, slot): (machine, state, ready)} for every pod of the four apps."""
    out = {}
    for a in SCALES:
        for p in c.apps.pods(a):
            out[(a, p.slot)] = ("m" + p.machine_id[-1] if p.machine_id else None, str(p.state), p.ready)
    return out
