"""Scanner, captures and the local HTTPS fixture for the PYV-003 combined live run.

The fixture is a TLS peer on 127.0.0.1 that forwards every SDK request to a live v3 cluster
(replacing the fixture-CA key metadata with the cluster key it stands for) and can be armed to
answer a chosen request itself with an error that echoes the Authorization header, its parts and
the request body values. Nothing here prints or stores credential material: every emitted line
passes through the marker redaction.
"""

import base64
import http.client
import json
import re
import ssl
import threading
import time
import traceback
from dataclasses import asdict, dataclass, field, is_dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit


def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def unb64url(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def text_forms(text):
    """The text, its JSON-escaped forms (ASCII and non-ASCII) and its percent-encoded form."""
    seen = []
    for form in (text, json.dumps(text)[1:-1], json.dumps(text, ensure_ascii=False)[1:-1], quote(text, safe="")):
        if form not in seen:
            seen.append(form)
    return seen


class Markers:
    """Sentinels by label and group; scans text for every form of every marker."""

    def __init__(self):
        self.forms = {}
        self.group = {}
        self.text = {}

    def add(self, label, text, group):
        assert len(text) >= 8, label
        self.text[label] = text
        self.forms[label] = tuple(text_forms(text))
        self.group[label] = group

    def add_key(self, group, key, prefix=""):
        _, meta, secret = key.split(".")
        raw = unb64url(secret)
        self.add(f"{group}-{prefix}key", key, group)
        self.add(f"{group}-{prefix}metadata", meta, group)
        self.add(f"{group}-secret", secret, group)
        self.add(f"{group}-secret-hex", raw.hex(), group)
        self.add(f"{group}-secret-b64std", base64.b64encode(raw).decode(), group)

    def allowed(self, label, allow):
        group = self.group[label]
        return any(group == name or group.startswith(name + "-") for name in allow)

    def scan(self, text, allow=()):
        return sorted(label for label, forms in self.forms.items()
                      if not self.allowed(label, allow) and any(form in text for form in forms))

    def redact(self, text):
        for label in sorted(self.forms, key=lambda name: -max(len(f) for f in self.forms[name])):
            for form in self.forms[label]:
                text = text.replace(form, f"<{label}>")
        return text

    def groups(self, labels):
        return sorted({self.group[label] for label in labels})


@dataclass
class Capture:
    label: str
    kind: str
    text: str
    context: str = ""
    allow: tuple = ()


class Captures:
    def __init__(self, markers):
        self.markers = markers
        self.items = []
        self.context = "main"

    def add(self, label, kind, text, allow=()):
        self.items.append(Capture(label, kind, text, self.context, tuple(allow)))

    def public(self, obj):
        if hasattr(obj, "to_dict"):
            data = obj.to_dict()
        elif is_dataclass(obj) and not isinstance(obj, type):
            data = asdict(obj)
        else:
            data = obj
        return json.dumps(data, default=str, sort_keys=True, ensure_ascii=False)

    def obj(self, label, obj, *, public=None, allow=(), public_allow=None):
        self.add(label, "str", str(obj), allow)
        self.add(label, "repr", repr(obj), allow)
        if public is not None:
            self.add(label, "public", self.public(public), allow if public_allow is None else public_allow)

    def error(self, label, error, allow=()):
        self.add(label, "str", str(error), allow)
        self.add(label, "repr", repr(error), allow)
        fields = {name: repr(value) for name, value in vars(error).items()}
        fields["args"] = repr(error.args)
        self.add(label, "fields", json.dumps(fields, sort_keys=True, ensure_ascii=False), allow)
        self.add(label, "traceback", "".join(traceback.format_exception(error)), allow)
        try:
            raise RuntimeError("caller wraps an SDK exception") from error
        except RuntimeError as wrapper:
            self.add(label, "chained traceback", "".join(traceback.format_exception(wrapper)), allow)
        try:
            try:
                raise error
            except type(error):
                raise RuntimeError("caller raises while handling an SDK exception")
        except RuntimeError as wrapper:
            self.add(label, "context traceback", "".join(traceback.format_exception(wrapper)), allow)

    def scan_all(self):
        """(hits by capture, per-context counts). A hit is a label found outside the allowed groups."""
        hits = []
        counts = {}
        for item in self.items:
            found = self.markers.scan(item.text, item.allow)
            row = counts.setdefault(item.context, {"captures": 0, "hits": 0})
            row["captures"] += 1
            if found:
                row["hits"] += 1
                hits.append({"label": item.label, "kind": item.kind, "context": item.context,
                             "markers": found, "groups": self.markers.groups(found)})
        return hits, counts


@dataclass
class Ctx:
    method: str
    path: str
    query: dict
    raw: bytes
    auth: str
    headers: dict
    body: object = None

    @property
    def bearer(self):
        return self.auth.removeprefix("Bearer ")

    def leaves(self):
        out = []

        def walk(value):
            if isinstance(value, str):
                out.append(value)
            elif isinstance(value, dict):
                for item in value.values():
                    walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)
        walk(self.body)
        return out


