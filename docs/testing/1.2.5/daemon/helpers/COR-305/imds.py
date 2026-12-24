#!/usr/bin/env python3
"""The fake cloud metadata services of COR-305, one flavour per machine.

    imds.py FLAVOUR LOGFILE          FLAVOUR: aws | gcp | azure | hetzner

Listens on port 80 of the network namespace it runs in (the namespace holds 169.254.169.254). Each
flavour answers its own provider's paths the way the provider does and 404 to everything else. The AWS
flavour answers a metadata read only when it carries the token it gave out for a
`PUT /latest/api/token` (IMDSv2); while the file LOGFILE.lenient exists it also answers without one (used
only beside the negative control). Every request is one JSON line; no token value is written.
"""
import json
import os
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# What each fake says, as the machine has to report it: cloud, zone, instance_id, instance_type.
FIXTURES = {
    "hetzner": ("hetzner", "fsn1-dc14", "30500001", None),
    "aws": ("aws", "eu-north-1b", "i-0305aaaa000000002", "m5.large"),
    "gcp": ("gcp", "europe-west4-a", "3050000000000000003", "e2-standard-4"),
    "azure": ("azure", "westeurope-1", "c0305000-0000-4000-8000-000000000004", "Standard_D2s_v5"),
}

TOKEN = "cor305-" + secrets.token_hex(12)


def aws(h):
    _, zone, ident, kind = FIXTURES["aws"]
    if h.command == "PUT" and h.path == "/latest/api/token":
        if not h.headers.get("X-aws-ec2-metadata-token-ttl-seconds"):
            return 400, "", {}
        return 200, TOKEN, {}
    if h.command != "GET" or not h.path.startswith("/latest/"):
        return 404, "", {}
    sent = h.headers.get("X-aws-ec2-metadata-token")
    if sent != TOKEN and not (sent is None and os.path.exists(h.server.log + ".lenient")):
        return 401, "", {}
    values = {
        "/latest/meta-data/placement/availability-zone": zone,
        "/latest/meta-data/instance-id": ident,
        "/latest/meta-data/instance-type": kind,
    }
    return (200, values[h.path], {}) if h.path in values else (404, "", {})


def gcp(h):
    _, zone, ident, kind = FIXTURES["gcp"]
    values = {
        "/computeMetadata/v1/instance/id": ident,
        "/computeMetadata/v1/instance/zone": "projects/305305/zones/" + zone,
        "/computeMetadata/v1/instance/machine-type": "projects/305305/machineTypes/" + kind,
    }
    if h.command != "GET" or h.path not in values:
        return 404, "", {}
    if h.headers.get("Metadata-Flavor") != "Google":
        return 403, "", {}
    return 200, values[h.path], {"Metadata-Flavor": "Google"}


def azure(h):
    _, zone, ident, kind = FIXTURES["azure"]
    if h.command != "GET" or not h.path.startswith("/metadata/instance/compute?api-version="):
        return 404, "", {}
    if h.headers.get("Metadata") != "true":
        return 400, "", {}
    location, number = zone.rsplit("-", 1)
    body = {"location": location, "zone": number, "vmId": ident, "vmSize": kind}
    return 200, json.dumps(body), {"Content-Type": "application/json"}


def hetzner(h):
    _, zone, ident, _ = FIXTURES["hetzner"]
    values = {
        "/hetzner/v1/metadata/instance-id": ident,
        "/hetzner/v1/metadata/availability-zone": zone,
    }
    if h.command != "GET" or h.path not in values:
        return 404, "", {}
    return 200, values[h.path], {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def answer(self):
        status, body, extra = self.server.flavour(self)
        sent = self.headers.get("X-aws-ec2-metadata-token")
        line = {
            "t": round(time.time(), 3), "flavour": self.server.name, "client": self.client_address[0],
            "method": self.command, "path": self.path, "status": status,
            "user_agent": self.headers.get("User-Agent", ""),
            "token": "none" if sent is None else ("valid" if sent == TOKEN else "other"),
        }
        with open(self.server.log, "a") as log:
            log.write(json.dumps(line) + "\n")
        data = body.encode()
        self.send_response(status)
        for key, value in extra.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_PUT = do_POST = do_HEAD = answer


if __name__ == "__main__":
    name, path = sys.argv[1], sys.argv[2]
    server = ThreadingHTTPServer(("0.0.0.0", 80), Handler)
    server.name, server.log = name, path
    server.flavour = {"aws": aws, "gcp": gcp, "azure": azure, "hetzner": hetzner}[name]
    open(path, "a").close()
    server.serve_forever()
