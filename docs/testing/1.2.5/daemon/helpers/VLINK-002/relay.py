#!/usr/bin/env python3
"""The direct client, run inside the fixture's client container (on the cluster's network). Reads the
admin key on the first line of stdin (it is never written in the container), the controllers on the
second, then one request per line; writes one answer per line. Uses `clients.Direct` of the fixture."""
import json
import socket
import sys

sys.path.insert(0, "/tmp/vfix")
import clients  # noqa: E402
from nabedra_container_apps._key import ApiKey  # noqa: E402

direct = clients.Direct.__new__(clients.Direct)
direct.key = ApiKey.parse(sys.stdin.readline().strip())
direct.endpoints = json.loads(sys.stdin.readline())
print(json.dumps({"ready": True, "address": socket.gethostbyname(socket.gethostname())}), flush=True)
for line in sys.stdin:
    query = json.loads(line)
    try:
        answer = direct.request(query["method"], query["path"], query.get("body"), query.get("headers"),
                                timeout=query.get("timeout", 60))
        del answer["json"]
    except Exception as error:  # reported to the check as it is
        answer = {"status": None, "headers": {}, "body": "", "error": repr(error)}
    print(json.dumps(answer), flush=True)