@dataclass
class Reply:
    status: int = 200
    headers: dict = field(default_factory=dict)
    body: bytes = b""
    content_type: str = "application/json"
    delay: float = 0.0
    action: str = "reply"          # reply, drop, truncate
    forward_first: bool = False    # forward to the cluster, then discard its answer


@dataclass
class Rule:
    name: str
    path: re.Pattern
    method: str | None
    count: int | None
    action: object
    when: object = None
    hits: int = 0


class Fixture:
    def __init__(self, context, upstream_context, upstream, cluster_id, markers):
        self.context = context
        self.upstream_context = upstream_context
        self.upstream = upstream
        self.cluster_id = cluster_id
        self.markers = markers
        self.keymap = {}       # secret part -> real key
        self.rules = []
        self.lock = threading.Lock()
        self.log = []
        self.bodies = []       # (index, allow groups, bytes) of what the cluster answered
        self.issuances = {}    # token id -> issuance answer
        self.stage = "setup"
        self.errors = []
        self.server = None
        self.thread = None

    # ---- keys -------------------------------------------------------------------------------
    def register(self, real_key, fixture_key):
        self.keymap[fixture_key.split(".")[2]] = real_key

    # ---- rules ------------------------------------------------------------------------------
    def arm(self, name, path, action, *, method=None, count=1, when=None):
        rule = Rule(name, re.compile(path), method, count, action, when)
        with self.lock:
            self.rules.append(rule)
        return rule

    def disarm(self, rule):
        with self.lock:
            if rule in self.rules:
                self.rules.remove(rule)

    def take(self, ctx):
        with self.lock:
            for rule in self.rules:
                if rule.method and rule.method != ctx.method:
                    continue
                if not rule.path.fullmatch(ctx.path):
                    continue
                if rule.when and not rule.when(ctx):
                    continue
                rule.hits += 1
                if rule.count is not None:
                    rule.count -= 1
                    if rule.count <= 0:
                        self.rules.remove(rule)
                return rule
        return None

    # ---- echo -------------------------------------------------------------------------------
    def echo_items(self, ctx):
        items = [ctx.auth, ctx.bearer]
        parts = ctx.bearer.split(".")
        if len(parts) == 3:
            items += parts[1:]
        if ctx.raw:
            items.append(ctx.raw.decode("utf-8", "replace"))
            items += ctx.leaves()
        return [item for item in items if item]

    def echo_text(self, items):
        out = []
        for item in items:
            for form in text_forms(item):
                if form not in out:
                    out.append(form)
        return " | ".join(out)

    # ---- server -----------------------------------------------------------------------------
    def start(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def dispatch(self):
                try:
                    fixture.handle(self)
                except OSError:
                    pass
                except Exception:
                    fixture.errors.append(traceback.format_exc())

            do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = dispatch

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            request_queue_size = 64

            def finish_request(self, request, client_address):
                request.settimeout(30)
                try:
                    tls = fixture.context.wrap_socket(request, server_side=True)
                except (ssl.SSLError, OSError):
                    return
                try:
                    Handler(tls, client_address, self)
                finally:
                    try:
                        tls.close()
                    except OSError:
                        pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        return f"https://127.0.0.1:{self.port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)

    # ---- request handling -------------------------------------------------------------------
    def handle(self, h):
        raw = h.rfile.read(int(h.headers.get("Content-Length") or 0))
        address = urlsplit(h.path)
        try:
            body = json.loads(raw) if raw else None
        except ValueError:
            body = None
        ctx = Ctx(h.command, address.path, parse_qs(address.query), raw, h.headers.get("Authorization", ""),
                  {key.lower(): value for key, value in h.headers.items()}, body)
        rule = self.take(ctx)
        entry = {"n": len(self.log) + 1, "stage": self.stage, "method": ctx.method, "path": ctx.path,
                 "request_bytes": len(raw), "fault": rule.name if rule else None}
        self.log.append(entry)
        if rule is None:
            self.forward(h, ctx, entry)
            return
        reply = rule.action(ctx, self)
        if reply.forward_first:
            self.forward(h, ctx, entry, send=False)
        if reply.delay:
            time.sleep(reply.delay)
        entry["status"] = reply.status if reply.action == "reply" else reply.action
        entry["forwarded"] = reply.forward_first
        if reply.action == "drop":
            h.close_connection = True
            return
        h.send_response(reply.status)
        h.send_header("Content-Type", reply.content_type)
        h.send_header("Content-Length", str(len(reply.body) + (64 if reply.action == "truncate" else 0)))
        h.send_header("Connection", "close")
        h.send_header("X-NCA-Cluster-Id", self.cluster_id)
        for key, value in reply.headers.items():
            h.send_header(key, value)
        h.end_headers()
        h.wfile.write(reply.body)
        h.close_connection = True

    HOP = {"host", "connection", "content-length", "keep-alive", "transfer-encoding", "authorization"}

    def forward(self, h, ctx, entry, send=True):
        headers = {k: v for k, v in ctx.headers.items() if k not in self.HOP}
        parts = ctx.bearer.split(".")
        real = self.keymap.get(parts[2]) if len(parts) == 3 else None
        headers["Authorization"] = f"Bearer {real}" if real else ctx.auth
        connection = http.client.HTTPSConnection(*self.upstream, context=self.upstream_context, timeout=120)
        try:
            connection.request(ctx.method, h.path, ctx.raw or None, headers)
            response = connection.getresponse()
            entry["upstream_status"] = response.status
            entry["request_id"] = response.getheader("X-Request-Id")
            allow = ("issued", "join", "bootstrap") if ctx.method == "POST" and ctx.path in (
                "/v3/tokens", "/v3/machines:invite") else ()
            if ctx.method == "GET" and re.fullmatch(r"/v3/(apps|jobs)(/[^/]+(/history)?)?", ctx.path):
                allow = ("literal",)  # ordinary file contents are declaration data
            streaming = "ndjson" in (response.getheader("Content-Type") or "")
            skip = {"transfer-encoding", "connection", "content-length", "keep-alive"}
            if not send:
                response.read()
                entry["response_bytes"] = 0
                return
            if streaming:
                h.send_response(response.status)
                for key, value in response.getheaders():
                    if key.lower() not in skip:
                        h.send_header(key, value)
                h.send_header("Connection", "close")
                h.end_headers()
                total = bytearray()
                while True:
                    chunk = response.read1(65536)
                    if not chunk:
                        break
                    if len(total) < 1_000_000:
                        total += chunk
                    h.wfile.write(chunk)
                entry["response_bytes"] = len(total)
                self.bodies.append((entry["n"], allow, bytes(total)))
                h.close_connection = True
                return
            data = response.read()
            entry["response_bytes"] = len(data)
            entry["status"] = response.status
            self.bodies.append((entry["n"], allow, data))
            if ctx.method == "POST" and allow and 200 <= response.status < 300:
                answer = json.loads(data)
                self.issuances[answer["id"]] = answer
            h.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in skip:
                    h.send_header(key, value)
            h.send_header("Content-Length", str(len(data)))
            h.send_header("Connection", "close")
            h.end_headers()
            h.wfile.write(data)
            h.close_connection = True
        finally:
            connection.close()

    # ---- raw wire scan ----------------------------------------------------------------------
    def scan_wire(self):
        hits = []
        total = 0
        for index, allow, data in self.bodies:
            total += 1
            text = data.decode("utf-8", "replace")
            found = self.markers.scan(text, allow)
            if found:
                entry = self.log[index - 1]
                hits.append({"n": index, "method": entry["method"], "path": entry["path"], "markers": found})
        return hits, total


# ---- reply builders --------------------------------------------------------------------------

def envelope(status, code, message, *, path=None, request_id=None, header_request_id=None, details=None):
    error = {"code": code, "message": message}
    if path is not None:
        error["path"] = path
    if request_id is not None:
        error["request_id"] = request_id
    if details is not None:
        error["details"] = details
    headers = {"X-Request-Id": header_request_id} if header_request_id else {}
    return Reply(status, headers, json.dumps({"error": error}).encode())


def echo_bundle(status, code):
    """The error echoes the whole header, its parts, the body and every body value in each field."""
    def action(ctx, fixture):
        text = fixture.echo_text(fixture.echo_items(ctx))
        parts = ctx.bearer.split(".")
        return envelope(status, code, f"echo: {text}", path=parts[1] if len(parts) == 3 else None,
                        request_id=parts[2] if len(parts) == 3 else None,
                        header_request_id=parts[2] if len(parts) == 3 else None, details={"echo": text})
    return action


def echo_isolated(status, code, text, where):
    """The error echoes exactly one value in exactly one field."""
    def action(ctx, fixture):
        kwargs = {"message": "echo: " + text if where == "message" else "synthetic isolated echo"}
        fields = {"path": None, "request_id": None, "header_request_id": None}
        wire_code = code
        if where == "path":
            fields["path"] = text
        elif where == "request_id":
            fields["request_id"] = text
        elif where == "code":
            wire_code = text
        elif where == "details":
            fields["details"] = {"echo": text}
        elif where == "header":
            fields["header_request_id"] = text
        return envelope(status, wire_code, kwargs["message"], **fields)
    return action
