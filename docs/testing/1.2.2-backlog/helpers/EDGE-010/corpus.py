#!/usr/bin/env python3
"""EDGE-010 corpus: deployment documents, each with exactly one defect, and its valid twin.

A document is ``{"resources": [3 items of {"kind", "spec"}]}``: the item at position ``p`` carries the defect (or, in the twin, the
value that repairs it), the other two are valid. For an app defect all three are apps; for a job (cron) defect the other two are
apps and the defective one is a job; for a webhook defect likewise. ``p`` is ``(n - 1) % 3``, so the defect sits in every position.

Defect classes (the record's list): U unknown field at some depth, T wrong JSON type, N connection (``connects_to``) entry, D
duration, C job timeout, S size, P cpu, K cron schedule, Z timezone, R retries.

Used by ``check.py``; ``python3 corpus.py --write corpus.json`` writes every document for the evidence.
"""

from __future__ import annotations

import copy
import json
import sys

REMOVE = object()            # the twin leaves the key out
NONFINITE = "__NONFINITE__"  # replaced in the text of the document by 1e999 (JSON has no infinity)
PEER, SELF = "@peer", "@self"

CASES: list[dict] = []


def case(cls, label, kind, f, path, bad, good=REMOVE, extra=None, item=False):
    CASES.append(dict(n=len(CASES) + 1, cls=cls, label=label, kind=kind, f=f, path=tuple(path), bad=bad, good=good,
                      extra=extra or {}, item=item))


# ---- U: unknown fields at several depths -------------------------------------------------------------------------------------
SCALE = {"min": 1, "max": 2, "rules": [{"type": "cpu", "target": 0.5}]}
ROUTES = {"port": 8080, "routes": [{"domain": "@domain", "path": "/", "https": False}]}
VOL = {"volumes": {"/data": {"name": "d", "type": "ephemeral", "size": "64Mi"}}}
case("U", "app: unknown field at the top", "app", "bogus", ["bogus"], 1)
case("U", "app: unknown field in scale", "app", "scale.bogus", ["scale", "bogus"], 1, extra={"scale": SCALE})
case("U", "app: unknown field in a scale rule", "app", "scale.rules[0].bogus", ["scale", "rules", 0, "bogus"], 1, extra={"scale": SCALE})
case("U", "app: unknown field in a route", "app", "routes[0].bogus", ["routes", 0, "bogus"], 1, extra=ROUTES)
case("U", "app: unknown field in a volume", "app", 'volumes["/data"].bogus', ["volumes", "/data", "bogus"], 1, extra=VOL)
case("U", "app: unknown field in the image object", "app", "image.bogus", ["image", "bogus"], 1, extra={"image": {"ref": "@image"}})
case("U", "app: unknown field in a secret reference", "app", 'env["X"].bogus', ["env", "X", "bogus"], 1,
     extra={"env": {"X": {"secret": "edge010-secret"}}})
case("U", "job: unknown field at the top", "job", "bogus", ["bogus"], 1)
case("U", "webhook: unknown field at the top", "webhook", "bogus", ["bogus"], 1)
case("U", "webhook: unknown field in the secret", "webhook", "secret.bogus", ["secret", "bogus"], 1)
case("U", "unknown field beside kind and spec of a resource", "app", "bogus", ["bogus"], 1, item=True)

# ---- T: wrong JSON types -------------------------------------------------------------------------------------------------------
case("T", "app: port is a string", "app", "port", ["port"], "8080", 8080)
case("T", "app: scale is a string", "app", "scale", ["scale"], "two", 2)
case("T", "app: reserved_cpu is a string", "app", "reserved_cpu", ["reserved_cpu"], "0.05", 0.05)
case("T", "app: labels is a list", "app", "labels", ["labels"], ["a"], {"a": "b"})
case("T", "app: routes is an object", "app", "routes", ["routes"], {"domain": "x"}, [{"domain": "@domain", "https": False}],
     extra={"port": 8080})
case("T", "app: command is a string", "app", "command", ["command"], "sleep 3600", ["sleep", "3600"])
case("T", "app: an env value is a number", "app", 'env["X"]', ["env"], {"X": 5}, {"X": "5"})
case("T", "app: connects_to is a string", "app", "connects_to", ["connects_to"], PEER, [PEER])
case("T", "app: id is a number", "app", "id", ["id"], 5, "@id")
case("T", "job: retries is a string", "job", "retries", ["retries"], "3", 3)
case("T", "job: schedule is a number", "job", "schedule", ["schedule"], 5, "0 3 * * *")
case("T", "webhook: events is a string", "webhook", "events", ["events"], "certificate.*", ["certificate.*"])
case("T", "webhook: secret is a string", "webhook", "secret", ["secret"], "edge010-secret", {"secret": "edge010-secret"})
case("T", "webhook: url is a number", "webhook", "url", ["url"], 5, "@url")

