#!/usr/bin/env python3
"""The two clients the link records compare, and what a check needs around them. Runs on the WSL
host (it reaches the machines' addresses); uses the SDK source of this clone. Records, decides nothing.

Import it from a check:

    from clients import Direct, via, app, job, deploy, scan
    direct = Direct.from_env()                      # FIX_WORK/api_key, the controllers
    web = Website(os.environ["WEB"]); ...
    a = direct.request("GET", "/v3/apps")           # {"status", "headers", "body", "json"}
    b = via(web, "a", "GET", "/v3/apps")            # the same shape, plus "latency_ms"

or from a shell (after `eval "$(cluster.sh env)"`):

    python3 clients.py direct GET /v3/info
    python3 clients.py via LABEL POST /v3/deploy '{"resources": []}'
    python3 clients.py scan [--label L ...] FILE_OR_DIR ...      codes, keys and tokens of the website
    python3 clients.py flows CAPTURE_TEXT                        who connected to whom at the firewall
"""
import base64
import gzip
import http.client
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "../../../../../.."))
sys.path.insert(0, os.path.join(ROOT, "sdk/python/src"))
sys.path.insert(0, HERE)
from website import Website  # noqa: E402,F401


def shape(status, headers, body):
    """One answer of either way: header names lowercased, `json` the parsed body or None."""
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else (body or "")
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    return {"status": status, "headers": {k.lower(): v for k, v in (headers or {}).items()}, "body": text,
            "json": parsed}


class Direct:
    """A direct API client of the cluster with an API key, one TLS connection per request."""

    def __init__(self, key_file, endpoints):
        from nabedra_container_apps._key import ApiKey
        with open(key_file) as file:
            self.key = ApiKey.parse(file.read().strip())
        self.endpoints = list(endpoints)        # "172.31.249.11", tried in order

    @classmethod
    def from_env(cls, key_file=None):
        return cls(key_file or os.path.join(os.environ["FIX_WORK"], "api_key"), os.environ["FIX_CONTROLLERS"].split())

    def request(self, method, path, body=None, headers=None, timeout=30, endpoint=None, key=True):
        """`body`: a JSON value, or text sent as it is. `headers` win over the defaults."""
        payload = None if body is None else (body if isinstance(body, str) else json.dumps(body)).encode()
        send = {"X-NCA-API-Version": "3"}
        if key:
            send["Authorization"] = "Bearer " + self.key.bearer()
        if payload is not None:
            send["Content-Type"] = "application/json"
        send.update(headers or {})
        failure = None
        for host in [endpoint] if endpoint else self.endpoints:
            # A machine that a check has isolated answers nothing: give up connecting to it after 3 s.
            connection = http.client.HTTPSConnection(host, 7400, timeout=min(3, timeout),
                                                     context=self.key.tls_context())
            try:
                connection.connect()
                connection.sock.settimeout(timeout)
            except OSError as error:
                failure = error
                connection.close()
                continue
            try:
                connection.request(method, path, body=payload, headers=send)
                response = connection.getresponse()
                return shape(response.status, dict(response.headers), response.read())
            finally:
                connection.close()
        raise failure

    def json(self, method, path, body=None, **kwargs):
        answer = self.request(method, path, body, **kwargs)
        if answer["status"] >= 300:
            raise RuntimeError(f"{method} {path}: {answer['status']} {answer['body'][:300]}")
        return answer["json"]

    def revision(self):
        return self.json("GET", "/v3/cluster/status")["revision"]

    def events(self, cursor=0):
        """Every committed event after `cursor`, oldest first."""
        out = []
        while True:
            page = self.json("GET", f"/v3/events?cursor={cursor}&limit=1000")
            items = page.get("items") or []
            if not items:
                return out
            out += items
            cursor = items[-1].get("cursor", items[-1].get("id"))


def via(web, label, method, path, body=None, headers=None, left_ms=300000, timeout=60):
    """One request through the link `label` of the website `web`, in the shape of `Direct.request`."""
    result = web.request(label, method, path, body=body, headers=headers, left_ms=left_ms, timeout=timeout)
    if not result["answered"]:
        return {"status": None, "headers": {}, "body": "", "json": None, "answered": False, "id": result["id"]}
    out = shape(result["status"], result.get("headers"), result.get("body"))
    out.update(answered=True, id=result["id"], latency_ms=result["latency_ms"])
    return out


def _image():
    return os.environ["NCA_FIXTURE_IMAGE"]


