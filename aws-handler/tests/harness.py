"""Test harness for the AWS helpers (``aws-handler/nca_aws``).

The handler is run as a real process, once per event, exactly as the cluster runs it: the event in
``NCA_EVENT``, a per-run key in ``NCA_API_KEY``, the cluster at ``NCA_ENDPOINT``. The two sides it
talks to are fakes:

- AWS is moto in server mode (a local fake of the EC2 and EFS APIs, ``ThreadedMotoServer``); the
  handler reaches it through ``AWS_ENDPOINT_URL``. NOTHING here talks to an AWS account.
- The cluster is the SDK test suite's ``FakeCluster`` (``sdk/python/tests/support``): an HTTPS
  endpoint with a throwaway CA, that checks the key and records every request. ``FakeApi`` below
  answers the calls the handler makes as ``docs/api/v3.md`` answers them.

Run (from ``aws-handler/``, with an interpreter that has ``moto[server,ec2,efs]``, ``boto3`` and
``Flask`` installed; the SDK needs nothing)::

    python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import base64
import email
import json
import os
import re
import subprocess
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent  # aws-handler/
REPO = ROOT.parent
SDK_SRC = REPO / "sdk" / "python" / "src"
SDK_TESTS = REPO / "sdk" / "python" / "tests"
GUARD = Path(__file__).resolve().parent / "guard"  # sitecustomize.py: refuses every non-loopback connection


def _install_network_guard() -> None:
    """The test process itself may not reach a real endpoint either (the handler processes get the
    same guard through their PYTHONPATH, see ``HandlerCase.handler_env``)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("nca_test_network_guard", GUARD / "sitecustomize.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.install()


_install_network_guard()

# The SDK's fake cluster. Appended, never inserted first, so ``tests`` stays this package.
if str(SDK_TESTS) not in sys.path:
    sys.path.append(str(SDK_TESTS))

# moto reads its system images when it is imported: a stand-in of Ubuntu 24.04 for each processor.
os.environ["MOTO_AMIS_PATH"] = str(Path(__file__).resolve().parent / "amis.json")
try:
    import boto3
    import requests
    from moto.server import ThreadedMotoServer
except ImportError as error:  # pragma: no cover - environment
    raise unittest.SkipTest(
        f"moto and boto3 are needed ({error}): pip install 'moto[server,ec2,efs]' boto3 Flask"
    ) from None

from support import FakeCluster, error as api_error, ok  # noqa: E402

REGION = "us-east-1"
# Credentials the handler is given. Distinctive, so a leak scan can look for them.
AWS_KEY_ID = "AKIATESTONLY000000XX"
AWS_SECRET = "TESTONLYsecretACCESSkey0123456789abcdefghijk"
SESSION_TOKEN = "TESTONLYsessionTOKEN0123456789abcdefghijklmnopqrstuvwxyz"

__all__ = [
    "AWS_KEY_ID", "AWS_SECRET", "SESSION_TOKEN", "AwsFaults", "FakeApi", "HandlerCase", "Result", "api_error", "ok",
    "event_json",
]


# ── moto ────────────────────────────────────────────────────────────────────────────────────

_MOTO: ThreadedMotoServer | None = None
_MOTO_URL = ""
_LOCK = threading.Lock()


def moto_url() -> str:
    """The URL of the one moto server of this process (started on first use)."""
    global _MOTO, _MOTO_URL
    import logging

    logging.getLogger("werkzeug").setLevel(logging.ERROR)  # one access-log line per AWS call otherwise
    with _LOCK:
        if _MOTO is None:
            server = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
            server.start()
            host, port = server.get_host_and_port()
            _MOTO, _MOTO_URL = server, f"http://{host}:{port}"
    return _MOTO_URL


def reset_moto() -> None:
    requests.post(moto_url() + "/moto-api/reset", timeout=30).raise_for_status()


def aws(service: str) -> Any:
    """A boto3 client for the test's own checks (and set-up) against moto."""
    return boto3.client(
        service, region_name=REGION, endpoint_url=moto_url(),
        aws_access_key_id=AWS_KEY_ID, aws_secret_access_key=AWS_SECRET,
    )


# ── the cluster side ────────────────────────────────────────────────────────────────────────


def event_json(fake: FakeCluster, type_: str, data: dict[str, Any], *, event_id: int = 101,
               app_id: str | None = None, machine_id: str | None = None) -> str:
    """A section 12.1 event as ``NCA_EVENT`` carries it (compact JSON)."""
    return json.dumps({
        "id": event_id, "cursor": event_id, "type": type_, "timestamp": 1765275243000,
        "cluster_id": fake.cluster_id, "app_id": app_id, "machine_id": machine_id, "data": data,
    }, separators=(",", ":"))


class FakeApi:
    """The daemon calls the handler makes, answered the way v3.md answers them. ``machines`` is what
    ``GET /v3/machines`` lists. No ``MachineScale`` is deployed.

    Every request is recorded by the ``FakeCluster`` (``fake.api_requests()``); ``invites`` keeps
    the tokens issued, so a test can compare an instance's user data with the bootstrap script
    the "cluster" handed out.
    """

    def __init__(self) -> None:
        self.fake = FakeCluster()
        self.fake.fallback = self._handle
        self.invites: list[dict[str, Any]] = []
        self.machines: list[dict[str, Any]] = []
        self.fake.on("GET", "/v3/info", ok({
            "api_version": 3, "cluster_id": self.fake.cluster_id, "cluster_name": "fake",
            "daemon_version": "1.2.6", "machine_id": "00000000000000a1", "scope": "infrastructure"}))
        self.fake.on("GET", "/v3/machine-scale", api_error(404, "not_found", "no machine scale is deployed"))
        self._routes = [
            ("GET", re.compile(r"/v3/machines"), lambda r: {"items": list(self.machines)}),
            ("POST", re.compile(r"/v3/machines:invite"), self._invite),
            ("POST", re.compile(r"/v3/tokens/([^/:]+):confirm"), lambda r, i: {"id": i, "active": True}),
            ("POST", re.compile(r"/v3/shortages/([^/:]+):failed"), lambda r, s: {}),
            ("POST", re.compile(r"/v3/machines/([^/:]+):drain"), lambda r, m: {
                "machine_id": m, "state": "completed", "message": None, "reason": None}),
            ("DELETE", re.compile(r"/v3/machines/([^/:]+)"), lambda r, m: {"removed": True}),
            ("POST", re.compile(r"/v3/volumes/([^/:]+):(done|failed)"), lambda r, i, verb: {"applied": True}),
        ]

    def _invite(self, request: Any) -> dict[str, Any]:
        n = len(self.invites) + 1
        body = request.json()
        value = f"ncaj_JOIN-VALUE-{n:04d}-ZZtestonlyZZ"
        token = {
            "id": f"4b1d0c9e7a{n:02x}", "scope": "join-as-worker", "value": value,
            "bootstrap": f"#!/bin/sh\n# bootstrap {n}\nexport NCA_JOIN_TOKEN={value}\nexec nca join\n",
            "expires_at": 1765276143000, "uses_left": body.get("max_uses", 1),
        }
        self.invites.append(token)
        return token

    def _handle(self, request: Any) -> Any:
        for method, pattern, answer in self._routes:
            match = pattern.fullmatch(request.path)
            if request.method == method and match:
                return ok(answer(request, *match.groups()))
        return None

    # -- what the test looks at ------------------------------------------------------------
    def requests(self, method: str | None = None, pattern: str | None = None) -> list[Any]:
        found = [r for r in self.fake.api_requests(method=method) if r.path != "/v3/info"]
        return [r for r in found if pattern is None or re.search(pattern, r.path)]

    def paths(self) -> list[str]:
        return [f"{r.method} {r.path}" for r in self.requests()]

    @property
    def secrets(self) -> list[str]:
        """Strings that must never show up in the handler's output: the key (whole, and its
        parts), every join token value and every bootstrap script."""
        key = self.fake.api_key
        out = [key.text, key.secret_part, key.meta_part]
        for token in self.invites:
            out += [token["value"], token["bootstrap"]]
        return out

    def stop(self) -> None:
        self.fake.stop()


# ── a proxy in front of moto that can refuse chosen calls ───────────────────────────────────


def action_of(method: str, path: str, body: bytes) -> str:
    """The AWS API action of a request: ``Action=`` of an EC2 query body, or the EFS operation
    named by its REST route."""
    if body.startswith(b"Action=") or b"&Action=" in body:
        return parse_qs(body.decode("utf-8", "replace")).get("Action", ["?"])[0]
    table = {
        ("POST", "/2015-02-01/access-points"): "CreateAccessPoint",
        ("GET", "/2015-02-01/access-points"): "DescribeAccessPoints",
        ("DELETE", "/2015-02-01/access-points/"): "DeleteAccessPoint",
    }
    for (verb, prefix), name in table.items():
        if method == verb and (path == prefix or (prefix.endswith("/") and path.startswith(prefix))):
            return name
    return f"{method} {path}"


class AwsFaults:
    """A local HTTP proxy between the handler and moto. It forwards every call, records the
    action names (``calls``), and answers the actions a test names with an AWS error instead
    (``fail``). moto has no fault injection of its own."""

    def __init__(self, upstream: str) -> None:
        self.upstream = upstream
        self.calls: list[str] = []
        self.rules: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # quiet
                pass

            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                action = action_of(self.command, self.path.split("?")[0], body)
                with outer._lock:
                    outer.calls.append(action)
                    rule = next((r for r in outer.rules if r["action"] == action and r["left"] != 0), None)
                    if rule and rule["left"] is not None:
                        rule["left"] -= 1
                if rule:
                    outer._refuse(self, rule, action)
                    return
                headers = {k: v for k, v in self.headers.items() if k.lower() not in ("host", "content-length")}
                answer = requests.request(self.command, outer.upstream + self.path, data=body, headers=headers,
                                          timeout=120)
                self.send_response(answer.status_code)
                for name, value in answer.headers.items():
                    if name.lower() not in ("content-length", "content-encoding", "transfer-encoding",
                                            "connection", "server", "date"):
                        self.send_header(name, value)
                self.send_header("Content-Length", str(len(answer.content)))
                self.end_headers()
                self.wfile.write(answer.content)

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def fail(self, action: str, code: str, *, status: int = 400, times: int | None = None,
             message: str = "refused by the test") -> None:
        """From now on ``action`` is answered with the AWS error ``code`` (``times`` calls, or
        every call)."""
        self.rules.append({"action": action, "code": code, "status": status, "left": times,
                           "message": message})

    def _refuse(self, request: Any, rule: dict[str, Any], action: str) -> None:
        if action in ("CreateAccessPoint", "DescribeAccessPoints", "DeleteAccessPoint"):
            body = json.dumps({"ErrorCode": rule["code"], "Message": rule["message"]}).encode()
            ctype, extra = "application/json", {"x-amzn-ErrorType": rule["code"]}
        else:
            body = (f'<?xml version="1.0" encoding="UTF-8"?><Response><Errors><Error><Code>{rule["code"]}</Code>'
                    f'<Message>{rule["message"]}</Message></Error></Errors><RequestID>test</RequestID>'
                    f'</Response>').encode()
            ctype, extra = "text/xml", {}
        request.send_response(rule["status"])
        request.send_header("Content-Type", ctype)
        for name, value in extra.items():
            request.send_header(name, value)
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)

    def count(self, action: str) -> int:
        return self.calls.count(action)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# ── running the handler ─────────────────────────────────────────────────────────────────────


