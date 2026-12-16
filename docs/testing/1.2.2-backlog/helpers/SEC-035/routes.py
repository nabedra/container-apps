#!/usr/bin/env python3
"""The route table of the admin API, read from the daemon source, so that the batteries of SEC-035
call every route the router has and not a list written by hand.

    routes.py [path of daemon/src/api/v2/mod.rs]     prints the table

``parse(src)`` returns [(template, [methods])] for every ``.route(...)`` of ``pub fn router`` and the
actions (``VERBS``). ``requests(ids)`` expands them into concrete requests.
"""

import json
import re
import sys

LOCAL_PREFIX = "/v3/local/"


def _router_text(src):
    a = src.index("pub fn router(")
    b = src.index("r.route_layer(", a)
    return src[a:b]


def parse(src):
    text = _router_text(src)
    out = []
    i = 0
    while True:
        i = text.find(".route(", i)
        if i < 0:
            break
        j = i + len(".route(")
        depth = 1
        k = j
        while depth:
            c = text[k]
            if c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
            k += 1
        inner = text[j:k - 1]
        m = re.match(r'\s*"([^"]+)"\s*,(.*)$', inner, re.S)
        template, chain = m.group(1), m.group(2)
        methods = re.findall(r"\b(get|post|put|delete)\(", chain)
        out.append((template, [x.upper() for x in methods]))
        i = k
    return out


def verbs(src):
    """{template: [verbs]} from the VERBS constant."""
    a = src.index("const VERBS")
    b = src.index("];", a)
    block = src[a:b]
    res = {}
    for t, vs in re.findall(r'\(\s*"([^"]+)"\s*,\s*&\[([^\]]*)\]\s*,?\s*\)', block):
        res[t] = re.findall(r'"([^"]+)"', vs)
    return res


def template_count(src):
    """Independent count of `.route(` calls in the router function."""
    return _router_text(src).count(".route(")


def requests(src, ids):
    """Concrete requests for every route and method. ``ids`` maps placeholder names to values:
    app_id, deployment_id, machine, token, cron_id, run_id, volume_id, secret, webhook, local_webhook,
    certificate, and ``image``. Each is {method, path, body (str or None), kind, template, verb}.
    kind: "local" (gate Local), "join" (POST /v3/join), "admin" (every other route)."""
    vs = verbs(src)
    reqs = []

    def fill(t):
        def sub(m):
            n = m.group(1)
            if n == "id":
                if t.startswith("/v3/machines"):
                    return ids["machine"]
                if t.startswith("/v3/tokens"):
                    return ids["token"]
                if t.startswith("/v3/certificates"):
                    return ids["certificate"]
                raise KeyError(t)
            if n == "name":
                if t.startswith("/v3/local/webhooks"):
                    return ids["local_webhook"]
                if t.startswith("/v3/secrets"):
                    return ids["secret"]
                return ids["webhook"]
            return ids[{"app_id": "app_id", "deployment_id": "deployment_id", "cron_id": "cron_id",
                        "run_id": "run_id", "volume_id": "volume_id"}[n]]
        return re.sub(r"\{(\w+)\}", sub, t)

    def body(method, template, verb):
        if method in ("GET", "DELETE"):
            return None
        if template == "/v3/deploy":
            return json.dumps({"resources": [{"kind": "app", "spec": {
                "id": "s35new", "image": ids["image"], "command": ["sleep", "3600"],
                "reserved_cpu": 0.1, "reserved_memory": 64 << 20}}]})
        if template == "/v3/secrets/{name}":
            return json.dumps({"value": "s35-probe-value"})
        if template == "/v3/tokens":
            return json.dumps({"scope": "read"})
        if template == "/v3/machines:invite":
            return json.dumps({"role": "worker", "expires_in": 3600000})
        if template == "/v3/apps/{app_id}" and verb == "set-max-runtime":
            return json.dumps({"max_runtime": None})
        if template == "/v3/local/backup":
            return json.dumps({"path": ids["backup_path"]})
        if template == "/v3/local/webhooks" or template == "/v3/local/webhooks/{name}":
            if verb == "test":
                return "{}"
            return json.dumps({"name": ids["local_webhook"], "url": "http://127.0.0.1:9/s35",
                               "events": ["daemon.*"]})
        return "{}"

    for template, methods in parse(src):
        kind = "local" if template.startswith(LOCAL_PREFIX) else ("join" if template == "/v3/join" else "admin")
        path0 = fill(template)
        for method in methods:
            if method == "POST" and template in vs:
                for v in vs[template]:
                    reqs.append({"method": method, "path": f"{path0}:{v}", "body": body(method, template, v),
                                 "kind": kind, "template": template, "verb": v})
            else:
                p = path0
                if template == "/v3/events":
                    p += "?limit=1"
                reqs.append({"method": method, "path": p, "body": body(method, template, None), "kind": kind,
                             "template": template, "verb": None})
    # the daemon events are the one local read that has no /v3/local prefix
    reqs.append({"method": "GET", "path": "/v3/events?scope=daemon&limit=1", "body": None, "kind": "local",
                 "template": "/v3/events?scope=daemon", "verb": None})
    return reqs


if __name__ == "__main__":
    src = open(sys.argv[1] if len(sys.argv) > 1 else "daemon/src/api/v2/mod.rs").read()
    t = parse(src)
    print("templates", len(t), "independent count", template_count(src))
    ids = {k: "X" for k in ("app_id", "deployment_id", "machine", "token", "cron_id", "run_id", "volume_id",
                            "secret", "webhook", "local_webhook", "certificate", "image", "backup_path")}
    r = requests(src, ids)
    print("requests", len(r), {k: sum(1 for x in r if x["kind"] == k) for k in ("local", "admin", "join")})
    for x in r:
        print(x["kind"], x["method"], x["path"])
