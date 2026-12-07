"""EDGE-016 live gap check (tester, 2026-12-07 final gap round): deletes of referenced resources through
the CLI delete commands and the SDK delete methods, each resource kind, running and scaled to 0, then
referrers first. Run once on a fresh 3-VM fixture (LIVE_PREFIX, NCA_ENDPOINTS, NCA_TOKEN, NCA_CA set).
Prints one JSON row per step."""
import json
import os
import subprocess
import sys
import time

import nabedra_container_apps as nca

PREFIX = os.environ.get("LIVE_PREFIX", "bbt-gap")
T0 = time.monotonic()


def emit(**kw):
    kw["t"] = round(time.monotonic() - T0, 1)
    print(json.dumps(kw, default=str), flush=True)


def dx(m, *cmd, timeout=120):
    return subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{m}", *cmd], capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def cli(*args):
    p = dx("m1", "nca", "--json", *args)
    return p.returncode, (p.stdout + p.stderr).strip().replace("\n", " ")[:300]


def container_ids():
    out = {}
    for m in ("m1", "m2", "m3"):
        p = dx(m, "docker", "ps", "-q", "--filter", "label=nca.alloc")
        out[m] = sorted(p.stdout.split())
    return out


SLEEP = ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"]
DOC = {
    "cells": [{"name": "edge"}],
    "registries": [{"name": "reg", "url": "registry.test", "auth": {"username": "u", "password": {"secret": "regpw"}}}],
    "apps": [
        {"name": "web", "secrets": {"TOKEN": "apitoken"},
         "pods": [
             {"name": "fe", "image": "busybox:stable", "command": SLEEP, "replicas": 1, "ports": [8080], "depends_on": ["be"]},
             {"name": "be", "image": "busybox:stable", "command": SLEEP, "replicas": 1, "ports": [9090],
              "mounts": [{"volume": "data", "path": "/data"}]},
             {"name": "regpod", "image": "registry.test/x:1", "replicas": 0},
             {"name": "cellpod", "image": "busybox:stable", "command": SLEEP, "replicas": 0, "placement": {"cells": ["edge"]}}],
         "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "10Mi"}],
         "routes": [{"name": "r1", "domain": "web.test", "target": "fe:8080", "path": "/"}]},
        {"name": "api", "pods": [{"name": "srv", "image": "busybox:stable", "command": SLEEP, "replicas": 0}],
         "connections": [{"name": "c-api-fe", "source": "api", "target": "web/fe"}]},
    ],
}

cluster = nca.Cluster.connect(os.environ["NCA_ENDPOINTS"].split(","),
                              nca.Credentials.from_token(os.environ["NCA_TOKEN"], ca=os.environ["NCA_CA"]))

def sdk(fn):
    try:
        fn()
        return "ok", ""
    except Exception as e:  # noqa: BLE001
        return type(e).__name__, str(getattr(e, "message", e))[:300]


# (label, cli args, sdk callable, referrer that must be named)
def targets():
    return [
        ("secret apitoken (app web)", ["secret", "delete", "apitoken"], lambda: cluster.secrets.delete("apitoken"), "web"),
        ("secret regpw (registry reg)", ["secret", "delete", "regpw"], lambda: cluster.secrets.delete("regpw"), "reg"),
        ("volume web/data (pod be)", ["volumes", "delete", "web/data"], lambda: cluster.volumes.delete("web/data"), "be"),
        ("registry reg (image of regpod)", ["registries", "delete", "reg"], lambda: cluster.registries.delete("reg"), "regpod"),
        ("cell edge (pod cellpod)", ["cell", "delete", "edge"], lambda: cluster.cells.delete("edge"), "cellpod"),
        ("pod web/be (depends_on of fe)", None, lambda: cluster.apps.get("web").pods.delete("be"), "fe"),
        ("pod web/fe (route r1, connection c-api-fe)", None, lambda: cluster.apps.get("web").pods.delete("fe"), "r1"),
    ]


def raw_state():
    p = dx("m1", "curl", "-s", "--unix-socket", "/run/nca/nca.sock", "http://localhost/v1/blueprint")
    ev = dx("m1", "curl", "-s", "--unix-socket", "/run/nca/nca.sock", "http://localhost/v1/events?cursor=0&limit=5000")
    sec = dx("m1", "curl", "-s", "--unix-socket", "/run/nca/nca.sock", "http://localhost/v1/secrets")
    return {"bp": p.stdout, "events": len(json.loads(ev.stdout)["items"]) if ev.stdout.startswith("{") else ev.stdout[:80],
            "secrets": sec.stdout}


