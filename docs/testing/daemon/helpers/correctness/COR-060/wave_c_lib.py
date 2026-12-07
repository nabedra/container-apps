"""Shared helpers for the wave C live drivers (tester, 2026-12-07).

Talks to a live fixture made by scripts/live/run.sh --provision (machines <LIVE_PREFIX>-m1..m3)
through `docker exec` and the machine's local admin socket.
"""
import json
import os
import subprocess
import sys
import time

PREFIX = os.environ.get("LIVE_PREFIX", "bbt-jobs")
T0 = time.monotonic()


def emit(**kw):
    kw["t"] = round(time.monotonic() - T0, 2)
    print(json.dumps(kw, default=str), flush=True)


def ctr(m):
    return f"{PREFIX}-{m}"


def dx(m, *cmd, inp=None, timeout=120, check=False):
    p = subprocess.run(["docker", "exec", "-i", ctr(m), *cmd], input=inp, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError(f"{cmd}: {p.stderr}")
    return p


def api(method, path, body=None, m="m1", raw=False, timeout=60):
    cmd = ["curl", "-s", "--max-time", str(timeout), "--unix-socket", "/run/nca/nca.sock", "-X", method,
           "-H", "content-type: application/json", "-w", "\n%{http_code}", "http://localhost" + path]
    if body is not None:
        cmd += ["-d", json.dumps(body)]
    p = dx(m, *cmd, timeout=timeout + 10)
    text, _, code = p.stdout.rpartition("\n")
    try:
        data = json.loads(text) if text.strip() else None
    except ValueError:
        data = text
    if raw:
        return int(code or 0), data
    if not code.startswith("2"):
        raise RuntimeError(f"{method} {path} -> {code} {text}")
    return data


def nca(m, *args, timeout=120):
    p = dx(m, "nca", "--json", *args, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def wait(fn, deadline, every=2.0, what=""):
    end = time.monotonic() + deadline
    last = None
    while time.monotonic() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(every)
    raise AssertionError(f"timeout {deadline}s: {what} ({last})")


def containers(m, label_prefix):
    """Running inner containers whose nca.alloc label starts with label_prefix on machine m."""
    p = dx(m, "docker", "ps", "-a", "--filter", "label=nca.alloc", "--format", '{{.ID}} {{.Label "nca.alloc"}} {{.State}}')
    return [l.split() for l in p.stdout.splitlines() if len(l.split()) == 3 and l.split()[1].startswith(label_prefix)]
