#!/usr/bin/env python3
"""Local IMDSv2 and EC2 Query fixture. No requests leave this Docker network."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

ZONES = {"11": "A", "12": "A", "13": "C", "14": "B", "15": "B", "16": "A", "17": "C"}
SUBNETS = {f"subnet-{z.lower()}": z for z in "ABC"}


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, body, status=200):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_PUT(self):
        self.reply("test-session" if self.path == "/latest/api/token" else "", 200 if self.path == "/latest/api/token" else 404)

    def do_GET(self):
        machine = self.client_address[0].rsplit(".", 1)[1]
        values = {
            "/": "reachable",  # unsigned SSM probe
            "/latest/meta-data/placement/region": "us-east-1",
            "/latest/meta-data/placement/availability-zone": ZONES.get(machine, ""),
            "/latest/meta-data/instance-id": f"i-fixture{machine}",
            "/latest/meta-data/instance-type": "t3.small",
            "/latest/meta-data/iam/security-credentials/": "fixture-role",
            "/latest/meta-data/iam/security-credentials/fixture-role": json.dumps({
                "AccessKeyId": "fixture", "SecretAccessKey": "fixture", "Token": "fixture",
            }),
        }
        self.reply(values.get(self.path, ""), 200 if self.path in values else 404)

    def do_POST(self):
        fields = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        if fields.get("Action") != ["DescribeSubnets"]:
            return self.reply("unsupported", 400)
        ids = [v[0] for k, v in fields.items() if k.startswith("SubnetId.")]
        items = "".join(
            f"<item><subnetId>{s}</subnetId><availabilityZone>{SUBNETS[s]}</availabilityZone>"
            "<state>available</state><vpcId>vpc-fixture</vpcId></item>"
            for s in ids if s in SUBNETS
        )
        self.reply(f"<DescribeSubnetsResponse><subnetSet>{items}</subnetSet></DescribeSubnetsResponse>")


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8081), Fixture).serve_forever()
