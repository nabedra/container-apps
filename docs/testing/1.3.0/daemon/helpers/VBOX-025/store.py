"""Private IMDSv2 and policy-enforcing object receiver. Never log requests."""
from collections import Counter
import datetime as dt
from fnmatch import fnmatchcase
import hashlib
import hmac
import http.client
import http.server
import json
import os
from pathlib import Path
import secrets
import threading
import time
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

BUCKET = "vbox025-store"
REGION = "us-east-1"
BLOCK = 4 << 20
MARKER = b"vbox025-unaltered-data-001"
CHANGE = b"vbox025-replaced-data-002"
ROOT = Path(__file__).resolve().parents[6]


def sha(data):
    return hashlib.sha256(data).hexdigest()


class Store(http.server.ThreadingHTTPServer):
    request_queue_size = 32

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.endpoint = "http://127.0.0.1:" + str(self.server_port)
        policy = json.loads((ROOT / "aws-handler/policies/sandboxes.json").read_text().replace("BUCKET", BUCKET))
        self.rule, = policy["Statement"]
        assert self.rule["Effect"] == "Allow" and set(self.rule["Action"]) == {"s3:GetObject", "s3:PutObject"}
        assert self.rule["Resource"] == f"arn:aws:s3:::{BUCKET}/nca-sandboxes/v1/*"
        self.token = secrets.token_hex(18)
        self.role = dict(AccessKeyId=secrets.token_hex(10), SecretAccessKey=secrets.token_hex(20),
                         Token=secrets.token_urlsafe(34) + "+/=")
        self.lock = threading.Lock()
        self.count = Counter()
        self.denied = False
        self.sample = None
        self.watch = None
        self.captures = []
        self.commits = []
        Path("objects").mkdir()

    def handle_error(self, *args):
        self.count["errors"] += 1

    def capture(self):
        if not self.watch or len(self.captures) > len(self.commits):
            return
        pid, disk = self.watch
        # The worker unlinks its frozen XFS clone immediately after opening it.
        for fd in Path("/proc", str(pid), "fd").iterdir():
            try:
                if os.readlink(fd) == str(disk.with_name("transfer")) + " (deleted)":
                    if self.captures and os.path.samefile(fd, self.captures[-1].fileno()):
                        return
                    self.captures.append(fd.open("rb"))
                    return
            except FileNotFoundError:
                continue

    def allowed(self, method, path):
        action = {"PUT": "s3:PutObject", "GET": "s3:GetObject"}[method]
        return action in self.rule["Action"] and fnmatchcase("arn:aws:s3:::" + path[1:], self.rule["Resource"])

    def other_bucket(self):
        assert self.sample and not self.allowed("GET", "/other-store/nca-sandboxes/v1/object")
        conn = http.client.HTTPConnection(*self.server_address, timeout=5)
        try:
            conn.request("GET", self.sample.replace("/" + BUCKET + "/", "/other-store/", 1))
            status = conn.getresponse().status
            print("replay against another bucket", status)
            assert status == 403
        finally:
            conn.close()


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def send(self, code, body=b""):
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def metadata(self):
        s = self.server
        _, who, path = self.path.split("/", 2)
        if path == "latest/api/token" and self.command == "PUT":
            return self.send(200, s.token.encode())
        if self.headers.get("X-aws-ec2-metadata-token") != s.token:
            return self.send(401)
        suffix = path.removeprefix("latest/meta-data/")
        if suffix.startswith("iam/"):
            s.count[who + "_role_calls"] += 1
            if who != "controller":
                return self.send(403)
        values = {"placement/region": REGION, "placement/availability-zone": REGION + "a",
                  "instance-id": "i-" + who, "instance-type": "m7i.xlarge",
                  "iam/security-credentials/": "limited",
                  "iam/security-credentials/limited": json.dumps(s.role)}
        if suffix in values:
            return self.send(200, values[suffix].encode())
        self.send(404)

    def valid(self, url):
        # Reconstruct the SigV4 request independently, including method, path and expiry.
        role = self.server.role
        fields = dict(parse_qsl(url.query, strict_parsing=True))
        signature = fields.pop("X-Amz-Signature")
        stamp = fields["X-Amz-Date"]
        instant = dt.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
        signed = "host;if-none-match" if self.command == "PUT" else "host"
        scope = stamp[:8] + "/" + REGION + "/s3/aws4_request"
        if fields != {"X-Amz-Algorithm": "AWS4-HMAC-SHA256", "X-Amz-Date": stamp,
                      "X-Amz-Credential": role["AccessKeyId"] + "/" + scope, "X-Amz-Expires": "120",
                      "X-Amz-Security-Token": role["Token"], "X-Amz-SignedHeaders": signed}:
            return False
        if not -1 <= time.time() - instant.timestamp() <= 120 or "Authorization" in self.headers:
            return False
        headers = "".join(f"{h}:{self.headers[h]}\n" for h in signed.split(";"))
        query = urlencode(sorted(fields.items()), quote_via=quote, safe="")
        request = "\n".join([self.command, url.path, query, headers, signed, "UNSIGNED-PAYLOAD"])
        message = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, sha(request.encode())])
        key = ("AWS4" + role["SecretAccessKey"]).encode()
        for part in scope.split("/"):
            key = hmac.digest(key, part.encode(), "sha256")
        return hmac.compare_digest(signature, hmac.new(key, message.encode(), "sha256").hexdigest())

    def do_GET(self):
        if self.path.startswith(("/worker/", "/controller/")):
            return self.metadata()
        s = self.server
        url = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        valid = self.valid(url)
        allowed = s.allowed(self.command, url.path)
        with s.lock:
            if not (valid and allowed):
                s.count["cross_bucket" if url.path.startswith("/other-store/") and not valid and not allowed
                        else "invalid"] += 1
                return self.send(403)
            if s.denied:
                s.count["denied"] += 1
                return self.send(403)
            path = Path("objects", sha(url.path.encode()))
            block = "/blocks/" in url.path
            if not block:
                assert "/manifests/" in url.path
            kind = "block" if block else "manifest"
            s.count[self.command + "_" + kind] += 1
            s.capture()
            if self.command == "PUT":
                assert self.headers["If-None-Match"] == "*" and not path.exists()
                assert not block or len(body) == BLOCK + 28
                s.count["plaintext"] += int(MARKER in body or CHANGE in body)
                path.write_bytes(body)
                if not block:
                    s.commits.append((time.monotonic(), s.count["PUT_block"]))
                return self.send(200)
            s.sample = self.path
        self.send(200, path.read_bytes())

    do_PUT = do_GET
