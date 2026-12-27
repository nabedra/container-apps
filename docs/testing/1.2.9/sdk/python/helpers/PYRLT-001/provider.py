#!/usr/bin/env python3
"""Local IMDS and EC2 Query fixture. Its credentials are disposable generated strings."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import sys
from urllib.parse import parse_qs

ROOT = "/latest/meta-data/"
ZONES = {"subnet-a": "eu-west-1a", "subnet-b": "eu-west-1b", "subnet-c": "eu-west-1c"}
CREDENTIALS = json.dumps({"AccessKeyId": secrets.token_hex(8), "SecretAccessKey": secrets.token_hex(16)})


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())

    def do_PUT(self):
        self.reply("fixture-session") if self.path == "/latest/api/token" else self.reply("", 404)

    def do_GET(self):
        values = {ROOT + "placement/region": "eu-west-1", ROOT + "placement/availability-zone": "eu-west-1a",
                  ROOT + "instance-id": "i-fixture", ROOT + "iam/security-credentials/": "fixture-role",
                  ROOT + "iam/security-credentials/fixture-role": CREDENTIALS}
        self.reply(values[self.path]) if self.path in values else self.reply("", 404)

    def do_POST(self):
        body = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        ids = sorted(value[0] for key, value in body.items() if key.startswith("SubnetId."))
        if body.get("Action") != ["DescribeSubnets"] or ids != sorted(ZONES):
            self.reply("unexpected query", 400)
            return
        with Path(sys.argv[2]).open("a") as out:
            out.write("DescribeSubnets: returned three available subnets in zones a, b and c\n")
        items = "".join(f"<item><subnetId>{i}</subnetId><vpcId>vpc-fixture</vpcId><state>available</state>"
                        f"<availabilityZone>{ZONES[i]}</availabilityZone></item>" for i in ids)
        self.reply(f"<DescribeSubnetsResponse><subnetSet>{items}</subnetSet></DescribeSubnetsResponse>")


ThreadingHTTPServer((sys.argv[1], 18091), Handler).serve_forever()
