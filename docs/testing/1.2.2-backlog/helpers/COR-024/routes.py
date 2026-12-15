#!/usr/bin/env python3
"""COR-024: the routes of the daemon's router, the routes the documents list, and the requests made for each GET route.

``router_routes()`` reads ``daemon/src/api/v2/mod.rs`` (the function ``router``, which both listeners serve: the socket
and TLS 7400 call ``admin_routes`` -> ``v2::router``) and returns ``{template: set(methods)}``. ``doc_routes()`` reads
``docs/api/v3.md`` and ``docs/api/v2.md`` for ``GET``/``POST`` ... ``/v2|/v3/...`` mentions. ``read_cases(ids)`` gives
the concrete GET requests for every GET template of the router (a template without a case is reported).
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[5]
ROUTER = ROOT / "daemon/src/api/v2/mod.rs"
DOCS = [ROOT / "docs/api/v3.md", ROOT / "docs/api/v2.md"]
METHODS = ("get", "post", "put", "delete")


def norm(path: str) -> str:
    path = re.sub(r"\{[^}]*\}", "{}", path)
    return path.split("?")[0]


def router_routes():
    src = ROUTER.read_text()
    start = src.index("pub fn router(")
    end = src.index("r.route_layer", start)
    body = src[start:end]
    out = {}
    pos = 0
    while True:
        i = body.find(".route(", pos)
        if i < 0:
            break
        j = i + len(".route(")
        depth = 1
        k = j
        while depth:
            c = body[k]
            depth += (c == "(") - (c == ")")
            k += 1
        inner = body[j:k - 1]
        path = re.search(r'"([^"]+)"', inner).group(1)
        methods = set(re.findall(r"\b(get|post|put|delete)\(", inner))
        out[norm(path)] = {m.upper() for m in methods}
        pos = k
    return out


def doc_routes():
    """``{(METHOD, template): [files]}`` for every ``METHOD /v2|/v3/...`` in the documents (v2 read as v3)."""
    found = {}
    pattern = re.compile(r"`((?:GET|POST|PUT|DELETE)(?:/(?:GET|POST|PUT|DELETE))*) (/v[23](?:[/:][^`\s]*)?)`")
    for doc in DOCS:
        for m in pattern.finditer(doc.read_text()):
            for method in m.group(1).split("/"):
                path = m.group(2)
                if path.endswith("."):
                    continue          # "/v3/machines`, `/v3/machines/{id}`..." is a list, not a path
                path = re.sub(r"^/v2", "/v3", path)
                path = path.split("?")[0]
                path = re.sub(r"(\{[^}]*\}):[a-z-]+$", r"\1", path)     # POST {item}:verb is the item route
                path = re.sub(r"^(/v3/[a-z-]+):[a-z-]+$", r"\1", path)  # /v3/machines:invite, /v3/usage:costs
                found.setdefault((method, norm(path)), set()).add(doc.name)
    return {k: sorted(v) for k, v in found.items()}


# Concrete requests per GET template. ``ids`` comes from fill.json and from the answers of the list routes.
def read_cases(ids):
    m2, m3 = ids["m2"], ids["m3"]
    day = ids["today"]
    start = ids["start"]
    usage = f"start={start}&end={day}&group_by=app_id,kind"
    c = {
        "/v3/info": ["/v3/info"],
        "/v3/cluster/status": ["/v3/cluster/status"],
        "/v3/cluster/resources": ["/v3/cluster/resources"],
        "/v3/cluster/metrics": ["/v3/cluster/metrics"],
        "/v3/deployments/{}": [f"/v3/deployments/{d}" for d in ids["deployments"]],
        "/v3/events": ["/v3/events", "/v3/events?types=app.*,run.*", f"/v3/events?cursor={ids['event_cursor']}"],
        "/v3/backup": ["/v3/backup"],
        "/v3/restore-authority": ["/v3/restore-authority"],
        "/v3/apps": ["/v3/apps", "/v3/apps?label=team=edge"],
        "/v3/apps/{}": ["/v3/apps/web", "/v3/apps/api", "/v3/apps/worker"],
        "/v3/apps/{}/status": ["/v3/apps/web/status", "/v3/apps/worker/status"],
        "/v3/apps/{}/metrics": ["/v3/apps/web/metrics"],
        "/v3/apps/{}/pods": ["/v3/apps/web/pods", "/v3/apps/worker/pods"],
        "/v3/apps/{}/logs": ["/v3/apps/worker/logs", "/v3/apps/worker/logs?tail=5", "/v3/apps/worker/logs?stream=stdout&tail=3"],
        "/v3/apps/{}/history": ["/v3/apps/web/history", "/v3/apps/api/history"],
        "/v3/apps/{}/sources": ["/v3/apps/web/sources"],
        "/v3/machines": ["/v3/machines", "/v3/machines?label=pool=none"],
        "/v3/machines/{}": [f"/v3/machines/{m2}", f"/v3/machines/{m3}"],
        "/v3/machines/{}/metrics": [f"/v3/machines/{m2}/metrics", f"/v3/machines/{m3}/metrics"],
        "/v3/machines/{}/pods": [f"/v3/machines/{m2}/pods", f"/v3/machines/{m3}/pods"],
        "/v3/machines/{}/drain": [f"/v3/machines/{m2}/drain"],
        "/v3/volumes": ["/v3/volumes"],
        "/v3/volumes/{}": [f"/v3/volumes/{ids['volume']}"],
        "/v3/tokens": ["/v3/tokens"],
        "/v3/secrets": ["/v3/secrets"],
        "/v3/secrets/{}": ["/v3/secrets/db-password"],
        "/v3/certificates": ["/v3/certificates"],
        "/v3/certificates/{}": [f"/v3/certificates/{ids['certificate']}"],
        "/v3/jobs": ["/v3/jobs"],
        "/v3/jobs/{}": ["/v3/jobs/report", "/v3/jobs/nightly"],
        "/v3/runs": ["/v3/runs", "/v3/runs?job_id=report", "/v3/runs?state=succeeded"],
        "/v3/runs/{}": [f"/v3/runs/{ids['run']}"],
        "/v3/runs/{}/logs": [f"/v3/runs/{ids['run']}/logs", f"/v3/runs/{ids['run']}/logs?attempt=1&tail=1"],
        "/v3/webhooks": ["/v3/webhooks"],
        "/v3/webhooks/{}": ["/v3/webhooks/audit"],
        "/v3/webhooks/{}/deliveries": ["/v3/webhooks/audit/deliveries"],
        "/v3/usage": [f"/v3/usage?{usage}", f"/v3/usage?{usage}&daily=true"],
        "/v3/prices": ["/v3/prices"],
        "/v3/machine-scale": ["/v3/machine-scale"],
        # reserved for the local socket
        "/v3/local/status": ["/v3/local/status"],
        "/v3/local/webhooks": ["/v3/local/webhooks"],
        "/v3/local/webhooks/{}": ["/v3/local/webhooks/local-audit"],
        "/v3/local/webhooks/{}/deliveries": ["/v3/local/webhooks/local-audit/deliveries"],
    }
    return c


LOCAL_ONLY_PREFIX = "/v3/local/"


def gather_ids(sock, fill):
    """The ids the cases need, read from the list routes (socket) and ``fill.json``."""
    import datetime
    import json as _json
    machines = _json.loads(sock.request("GET", "/v3/machines").body)["items"]
    by_addr = {m["address"].split(":")[0]: m["id"] for m in machines}
    subnet = ".".join(next(iter(by_addr)).split(".")[:3])
    volumes = _json.loads(sock.request("GET", "/v3/volumes").body)["items"]
    runs = _json.loads(sock.request("GET", "/v3/runs?job_id=report").body)["items"]
    certs = _json.loads(sock.request("GET", "/v3/certificates").body)["items"]
    events = _json.loads(sock.request("GET", "/v3/events?limit=1000").body)["items"]
    today = datetime.datetime.now(datetime.timezone.utc).date()
    return {
        "m2": by_addr[f"{subnet}.12"], "m3": by_addr[f"{subnet}.13"], "m1": by_addr[f"{subnet}.11"], "m4": by_addr[f"{subnet}.14"],
        "volume": volumes[0].get("volume_id") or volumes[0]["id"],
        "run": runs[0]["id"], "certificate": certs[0]["id"],
        "deployments": fill["deployment_ids"],
        "event_cursor": max(0, events[-1]["id"] - 20),
        "today": today.isoformat(), "start": (today - datetime.timedelta(days=2)).isoformat(),
    }