def wait(fn, secs, what):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(3)
    emit(step="timeout", what=what)
    return False


def main():
    for k, v in (("regpw", "pw"), ("apitoken", "tok")):
        cluster.secrets.set(k, v)
    p = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m1", "sh", "-c", "cat > /tmp/edge016.json"],
                       input=json.dumps(DOC), text=True, capture_output=True)
    rc, out = cli("blueprint", "apply", "/tmp/edge016.json")
    emit(step="apply", rc=rc, out=out[:200])
    ok = wait(lambda: len(container_ids()["m1"]) + len(container_ids()["m2"]) + len(container_ids()["m3"]) >= 2, 240, "fe and be running")
    time.sleep(8)
    ids0 = container_ids()
    emit(step="precondition", running=sum(len(v) for v in ids0.values()), ids=ids0)
    bad = []
    for rnd in ("running", "scaled-to-zero"):
        if rnd == "scaled-to-zero":
            cli("pod", "scale", "web/fe", "--replicas", "0")
            cli("pod", "scale", "web/be", "--replicas", "0")
            wait(lambda: sum(len(v) for v in container_ids().values()) == 0, 90, "pods gone")
        before = raw_state()
        ids_before = container_ids()
        for label, cli_args, sdk_fn, user in targets():
            if cli_args:
                rc, out = cli(*cli_args)
                good = rc != 0 and "conflict" in out.lower() and user in out
                emit(step="cli_delete", round=rnd, what=label, rc=rc, out=out, ok=good)
                if not good:
                    bad.append(f"cli {rnd} {label}")
            kind, msg = sdk(sdk_fn)
            good = kind == "ConflictError" and user in msg
            emit(step="sdk_delete", round=rnd, what=label, exc=kind, msg=msg, ok=good)
            if not good:
                bad.append(f"sdk {rnd} {label}")
        after = raw_state()
        same = before == after
        ids_same = ids_before == container_ids()
        emit(step="state_after_refusals", round=rnd, state_unchanged=same, container_ids_unchanged=ids_same)
        if not same:
            bad.append(f"state changed {rnd}")
        if not ids_same:
            bad.append(f"container ids changed {rnd}")
    # referrers first, then the referenced resources: CLI for some, SDK for the others
    seq = [
        ("route web/r1", ["routes", "delete", "web/r1"], lambda: cluster.routes.delete("web/r1")),
        ("connection c-api-fe", ["connections", "delete", "c-api-fe"], lambda: cluster.connections.delete("c-api-fe")),
        ("pod web/fe", None, lambda: cluster.apps.get("web").pods.delete("fe")),
        ("pod web/be", None, lambda: cluster.apps.get("web").pods.delete("be")),
        ("volume web/data", ["volumes", "delete", "web/data"], lambda: cluster.volumes.delete("web/data")),
        ("pod web/regpod", None, lambda: cluster.apps.get("web").pods.delete("regpod")),
        ("pod web/cellpod", None, lambda: cluster.apps.get("web").pods.delete("cellpod")),
        ("cell edge", ["cell", "delete", "edge"], lambda: cluster.cells.delete("edge")),
        ("registry reg", ["registries", "delete", "reg"], lambda: cluster.registries.delete("reg")),
        ("secret regpw", ["secret", "delete", "regpw"], lambda: cluster.secrets.delete("regpw")),
        ("app web", ["app", "delete", "web"], lambda: cluster.apps.delete("web")),
        ("secret apitoken", ["secret", "delete", "apitoken"], lambda: cluster.secrets.delete("apitoken")),
    ]
    # alternate CLI and SDK so both surfaces delete each kind in the ordered phase of a second copy
    for i, (label, cli_args, sdk_fn) in enumerate(seq):
        if cli_args and i % 2 == 0:
            rc, out = cli(*cli_args)
            good = rc == 0
            emit(step="ordered_cli", what=label, rc=rc, out=out[:150], ok=good)
        else:
            kind, msg = sdk(sdk_fn)
            good = kind == "ok"
            emit(step="ordered_sdk", what=label, exc=kind, msg=msg, ok=good)
        if not good:
            bad.append(f"ordered {label}")
    emit(step="summary", bad=bad, passed=not bad)
    cluster.disconnect()
    sys.exit(1 if bad else 0)


main()