# ---- N: connection entries -------------------------------------------------------------------------------------------------
case("N", "app: a connects_to entry is a number", "app", "connects_to[0]", ["connects_to"], [5], [PEER])
case("N", "app: connects_to names a target twice", "app", "connects_to[1]", ["connects_to"], [PEER, PEER], [PEER])
case("N", "app: a connects_to entry is not an app id", "app", "connects_to[0]", ["connects_to"], ["Bad_Name"], [PEER])
case("N", "app: connects_to names the app itself", "app", "connects_to[0]", ["connects_to"], [SELF], [PEER])

# ---- D: durations -----------------------------------------------------------------------------------------------------------
case("D", "app: scale_up_cooldown 0s", "app", "scale.scale_up_cooldown", ["scale", "scale_up_cooldown"], "0s", "30s", extra={"scale": SCALE})
case("D", "app: scale_down_cooldown -5s", "app", "scale.scale_down_cooldown", ["scale", "scale_down_cooldown"], "-5s", "30s",
     extra={"scale": SCALE})
case("D", "app: scale_up_cooldown 10x", "app", "scale.scale_up_cooldown", ["scale", "scale_up_cooldown"], "10x", "30s", extra={"scale": SCALE})
case("D", "app: stop_timeout 10x", "app", "stop_timeout", ["stop_timeout"], "10x", "1s")
case("D", "app: stop_timeout 0s", "app", "stop_timeout", ["stop_timeout"], "0s", "1s")
case("D", "app: max_runtime 0", "app", "max_runtime", ["max_runtime"], 0, 3600000)
case("D", "job: schedule 10x", "job", "schedule", ["schedule"], "10x", "5m")
case("D", "job: schedule -5s", "job", "schedule", ["schedule"], "-5s", "5m")
case("D", "job: schedule 0s", "job", "schedule", ["schedule"], "0s", "5m")

# ---- C: timeout of a job (cron) --------------------------------------------------------------------------------------------
case("C", "job: timeout 0", "job", "timeout", ["timeout"], 0, 600000)
case("C", "job: timeout -1", "job", "timeout", ["timeout"], -1, 600000)
case("C", "job: timeout -5s", "job", "timeout", ["timeout"], "-5s", 600000)
case("C", "job: timeout 10x", "job", "timeout", ["timeout"], "10x", 600000)

# ---- S: sizes -----------------------------------------------------------------------------------------------------------------
case("S", "app: reserved_memory 8GB2", "app", "reserved_memory", ["reserved_memory"], "8GB2", "16Mi")
case("S", "app: reserved_memory -1Mi", "app", "reserved_memory", ["reserved_memory"], "-1Mi", "16Mi")
case("S", "app: max_memory 8GB2", "app", "max_memory", ["max_memory"], "8GB2", "32Mi")
case("S", "app: a volume size -1Mi", "app", 'volumes["/data"].size', ["volumes", "/data", "size"], "-1Mi", "64Mi", extra=VOL)

# ---- P: cpu ---------------------------------------------------------------------------------------------------------------------
case("P", "app: reserved_cpu -0.5", "app", "reserved_cpu", ["reserved_cpu"], -0.5, 0.05)
case("P", "app: reserved_cpu is not a number", "app", "reserved_cpu", ["reserved_cpu"], "abc", 0.05)
case("P", "app: reserved_cpu is not finite (1e999)", "app", "reserved_cpu", ["reserved_cpu"], NONFINITE, 0.05)
case("P", "app: max_cpu -1", "app", "max_cpu", ["max_cpu"], -1, 0.1)
case("P", "job: reserved_cpu -0.05", "job", "reserved_cpu", ["reserved_cpu"], -0.05, 0.05)