def app(name, scale=1, domain=None, stamp="1", command=None, **more):
    """An app resource of `POST /v3/deploy`: a small web server on port 8080 that answers "ok STAMP"
    (busybox from the fixture's registry). `more` goes to the SDK's `App`."""
    from nabedra_container_apps import App, Route
    options = dict(image=_image(), port=8080, scale=scale,
                   command=command or ["sh", "-c",
                                       'echo "ok $STAMP" > /tmp/index.html; exec httpd -f -p 8080 -h /tmp'],
                   env={"STAMP": str(stamp)}, routes=[Route(domain, https=False)] if domain else None,
                   reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi", stop_timeout="1s")
    options.update(more)
    return {"kind": "app", "spec": App(name, **options).to_dict()}


def job(name, command, **more):
    from nabedra_container_apps import Job
    options = dict(image=_image(), command=command, reserved_cpu=0.05, reserved_memory="32Mi", max_memory="64Mi")
    options.update(more)
    return {"kind": "job", "spec": Job(name, **options).to_dict()}


def deploy(*resources):
    return {"resources": list(resources)}


def wait_ready(send, deployment_id, timeout=90):
    """Poll `GET /v3/deployments/{id}` with `send(method, path)` (direct.request, or via) until it is
    ready or failed; the last answer."""
    end = time.monotonic() + timeout
    while True:
        answer = send("GET", f"/v3/deployments/{deployment_id}")
        state = (answer["json"] or {}).get("state")
        if state in ("ready", "failed", "superseded") or time.monotonic() > end:
            return answer
        time.sleep(1)


# ── searches ────────────────────────────────────────────────────────────────────────────────────

def secret_forms(web_dirs, labels=None):
    """{name: [bytes, ...]} for every code, key and token the websites hold: as text, and for a key
    also its 32 raw bytes and their hex; for a token also its base64url body."""
    forms = {}
    for directory in web_dirs:
        folder = os.path.join(directory, "secrets")
        for file in sorted(os.listdir(folder)):
            label, kind = file.rsplit(".", 1)
            if labels and label not in labels:
                continue
            text = open(os.path.join(folder, file)).read().strip()
            found = [text.encode()]
            if kind == "key":
                raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
                found += [raw, raw.hex().encode(), base64.b64encode(raw).rstrip(b"=")]
            if kind == "token":
                found.append(text[len("ncal_"):].encode())
            forms[f"{os.path.basename(directory)}/{file}"] = found
    return forms


def files_under(paths):
    for path in paths:
        if os.path.isdir(path):
            for folder, _, names in os.walk(path):
                for name in sorted(names):
                    yield os.path.join(folder, name)
        else:
            yield path


def scan(paths, web_dirs, labels=None, extra=None):
    """How often each secret appears in the plain bytes of each file (gzip is opened). `extra`: more
    {name: text} to search for, such as an admin key. Returns counts only, never a value."""
    forms = secret_forms(web_dirs, labels)
    for name, text in (extra or {}).items():
        forms[name] = [text.encode()]
    result = {"secrets": sorted(forms), "files": {}, "hits": {}}
    for path in files_under(paths):
        opener = gzip.open if path.endswith(".gz") else open
        with opener(path, "rb") as file:
            data = file.read()
        result["files"][path] = len(data)
        for name, found in forms.items():
            count = sum(data.count(form) for form in found)
            if count:
                result["hits"].setdefault(name, {})[path] = count
    return result


# ── the firewall's capture ──────────────────────────────────────────────────────────────────────

PACKET = re.compile(r"^(\d+\.\d+)\s+(\S+)\s+(In|Out|B|P|M)\s+IP\s+(\d+\.\d+\.\d+\.\d+)(?:\.(\d+))?\s+>\s+"
                    r"(\d+\.\d+\.\d+\.\d+)(?:\.(\d+))?:\s*(.*)$")


def flows(lines, inside, platform):
    """From `tcpdump -nn -tt -i any` text of the firewall: each packet is counted once, where it came
    in. `inside`: the cluster's "a.b.c." prefix; `platform`: the addresses the firewall lets out to."""
    syns, accepted, other, times = {}, set(), {}, {}
    for line in lines:
        match = PACKET.match(line.strip())
        if not match or match.group(3) != "In":
            continue
        at, _, _, src, sport, dst, dport, rest = match.groups()
        at = float(at)
        if src.startswith(inside) == dst.startswith(inside):
            continue
        if "Flags [S]" in rest:
            syns.setdefault((src, sport, dst, dport), at)
        elif "Flags [S.]" in rest:
            accepted.add((dst, dport, src, sport))
        elif "Flags [" not in rest:
            key = f"{src} > {dst}:{dport} {rest.split(',')[0][:40]}"
            other[key] = other.get(key, 0) + 1
    out = {"from_inside": {}, "from_outside": {}, "not_tcp": other, "syn_times_to_platform": times}
    for flow, at in sorted(syns.items(), key=lambda item: item[1]):
        src, _, dst, dport = flow
        side = "from_inside" if src.startswith(inside) else "from_outside"
        entry = out[side].setdefault(f"{src} > {dst}:{dport}", {"syn": 0, "accepted": 0})
        entry["syn"] += 1
        entry["accepted"] += flow in accepted
        if side == "from_inside" and dst in platform and dport == "443":
            times.setdefault(src, []).append(at)
    out["inside_to_other_than_platform"] = sorted(
        key for key in out["from_inside"]
        if key.split(" > ")[1].rsplit(":", 1)[0] not in platform or not key.endswith(":443"))
    out["accepted_from_outside"] = sorted(k for k, v in out["from_outside"].items() if v["accepted"])
    return out


def main(argv):
    command = argv[0] if argv else ""
    if command in ("direct", "via"):
        args = argv[1:]
        label = args.pop(0) if command == "via" else None
        method, path = args[:2]
        body = args[2] if len(args) > 2 else None
        if body is not None:
            body = json.loads(body)
        answer = (Direct.from_env().request(method, path, body) if command == "direct"
                  else via(Website(os.environ["WEB"]), label, method, path, body))
        answer.pop("json")
        print(json.dumps(answer, indent=1))
    elif command == "scan":
        args, labels = argv[1:], []
        while args[:1] == ["--label"]:
            labels.append(args[1])
            args = args[2:]
        web = os.path.join(os.environ["FIX_WORK"], "web")
        print(json.dumps(scan(args, [os.path.join(web, n) for n in sorted(os.listdir(web))], labels), indent=1))
    elif command == "flows":
        with open(argv[1]) as file:
            print(json.dumps(flows(file, os.environ["FIX_SUBNET"] + ".", os.environ["FIX_PLATFORM"].split()),
                             indent=1))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