def handler_command(event: str) -> list[str]:
    """The command of the job that listens for ``event``."""
    helper = "volumes" if '"type":"volume.' in event else "machines"
    return [sys.executable, "-m", "nca_aws", helper]


@dataclass
class Result:
    code: int
    out: str
    err: str
    env: dict[str, str] = field(default_factory=dict)

    @property
    def output(self) -> str:
        return self.out + "\n" + self.err


class HandlerCase(unittest.TestCase):
    """A fresh moto state and a fresh fake cluster per test."""

    api: FakeApi
    aws: AwsFaults

    def setUp(self) -> None:
        super().setUp()
        reset_moto()
        self.api = FakeApi()
        self.addCleanup(self.api.stop)
        self.aws = AwsFaults(moto_url())
        self.addCleanup(self.aws.stop)
        self.ec2 = aws("ec2")

    @property
    def fake(self) -> FakeCluster:
        return self.api.fake

    def event(self, type_: str, data: dict[str, Any], **kw: Any) -> str:
        return event_json(self.fake, type_, data, **kw)

    def handler_env(self, event: str, **env: str) -> dict[str, str]:
        """The environment of one handler process. It is the only way this suite starts the
        handler, and it fails closed: the handler gets fake credentials, an endpoint on this
        machine for every AWS service (``AWS_ENDPOINT_URL``), no instance metadata service, no
        home directory (so no profile or credentials file), and a ``sitecustomize`` first on its
        path that refuses every connection and every name lookup that is not loopback."""
        base = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.pathsep.join([str(GUARD), str(SDK_SRC)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "AWS_ENDPOINT_URL": self.aws.url,
            "AWS_ACCESS_KEY_ID": AWS_KEY_ID,
            "AWS_SECRET_ACCESS_KEY": AWS_SECRET,
            "AWS_SESSION_TOKEN": SESSION_TOKEN,
            "AWS_DEFAULT_REGION": REGION,
            "AWS_EC2_METADATA_DISABLED": "true",
            "NCA_EVENT": event,
            "NCA_ENDPOINT": self.fake.endpoint,
            "NCA_API_KEY": self.fake.api_key.text,
        }
        full = {**base, **env}
        endpoint = urlsplit(full["AWS_ENDPOINT_URL"]).hostname
        if endpoint not in ("127.0.0.1", "localhost", "::1"):
            raise AssertionError(f"the handler would be pointed at {full['AWS_ENDPOINT_URL']}: not a local fake")
        if full["AWS_ACCESS_KEY_ID"] != AWS_KEY_ID or full["AWS_SECRET_ACCESS_KEY"] != AWS_SECRET:
            raise AssertionError("the handler may only run with the suite's fake credentials")
        return full

    def run_handler(self, event: str, **env: str) -> Result:
        """Runs the handler as a process with ``event`` and the environment ``env`` (its
        configuration variables); returns its exit code and output."""
        full = self.handler_env(event, **env)
        done = subprocess.run(
            handler_command(event), env=full, capture_output=True, text=True,
            timeout=240, cwd=str(ROOT),
        )
        return Result(done.returncode, done.stdout, done.stderr, full)

    # -- checks every test shares ------------------------------------------------------------
    def assertNoSecrets(self, result: Result) -> None:
        """No credential, key, join token or bootstrap script in the handler's output."""
        text = result.output
        leaked = [name for name, value in [
            ("api key", self.fake.api_key.text), ("api key secret", self.fake.api_key.secret_part),
            ("api key metadata", self.fake.api_key.meta_part), ("aws key id", AWS_KEY_ID),
            ("aws secret", AWS_SECRET), ("aws session token", SESSION_TOKEN),
            *[(f"invite value {i}", t["value"]) for i, t in enumerate(self.api.invites)],
            *[(f"bootstrap {i}", t["bootstrap"]) for i, t in enumerate(self.api.invites)],
            ("bootstrap script marker", "NCA_JOIN_TOKEN"), ("join token marker", "ncaj_"),
        ] if value and value in text]
        self.assertEqual(leaked, [], f"the handler printed secrets: {leaked}\n{self._scrub(text)}")

    def assertExit(self, result: Result, code: int = 0) -> None:
        self.assertEqual(result.code, code, f"exit code\nstdout:\n{self._scrub(result.out)}\n"
                                            f"stderr:\n{self._scrub(result.err)}")

    def _scrub(self, text: str) -> str:
        for value in [self.fake.api_key.text, AWS_SECRET, SESSION_TOKEN, *self.api.secrets]:
            if value:
                text = text.replace(value, "<secret>")
        return text[-6000:]

    # -- set-up helpers ----------------------------------------------------------------------
    def network(self) -> dict[str, str]:
        """A VPC with a subnet in us-east-1a and one in us-east-1b; returns {zone: subnet id}."""
        vpc = self.ec2.create_vpc(CidrBlock="10.0.0.0/16")["Vpc"]["VpcId"]
        out = {}
        for i, zone in enumerate(["us-east-1a", "us-east-1b"]):
            out[zone] = self.ec2.create_subnet(
                VpcId=vpc, CidrBlock=f"10.0.{i}.0/24", AvailabilityZone=zone)["Subnet"]["SubnetId"]
        return out

    def security_group(self) -> str:
        """A security group in the VPC of ``network()``."""
        vpc = self.ec2.describe_subnets(Filters=[{"Name": "cidr-block", "Values": ["10.0.0.0/24"]}])["Subnets"][0]["VpcId"]
        return self.ec2.create_security_group(GroupName="nca", Description="of the test", VpcId=vpc)["GroupId"]

    def launch_template(self, name: str = "nca-worker", **data: Any) -> str:
        """A launch template with ``data``, or with the image for amd64."""
        ami = self.ec2.describe_images()["Images"][0]["ImageId"]
        self.ec2.create_launch_template(LaunchTemplateName=name, LaunchTemplateData=data or {"ImageId": ami})
        return name

    def instances(self, *, states: tuple[str, ...] = ("pending", "running")) -> list[dict[str, Any]]:
        found = []
        for page in self.ec2.get_paginator("describe_instances").paginate():
            for reservation in page["Reservations"]:
                found += [i for i in reservation["Instances"] if i["State"]["Name"] in states]
        return found

    def all_instances(self) -> list[dict[str, Any]]:
        return self.instances(states=("pending", "running", "stopping", "stopped", "shutting-down", "terminated"))

    def user_data(self, instance_id: str) -> str:
        raw = self.ec2.describe_instance_attribute(InstanceId=instance_id, Attribute="userData")
        value = raw.get("UserData", {}).get("Value", "")
        return base64.b64decode(value).decode("utf-8") if value else ""

    def assertBootstrap(self, user_data: str, bootstrap: str, label: str = "") -> None:
        """The start script in ``user_data`` holds the invite's bootstrap as it is, once."""
        parts = [p.get_payload(decode=True).decode() for p in email.message_from_string(user_data).walk()
                 if p.get_content_type() == "text/x-shellscript"]
        self.assertEqual(sum(p.count(bootstrap) for p in parts), 1, label)

    @staticmethod
    def tags_of(item: dict[str, Any]) -> dict[str, str]:
        return {t["Key"]: t["Value"] for t in item.get("Tags", [])}
