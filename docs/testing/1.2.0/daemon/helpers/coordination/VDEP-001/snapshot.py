#!/usr/bin/env python3
"""Read membership, token inventory and declarations through each controller's TLS listener.

Runs in the fixture's client container (see `live.sh client`). Prints one JSON object keyed by
controller suffix.
"""
import http.client
import json
import os
from urllib.parse import quote, urlsplit

from nabedra_container_apps._key import ApiKey

origin = urlsplit(os.environ["NCA_ENDPOINT"]).hostname.rsplit(".", 1)[0]
key = ApiKey.parse(os.environ["NCA_API_KEY"])


def get(host, path):
    connection = http.client.HTTPSConnection(host, 7400, context=key.tls_context(), timeout=20)
    try:
        connection.request("GET", path, None, {"Authorization": f"Bearer {key.bearer()}"})
        response = connection.getresponse()
        body = response.read()
        return {"status": response.status, "body": json.loads(body) if body else None}
    finally:
        connection.close()


out = {}
for suffix in (11, 12, 14):
    host = f"{origin}.{suffix}"
    view = {
        "cluster": get(host, "/v3/cluster/status"),
        "machines": get(host, "/v3/machines"),
        "tokens": get(host, "/v3/tokens"),
        "apps": get(host, "/v3/apps"),
    }
    declarations = {}
    apps = view["apps"]["body"] or {}
    for item in apps.get("items", []) if isinstance(apps, dict) else []:
        declarations[item["id"]] = get(host, f"/v3/apps/{quote(item['id'])}")
    view["declarations"] = declarations
    out[host] = view
print(json.dumps(out, sort_keys=True))
