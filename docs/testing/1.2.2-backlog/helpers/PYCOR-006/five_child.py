#!/usr/bin/env python3
"""PYCOR-006, the 5-defect declaration, one run in a fresh interpreter.

    PYTHONHASHSEED=<seed> python3 -B five_child.py SDK_SRC SEED

The document has 5 defects: an invalid `id`, `image`, `port`, `scale` and `routes[0].domain` (`pod_spec.image` and `pod_spec.port` of the
record are the flat `image` and `port` of 1.2.2). The key order of the document and of the route is shuffled with random.Random(SEED), so
a build that depends on the order of the caller's keys, or on the hash order of a set (PYTHONHASHSEED), shows it. The child then fixes the
defects one at a time in the order the record gives (document order) and reports the path of each next error. Standard output: one JSON
document, with paths, messages and counts of audit events; no secret exists here.
"""
import json
import os
import random
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import hook  # noqa: E402  (first: installs the audit hook)

SDK, SEED = os.path.realpath(sys.argv[1]), int(sys.argv[2])
sys.path.insert(0, SDK)
import nabedra_container_apps as nca  # noqa: E402

BAD = {"id": "Bad_ID", "image": "UPPER/Repo:1", "port": 70000, "scale": -1,
       "routes": [{"domain": "not a domain", "path": "/", "https": False}]}
GOOD = {"id": "p6-five", "image": "busybox:stable", "port": 8080, "scale": 0,
        "routes": [{"domain": "five.example.com", "path": "/", "https": False}]}
ORDER = ["id", "image", "port", "routes[0].domain", "scale"]   # document order of the SDK (to_dict order)


def shuffled(doc, rng):
    keys = list(doc)
    rng.shuffle(keys)
    out = {}
    for k in keys:
        v = doc[k]
        if k == "routes":
            routes = []
            for r in v:
                rk = list(r)
                rng.shuffle(rk)
                routes.append({x: r[x] for x in rk})
            v = routes
        out[k] = v
    return out


def attempt(doc):
    with hook.Window() as w:
        try:
            nca.App.from_dict(doc)
            err = None
        except BaseException as exc:  # noqa: BLE001
            err = exc
    events = {n: sum(1 for m, _ in w.judged if m == n) for n in ("socket.connect", "socket.getaddrinfo")}
    events["socket_any"] = len(w.judged)
    if err is None:
        return {"raised": None, "events": events}
    return {"raised": type(err).__name__, "path": getattr(err, "path", None), "message": getattr(err, "message", str(err)),
            "events": events}


rng = random.Random(SEED)
out = {"seed": SEED, "hashseed": os.environ.get("PYTHONHASHSEED"), "python": sys.version.split()[0],
       "sdk": "sdk" if os.path.realpath(os.path.dirname(nca.__file__)).startswith(SDK) else "OTHER"}
doc = shuffled(BAD, rng)
out["key_order"] = list(doc)
out["first"] = attempt(doc)
# Fix the defects one at a time, in document order, keeping the shuffled order of the keys.
chain = []
current = json.loads(json.dumps(doc))
for step in ("id", "image", "port", "routes", "scale"):
    if step == "routes":
        current["routes"][0]["domain"] = GOOD["routes"][0]["domain"]
        label = "routes[0].domain"
    else:
        current[step] = GOOD[step]
        label = step
    res = attempt(current)
    chain.append({"fixed": label, **res})
out["after_fixing"] = chain
print(json.dumps(out))
