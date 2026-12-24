"""Support for the COR-326 scenarios (``test_cor326_*.py``): the AWS handler against moto.

What this adds to ``harness.py``:

- ``Wire``: a proxy in front of moto that records every AWS call of the handler (the action and its
  parameters, as the handler sent them), answers like EC2 does for a repeated ``ClientToken``
  (moto accepts the token but does not deduplicate on it, real EC2 does: the "twin" below), and
  injects faults: strip the token, blind a look-up (EC2's eventual consistency), lose a reply
  after the call was executed, kill the handler process when a call has been executed.
- ``Cor326Case.merged()``: one time-ordered log of the AWS calls (``Wire``) and of the cluster API
  calls (the fake cluster), and ``handle()``, which runs the handler for one event and compares the
  merged log with the scenario's row of the call table (``Expect``); every test also checks, in its
  clean-up, that no call of the whole test is outside the table of allowed calls.
- ``product_defect``: the suite's ``xfail(strict=True)`` (unittest: ``expectedFailure``, an unexpected
  success is a failed run).

NOTHING here talks to an AWS account: moto runs in server mode on loopback, the handler gets fake
credentials, the wire refuses a request signed by any other key, and ``guard/sitecustomize.py`` makes
every non-loopback connection and name lookup of the test process and of the handler process raise.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit

from .harness import AWS_KEY_ID, ROOT, HandlerCase, Result, action_of, handler_command, moto_url, requests

__all__ = [
    "ALLOWED_AWS", "ALLOWED_CLUSTER", "ANSWER", "CLUSTER_LOOKUPS", "Call", "Cor326Case", "Expect", "PLAN_TYPES", "VOLUME",
    "VolumeCase326", "Wire", "ZONES", "capacity_event_data", "check_calls", "cluster_calls", "cluster_name", "is_aws_write",
    "lookup_filter", "product_defect",
]

# ── the plan's instance table (machines/autoscaling.md, "Example: AWS EC2 handler") ─────────────

# (instance type, approx. allocatable cores, approx. allocatable GiB), smallest first.
PLAN_TYPES = (("t3.large", 1.75, 7.0), ("m6i.xlarge", 3.75, 14.5), ("m6i.2xlarge", 7.75, 29.5))

# ── the table of calls the handler may make (the files in ``policies/``, the record's calls) ───────────



def _policy_actions() -> frozenset[str]:
    out = set()
    for path in (ROOT / "policies").glob("*.json"):
        for statement in json.loads(path.read_text())["Statement"]:
            actions = statement["Action"]
            out |= {a.split(":")[1] for a in ([actions] if isinstance(actions, str) else actions)}
    return frozenset(out)


ALLOWED_AWS = _policy_actions()
# What the cluster is asked, not told. Left out of a row's ``cluster`` list, as the handshake is.
CLUSTER_LOOKUPS = frozenset({"GET /v3/info", "GET /v3/machines", "GET /v3/machines/{id}", "GET /v3/machine-scale"})
ALLOWED_CLUSTER = CLUSTER_LOOKUPS | frozenset({
    "POST /v3/machines:invite", "POST /v3/tokens/{id}:confirm",
    "POST /v3/machines/{id}:drain", "GET /v3/machines/{id}/drain", "DELETE /v3/machines/{id}",
    "POST /v3/volumes/{id}:done", "POST /v3/volumes/{id}:failed", "POST /v3/shortages/{id}:failed",
})

_CLUSTER_NAMES = [
    (re.compile(r"/v3/machines/[^/:]+:(\w+)$"), r"/v3/machines/{id}:\1"),
    (re.compile(r"/v3/machines/[^/:]+/drain$"), "/v3/machines/{id}/drain"),
    (re.compile(r"/v3/machines/[^/:]+$"), "/v3/machines/{id}"),
    (re.compile(r"/v3/tokens/[^/:]+:(\w+)$"), r"/v3/tokens/{id}:\1"),
    (re.compile(r"/v3/volumes/[^/:]+:(\w+)$"), r"/v3/volumes/{id}:\1"),
    (re.compile(r"/v3/shortages/[^/:]+:(\w+)$"), r"/v3/shortages/{id}:\1"),
]

_TWIN_ACTIONS = ("RunInstances", "CreateVolume")  # the EC2 calls that carry a ClientToken


def cluster_name(method: str, path: str) -> str:
    for pattern, template in _CLUSTER_NAMES:
        if pattern.search(path):
            return f"{method} {pattern.sub(template, path)}"
    return f"{method} {path}"


def is_aws_write(name: str) -> bool:
    return not name.startswith(("Describe", "Get", "List"))


def product_defect(reason: str) -> Callable[[Any], Any]:
    """``xfail(strict=True, reason="PRODUCT: ...")`` for a unittest suite: the test runs, its
    assertions stay as written, and a pass of it is reported as an unexpected success (a failed
    run), so the mark cannot outlive the defect."""

    def mark(test: Any) -> Any:
        @functools.wraps(test)
        def run(self: Any, *args: Any, **kwargs: Any) -> Any:
            try:
                return test(self, *args, **kwargs)
            except AssertionError as error:  # say what failed, so that an expected failure is not a silent one
                sys.stderr.write(f"\n[{test.__name__}] PRODUCT: {reason}\n  {str(error)[:1500]}\n")
                raise

        run.__product_defect__ = f"PRODUCT: {reason}"  # type: ignore[attr-defined]
        return unittest.expectedFailure(run)

    return mark


# ── one call in the merged log ──────────────────────────────────────────────────────────────────


@dataclass
class Call:
    at: float
    side: str  # "aws" (the handler's call to EC2 or EFS) or "nca" (its call to the cluster)
    name: str  # an AWS action, or "METHOD /v3/path/{id}:verb"
    params: dict[str, Any] = field(default_factory=dict)  # as the handler sent them
    status: int | None = None  # what the other side answered
    error: str | None = None  # the AWS error code answered, if any
    replayed: bool = False  # answered from the twin's memory of a ClientToken
    rewritten: bool = False  # the reply was changed by a ``Wire.rewrite`` rule
    headers: dict[str, str] = field(default_factory=dict)

    def __repr__(self) -> str:
        return f"{self.side}:{self.name}" + (f"[{self.error}]" if self.error else "")


def lookup_filter(params: dict[str, Any]) -> bool:
    """True for a describe call that looks resources up by tag (the handler's idempotency look-up)."""
    return any(k.startswith("Filter.") and k.endswith(".Name") and str(v).startswith("tag:")
               for k, v in params.items())


# ── the wire ────────────────────────────────────────────────────────────────────────────────────

_EMPTY = {"DescribeInstances": "reservationSet", "DescribeVolumes": "volumeSet"}


class Wire:
    """Proxy between the handler and moto. Same interface as the harness's ``AwsFaults``
    (``url``, ``calls``, ``rules``, ``fail``, ``count``, ``stop``) plus the recording and the fault
    injection described in the module doc."""

    def __init__(self, upstream: str, *, twin: bool = True) -> None:
        host = urlsplit(upstream).hostname
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise AssertionError(f"the wire may only forward to a local fake, not to {upstream}")
        self.upstream = upstream
        self.twin = twin
        self.entries: list[Call] = []
        self.calls: list[str] = []
        self.rules: list[dict[str, Any]] = []  # refusals, see ``fail``
        self.strip: set[str] = set()  # actions whose ClientToken is removed before they are executed
        self.blind_rules: list[dict[str, Any]] = []
        self.rewrite_rules: list[dict[str, Any]] = []
        self.lose_rules: list[dict[str, Any]] = []
        self.kill_rules: list[dict[str, Any]] = []
        self.violations: list[str] = []
        self.tokens: dict[tuple[str, str], dict[str, Any]] = {}
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _serve(self) -> None:
                outer._handle(self)

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = _serve

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    # -- faults ------------------------------------------------------------------------------
    def fail(self, action: str, code: str, *, status: int = 400, times: int | None = None,
             message: str = "refused by the test") -> None:
        """``action`` is answered with the AWS error ``code`` instead of being executed."""
        self.rules.append({"action": action, "code": code, "status": status, "left": times, "message": message})

    def blind(self, action: str, when: Callable[[dict[str, Any]], bool] = lambda p: True, *,
              times: int | None = None) -> None:
        """Calls of ``action`` for which ``when(params)`` holds are answered with an empty result
        and not executed: a look-up that does not see what was created a moment ago (EC2 is
        eventually consistent)."""
        self.blind_rules.append({"action": action, "when": when, "left": times})

    def rewrite(self, action: str, find: bytes, replace: bytes, *,
                when: Callable[[dict[str, Any]], bool] = lambda p: True, times: int | None = 1) -> None:
        """The reply of ``action`` is executed as usual and ``find`` is replaced by ``replace`` in it
        (for example a volume that reads ``creating`` for a while)."""
        self.rewrite_rules.append({"action": action, "find": find, "replace": replace, "when": when, "left": times})

    def lose_reply(self, action: str, *, times: int | None = 1) -> None:
        """The call is executed, then the connection is closed without a reply."""
        self.lose_rules.append({"action": action, "left": times})

    def kill_after(self, action: str, kill: Callable[[], None], *, nth: int = 1, executed: bool = True) -> None:
        """When the ``nth`` call of ``action`` arrives, ``kill()`` is called (the handler process
        dies). With ``executed`` the call is executed first and only its reply is lost, otherwise
        it never reaches EC2."""
        self.kill_rules.append({"action": action, "kill": kill, "nth": nth, "executed": executed, "done": False})

    # -- the request ---------------------------------------------------------------------------
    @staticmethod
    def _params(req: BaseHTTPRequestHandler, body: bytes) -> dict[str, Any]:
        text = body.decode("utf-8", "replace")
        if text.startswith("Action=") or "&Action=" in text:
            return dict(parse_qsl(text, keep_blank_values=True))
        if text.strip().startswith("{"):
            try:
                loaded = json.loads(text)
                return loaded if isinstance(loaded, dict) else {}
            except ValueError:
                return {}
        return dict(parse_qsl(urlsplit(req.path).query, keep_blank_values=True))

    def _handle(self, req: BaseHTTPRequestHandler) -> None:
        length = int(req.headers.get("Content-Length") or 0)
        body = req.rfile.read(length) if length else b""
        path = req.path.split("?")[0]
        action = action_of(req.command, path, body)
        params = self._params(req, body)
        entry = Call(time.monotonic(), "aws", action, params)
        with self._lock:
            self.entries.append(entry)
            self.calls.append(action)
            nth = sum(1 for c in self.entries if c.name == action)
        signer = re.search(r"Credential=([^/,\s]+)/", req.headers.get("Authorization", ""))
        if signer is None or signer.group(1) != AWS_KEY_ID:
            with self._lock:
                self.violations.append(f"{action} signed by {signer.group(1) if signer else 'nobody'}")
            self._error(req, entry, 403, "AuthFailure", "not the suite's fake credentials", action)
            return
        sent = dict(params)
        if action in self.strip and "ClientToken" in sent:
            del sent["ClientToken"]
            body = urlencode([(k, v) for k, v in parse_qsl(body.decode(), keep_blank_values=True)
                              if k != "ClientToken"]).encode()
        with self._lock:
            rule = next((r for r in self.rules if r["action"] == action and r["left"] != 0), None)
            if rule is not None and rule["left"] is not None:
                rule["left"] -= 1
            blind = next((r for r in self.blind_rules
                          if r["action"] == action and r["left"] != 0 and r["when"](params)), None)
            if blind is not None and blind["left"] is not None:
                blind["left"] -= 1
            kill = next((r for r in self.kill_rules if r["action"] == action and not r["done"] and r["nth"] == nth), None)
            if kill is not None:
                kill["done"] = True
        if rule is not None:
            self._error(req, entry, rule["status"], rule["code"], rule["message"], action)
            return
        if blind is not None:
            tag = _EMPTY[action]
            content = (f'<?xml version="1.0" encoding="UTF-8"?><{action}Response '
                       f'xmlns="http://ec2.amazonaws.com/doc/2016-11-15/"><requestId>blind</requestId>'
                       f"<{tag}/></{action}Response>").encode()
            entry.status = 200
            self._reply(req, 200, {"Content-Type": "text/xml"}, content)
            return
        if kill is not None and not kill["executed"]:
            kill["kill"]()
            entry.status = None
            return
        token = sent.get("ClientToken")
        status, headers, content = None, {}, b""
        if self.twin and action in _TWIN_ACTIONS and token:
            fingerprint = tuple(sorted((k, str(v)) for k, v in sent.items() if k != "ClientToken"))
            with self._lock:
                seen = self.tokens.get((action, token))
            if seen is not None and seen["fingerprint"] == fingerprint:
                entry.replayed = True
                status, headers, content = seen["status"], seen["headers"], seen["content"]
            elif seen is not None:
                self._error(req, entry, 400, "IdempotentParameterMismatch",
                            "the same ClientToken was used with other parameters", action)
                return
        if status is None:
            answer = requests.request(req.command, self.upstream + req.path, data=body, timeout=120, headers={
                k: v for k, v in req.headers.items() if k.lower() not in ("host", "content-length")})
            status, content = answer.status_code, answer.content
            headers = {k: v for k, v in answer.headers.items() if k.lower() not in (
                "content-length", "content-encoding", "transfer-encoding", "connection", "server", "date")}
            if self.twin and action in _TWIN_ACTIONS and token and status < 300:
                with self._lock:
                    self.tokens[(action, token)] = {"fingerprint": fingerprint, "status": status,
                                                    "headers": headers, "content": content}
        entry.status = status
        if status >= 400:
            found = re.search(rb"<Code>([^<]+)</Code>", content)
            entry.error = found.group(1).decode() if found else None
        with self._lock:
            lose = next((r for r in self.lose_rules if r["action"] == action and r["left"] != 0), None)
            if lose is not None and lose["left"] is not None:
                lose["left"] -= 1
            rewrite = next((r for r in self.rewrite_rules if r["action"] == action and r["left"] != 0
                            and r["when"](params) and r["find"] in content), None)
            if rewrite is not None and rewrite["left"] is not None:
                rewrite["left"] -= 1
        if rewrite is not None:
            content = content.replace(rewrite["find"], rewrite["replace"])
            entry.rewritten = True
        if kill is not None:
            kill["kill"]()
            return
        if lose is not None:
            return  # executed; the connection closes with no reply
        self._reply(req, status, headers, content)

    @staticmethod
    def _reply(req: BaseHTTPRequestHandler, status: int, headers: dict[str, str], content: bytes) -> None:
        req.send_response(status)
        for name, value in headers.items():
            req.send_header(name, value)
        req.send_header("Content-Length", str(len(content)))
        req.end_headers()
        req.wfile.write(content)

    def _error(self, req: BaseHTTPRequestHandler, entry: Call, status: int, code: str, message: str,
               action: str) -> None:
        entry.status, entry.error = status, code
        if action in ("CreateAccessPoint", "DescribeAccessPoints", "DeleteAccessPoint"):
            content = json.dumps({"ErrorCode": code, "Message": message}).encode()
            headers = {"Content-Type": "application/json", "x-amzn-ErrorType": code}
        else:
            content = (f'<?xml version="1.0" encoding="UTF-8"?><Response><Errors><Error><Code>{code}</Code>'
                       f"<Message>{message}</Message></Error></Errors><RequestID>test</RequestID></Response>").encode()
            headers = {"Content-Type": "text/xml"}
        self._reply(req, status, headers, content)

    # -- what a test looks at ------------------------------------------------------------------
    def count(self, action: str) -> int:
        return self.calls.count(action)

    def of(self, action: str) -> list[Call]:
        return [c for c in self.entries if c.name == action]

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# ── the call table ──────────────────────────────────────────────────────────────────────────────


@dataclass
class Expect:
    """One row of the call table: what a scenario's run may do, exactly.

    ``writes``: the AWS calls that change something, in order. ``cluster``: the cluster API calls
    that tell the cluster something (``CLUSTER_LOOKUPS`` left out), in order. ``reads``: the look-ups it may make
    (a set: how many times a waiter polls is not part of the contract); ``None`` means any of
    the README's allowed look-ups."""

    writes: list[str] = field(default_factory=list)
    cluster: list[str] = field(default_factory=list)
    reads: Iterable[str] | None = None


def check_calls(case: unittest.TestCase, calls: list[Call], expect: Expect, label: str = "") -> None:
    """Compares a merged log with a row of the table; raises ``AssertionError`` on any difference
    and on any call outside the table of allowed calls."""
    aws = [c for c in calls if c.side == "aws"]
    nca = [c for c in calls if c.side == "nca" and c.name not in CLUSTER_LOOKUPS]
    where = f" ({label})" if label else ""
    outside = [repr(c) for c in calls if (c.side == "aws" and c.name not in ALLOWED_AWS)
               or (c.side == "nca" and c.name not in ALLOWED_CLUSTER)]
    case.assertEqual(outside, [], f"calls outside the table{where}")
    case.assertEqual([c.name for c in aws if is_aws_write(c.name)], expect.writes, f"AWS calls{where}: {aws}")
    case.assertEqual([c.name for c in nca], expect.cluster, f"cluster calls{where}: {nca}")
    if expect.reads is not None:
        extra = {c.name for c in aws if not is_aws_write(c.name)} - set(expect.reads)
        case.assertEqual(extra, set(), f"look-ups outside the row{where}")


# ── the case ────────────────────────────────────────────────────────────────────────────────────


def capacity_event_data(**over: Any) -> dict[str, Any]:
    """A ``capacity.needed`` payload of a pending request, without a machine scale."""
    data: dict[str, Any] = {
        "shortage_id": "sh-41", "reason": "pending", "room": None, "needed": None, "requires": {},
        "pending_since": "2026-12-09T10:14:03Z", "pending_pods": 3,
        "requested": {"cpu": 1.5, "memory": "3Gi", "disk": "20Gi"},
        "largest_pod": {"cpu": 1.0, "memory": "2Gi", "disk": "20Gi"},
        "architectures": ["amd64"], "preferred_zone": None, "required_zone": None, "joining": 0, "machines": 4,
    }
    data.update(over)
    return data


def cluster_calls(fake: Any) -> list[Call]:
    """The requests a fake cluster recorded, as calls of the merged log."""
    out = []
    for r in list(fake.requests):
        body: dict[str, Any] = {}
        if r.body:
            try:
                loaded = r.json()
                body = loaded if isinstance(loaded, dict) else {}
            except ValueError:
                body = {}
        out.append(Call(r.at, "nca", cluster_name(r.method, r.path), body, headers=dict(r.headers)))
    return out


class Cor326Case(HandlerCase):
    """``HandlerCase`` with the recording ``Wire`` instead of ``AwsFaults``, the merged log, and the
    check of every test's calls against the table of allowed calls."""

    def setUp(self) -> None:
        super().setUp()
        self.aws.stop()  # the harness's recorder is replaced by the wire
        self.aws = Wire(moto_url())
        self.addCleanup(self.aws.stop)
        self.addCleanup(self._calls_stay_in_the_table)

    # -- logs ----------------------------------------------------------------------------------
    def merged(self) -> list[Call]:
        """Every AWS call (``Wire``) and every cluster call (the fake cluster), in the order they
        arrived (both sides stamp ``time.monotonic()`` when they read the request)."""
        return sorted([*self.aws.entries, *cluster_calls(self.fake)], key=lambda c: c.at)

    def forget_calls(self) -> None:
        """Starts a new log (a scenario's set-up through the handler is not part of its row)."""
        self.aws.entries.clear()
        self.aws.calls.clear()
        self.fake.requests.clear()

    def _calls_stay_in_the_table(self) -> None:
        self.assertEqual(self.aws.violations, [], "a request not signed by the suite's fake key reached the wire")
        outside = [repr(c) for c in self.merged() if (c.side == "aws" and c.name not in ALLOWED_AWS)
                   or (c.side == "nca" and c.name not in ALLOWED_CLUSTER)]
        self.assertEqual(outside, [], "the handler made calls outside the table of allowed calls")

    # -- running -------------------------------------------------------------------------------
    def handle(self, event: str, expect: Expect | None = None, *, label: str = "", **env: str) -> Result:
        """Runs the handler once for ``event`` from a clean log; with ``expect`` the merged log of
        that run must equal the row. The result is returned for further checks."""
        self.forget_calls()
        result = self.run_handler(event, **env)
        self._record_log(label)
        if expect is not None:
            check_calls(self, self.merged(), expect, label)
        return result

    def _record_log(self, label: str) -> None:
        """``COR326_CALL_LOG=<file>`` appends the scenario's call log as one JSON line (evidence)."""
        path = os.environ.get("COR326_CALL_LOG")
        if not path:
            return
        row = {"test": self.id(), "label": label, "calls": [
            {"side": c.side, "name": c.name, "status": c.status, "error": c.error} for c in self.merged()]}
        with open(path, "a", encoding="utf-8") as out:
            out.write(json.dumps(row) + "\n")

    def run_killed(self, event: str, *, kill_on: str, nth: int = 1, executed: bool = True, **env: str) -> Result:
        """Runs the handler and kills the process (SIGKILL) when its ``nth`` call of ``kill_on``
        arrives: ``executed`` says whether EC2 has executed it (only the reply is lost) or not."""
        holder: list[subprocess.Popen[str]] = []

        def kill() -> None:
            while not holder:
                time.sleep(0.01)
            holder[0].kill()

        self.aws.kill_after(kill_on, kill, nth=nth, executed=executed)
        process = subprocess.Popen(
            handler_command(event), env=self.handler_env(event, **env), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, cwd=str(ROOT))
        holder.append(process)
        out, err = process.communicate(timeout=240)
        return Result(process.returncode, out, err, {})

    # -- fixtures --------------------------------------------------------------------------------
    def tagged_instance(self, *, zone: str = "us-east-1a", cluster: str | None = None) -> str:
        """An instance that carries this cluster's ``nca-cluster`` tag, as the handler's launches do
        (created straight in moto, not through the wire)."""
        ami = self.ec2.describe_images()["Images"][0]["ImageId"]
        return self.ec2.run_instances(
            ImageId=ami, MinCount=1, MaxCount=1, Placement={"AvailabilityZone": zone},
            TagSpecifications=[{"ResourceType": "instance", "Tags": [
                {"Key": "nca-cluster", "Value": cluster or self.fake.cluster_id},
                {"Key": "nca-shortage", "Value": "sh-1"}]}],
        )["Instances"][0]["InstanceId"]

    def instance_state(self, instance: str) -> str:
        return self.ec2.describe_instances(InstanceIds=[instance])["Reservations"][0]["Instances"][0]["State"]["Name"]

    def reservations(self) -> list[list[str]]:
        """The instance ids of each reservation, in moto (one RunInstances makes one reservation)."""
        out = []
        for page in self.ec2.get_paginator("describe_instances").paginate():
            for r in page["Reservations"]:
                out.append(sorted(i["InstanceId"] for i in r["Instances"]
                                  if i["State"]["Name"] in ("pending", "running")))
        return [r for r in out if r]

    def writes_and_answers(self) -> list[str]:
        """The merged log reduced to what changes something: the AWS calls that write and the
        cluster calls (handshake left out), in the order they arrived."""
        return [c.name for c in self.merged()
                if (c.side == "aws" and is_aws_write(c.name)) or (c.side == "nca" and c.name not in CLUSTER_LOOKUPS)]

    def order(self, *names: str) -> None:
        """The merged log holds ``names`` as a subsequence, in that order (look-ups in between are
        fine); the first occurrence of each name after the previous one counts."""
        log = [c.name for c in self.merged()]
        position, previous = -1, "the start"
        for name in names:
            try:
                position = log.index(name, position + 1)
            except ValueError:
                self.fail(f"{name!r} does not follow {previous!r} in the call log:\n  " + "\n  ".join(log))
            previous = name


# ── volumes ─────────────────────────────────────────────────────────────────────────────────────

VOLUME = "v-00000000000000a1"
ANSWER = r"/v3/volumes/[^/]+:(done|failed)"
ZONES = ("us-east-1a", "us-east-1b")


class VolumeCase326(Cor326Case):
    """One instance in us-east-1a (and one in us-east-1b), and the helpers the ``volume.*`` scenarios share."""

    def setUp(self) -> None:
        super().setUp()
        self.instances_by_zone = {zone: self._plain_instance(zone) for zone in ZONES}
        self.instance = self.instances_by_zone["us-east-1a"]

    def _plain_instance(self, zone: str) -> str:
        ami = self.ec2.describe_images()["Images"][0]["ImageId"]
        return self.ec2.run_instances(ImageId=ami, MinCount=1, MaxCount=1,
                                      Placement={"AvailabilityZone": zone})["Instances"][0]["InstanceId"]

    def data(self, **over: Any) -> dict[str, Any]:
        base = {"volume_id": VOLUME, "app_id": "db", "name": "data", "slot": 0, "type": "persistent",
                "labels": {}, "zone": "us-east-1a", "machine_id": "00000000000000b1", "instance_id": self.instance}
        base.update(over)
        return base

    def volume_event(self, verb: str, data: dict[str, Any], event_id: int) -> str:
        """The event with the ID of its request: another event is another request."""
        return self.event(f"volume.{verb}", {"request_id": f"rq-{event_id}", **data}, event_id=event_id, app_id="db")

    def volume_run(self, verb: str, event_id: int = 301, data: dict[str, Any] | None = None,
                   expect: Expect | None = None, label: str = "", **env: str) -> Result:
        event = self.volume_event(verb, data or self.data(), event_id)
        return self.handle(event, expect, label=label or f"volume.{verb} event {event_id}", **env)

    def mine(self) -> list[dict[str, Any]]:
        """The EBS volumes of the scenario (the root volumes of the instances left out)."""
        return [v for v in self.ec2.describe_volumes()["Volumes"]
                if v["State"] not in ("deleting", "deleted") and "nca-volume" in self.tags_of(v)]

    def make_volume(self, *, size: int = 10, attach: bool = False, volume: str = VOLUME,
                    zone: str = "us-east-1a") -> str:
        ebs = self.ec2.create_volume(
            AvailabilityZone=zone, Size=size, VolumeType="gp3",
            TagSpecifications=[{"ResourceType": "volume", "Tags": [
                {"Key": "nca-cluster", "Value": self.fake.cluster_id}, {"Key": "nca-volume", "Value": volume}]}],
        )["VolumeId"]
        if attach:
            self.ec2.attach_volume(VolumeId=ebs, InstanceId=self.instances_by_zone[zone], Device="/dev/sdf")
        return ebs

    def attached_to(self, ebs: str) -> list[str]:
        vol = self.ec2.describe_volumes(VolumeIds=[ebs])["Volumes"][0]
        return [a["InstanceId"] for a in vol.get("Attachments", []) if a["State"] in ("attaching", "attached")]

    def size_of(self, ebs: str) -> int:
        return self.ec2.describe_volumes(VolumeIds=[ebs])["Volumes"][0]["Size"]

    def answers(self) -> list[tuple[str, dict[str, Any]]]:
        """The volume answers of the last run: (verb, body)."""
        return [(c.name.rsplit(":", 1)[1], c.params) for c in self.merged()
                if c.side == "nca" and c.name.startswith("POST /v3/volumes/")]

    @staticmethod
    def tag_map(params: dict[str, Any]) -> dict[str, str]:
        """The tags of a ``TagSpecification`` in the flat query parameters of a CreateVolume."""
        out = {}
        for key, value in params.items():
            found = re.fullmatch(r"TagSpecification\.1\.Tag\.(\d+)\.Key", key)
            if found:
                out[value] = params[f"TagSpecification.1.Tag.{found.group(1)}.Value"]
        return out


