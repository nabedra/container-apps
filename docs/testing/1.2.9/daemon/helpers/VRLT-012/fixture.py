#!/usr/bin/env python3
"""IMDS and EC2 DescribeSubnets fixtures for the verified-zone API.

The service lives only on the disposable cluster's private Docker network.
It models three available subnets and synthetic metadata, making no AWS calls.
"""
import json
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


ZONES = ["us-east-1a", "us-east-1b", "us-east-1c"]
SUBNETS = dict(zip(["subnet-01a", "subnet-02b", "subnet-03c"], ZONES))


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def answer(self, data, status=200):
        encoded = data.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_PUT(self):
        if self.path == "/latest/api/token":
            self.answer("fixture-session")
        else:
            self.answer("", 404)

    def do_GET(self):
        host = int(self.client_address[0].rsplit(".", 1)[1])
        zone = ZONES[(host - 11) % len(ZONES)]
        paths = {
            "/latest/meta-data/placement/availability-zone": zone,
            "/latest/meta-data/placement/region": "us-east-1",
            "/latest/meta-data/instance-id": f"i-fixture-{host}",
            "/latest/meta-data/instance-type": "m7i.large",
            "/latest/meta-data/iam/security-credentials/": "fixture",
            "/latest/meta-data/iam/security-credentials/fixture": json.dumps({
                "AccessKeyId": "fixture-access",
                "SecretAccessKey": "fixture-signing-material",
            }),
            "/": "",
        }
        self.answer(paths.get(self.path, ""), 200 if self.path in paths else 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        query = urllib.parse.parse_qs(self.rfile.read(length).decode())
        ids = sorted(value[0] for key, value in query.items() if key.startswith("SubnetId."))
        if query.get("Action") != ["DescribeSubnets"] or any(i not in SUBNETS for i in ids):
            self.answer("", 400)
            return
        items = "".join(
            f"<item><subnetId>{i}</subnetId><vpcId>vpc-fixture</vpcId>"
            f"<state>available</state><availabilityZone>{SUBNETS[i]}</availabilityZone></item>"
            for i in ids
        )
        print(f"DescribeSubnets count={len(ids)}", flush=True)
        self.answer(f"<DescribeSubnetsResponse><subnetSet>{items}</subnetSet></DescribeSubnetsResponse>")


ThreadingHTTPServer(("0.0.0.0", 8080), Fixture).serve_forever()