# ---- K: schedules, Z: timezone, R: retries --------------------------------------------------------------------------------------
case("K", "job: schedule 0 0 30 2 * (never occurs)", "job", "schedule", ["schedule"], "0 0 30 2 *", "0 3 * * *")
case("K", "job: schedule with minute 61", "job", "schedule", ["schedule"], "61 * * * *", "0 3 * * *")
case("K", "job: schedule with four fields", "job", "schedule", ["schedule"], "* * * *", "0 3 * * *")
case("K", "job: schedule 0 0 31 4 * (never occurs)", "job", "schedule", ["schedule"], "0 0 31 4 *", "0 3 * * *")
case("Z", "job: unknown time zone", "job", "timezone", ["timezone"], "Mars/Olympus", "Europe/Madrid", extra={"schedule": "0 3 * * *"})
case("R", "job: retries -1", "job", "retries", ["retries"], -1, 2)

CONTROL = [c["n"] for c in CASES if c["cls"] == "U"] + [next(c["n"] for c in CASES if c["cls"] == t) for t in ("T", "D", "K")]


# ------------------------------------------------------------------------------------------------------------------------------------
def ids(n):
    return [f"e{n:02d}a", f"e{n:02d}b", f"e{n:02d}c"]


def position(c):
    return (c["n"] - 1) % 3


def app_spec(id, n, image):
    return {"id": id, "image": image, "port": None, "scale": 1, "reserved_cpu": 0.05, "reserved_memory": "16Mi", "stop_timeout": "1s",
            "command": ["sleep", "3600"], "labels": {"case": f"e{n:02d}"}}


def job_spec(id, n, image):
    return {"id": id, "image": image, "reserved_cpu": 0.05, "reserved_memory": "16Mi", "stop_timeout": "1s", "command": ["true"],
            "schedule": "0 3 * * *", "labels": {"case": f"e{n:02d}"}}


def webhook_spec(id, n, subnet):
    return {"id": id, "url": f"https://{subnet}.29:5000/hook", "events": ["certificate.*"], "secret": {"secret": "edge010-secret"}}


def _fill(x, env):
    if isinstance(x, str):
        return env.get(x, x)
    if isinstance(x, list):
        return [_fill(v, env) for v in x]
    if isinstance(x, dict):
        return {k: _fill(v, env) for k, v in x.items()}
    return x


def _set(spec, path, value):
    cur = spec
    for k in path[:-1]:
        cur = cur[k]
    if value is REMOVE:
        if isinstance(cur, dict):
            cur.pop(path[-1], None)
    else:
        cur[path[-1]] = value


def document(c, defect, image, subnet):
    """The document of case ``c``: with the defect, or its valid twin. Returns ``(document, p)``."""
    n, p = c["n"], position(c)
    names = ids(n)
    peer = names[(p + 1) % 3]
    env = {PEER: peer, SELF: names[p], "@id": names[p], "@image": image, "@domain": f"e{n:02d}.edge010.test",
           "@url": f"https://{subnet}.29:5000/hook"}
    items = []
    for i, name in enumerate(names):
        if i != p:
            spec = app_spec(name, n, image)
            if name == peer and "connects_to" in c["path"]:
                spec["port"] = 8080  # a connects_to target needs a primary port
            items.append({"kind": "app", "spec": spec})
            continue
        spec = {"app": lambda: app_spec(name, n, image), "job": lambda: job_spec(name, n, image),
                "webhook": lambda: webhook_spec(name, n, subnet)}[c["kind"]]()
        spec.update(copy.deepcopy(_fill(c["extra"], env)))
        item = {"kind": c["kind"], "spec": spec}
        if c["item"]:
            if defect:
                item["bogus"] = 1
        else:
            value = c["bad"] if defect else c["good"]
            _set(spec, c["path"], value if value is REMOVE else _fill(copy.deepcopy(value), env))
        items.append(item)
    return {"resources": items}, p


def dumps(doc):
    return json.dumps(doc, sort_keys=True, separators=(",", ":")).replace(json.dumps(NONFINITE), "1e999")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--write":
        subnet, image = "172.31.251", "172.31.251.29:5000/live/busybox:stable"
        out = []
        for c in CASES:
            bad, p = document(c, True, image, subnet)
            good, _ = document(c, False, image, subnet)
            out.append(dict(n=c["n"], cls=c["cls"], label=c["label"], defect_position=p, expected_path=f"resources[{p}].{c['f']}",
                            defective=dumps(bad), twin=dumps(good)))
        json.dump(dict(control_cases=CONTROL, cases=out), open(sys.argv[2], "w"), indent=1)
        print(len(out), "cases")
    else:
        print(len(CASES), "cases;", "control:", CONTROL)
