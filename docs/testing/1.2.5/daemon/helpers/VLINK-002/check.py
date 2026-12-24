#!/usr/bin/env python3
"""VLINK-002 check. It records and prints what it observes; it writes no verdict.

    check.py main OUT       parts (1), (2), (3) and the specification observations (release build)
    check.py probe OUT      parts (4), (5) (build with the added route)
    check.py control OUT    parts (4), (5) (build with the added route that carries out one at a time)

Run by run.sh, after `cluster.sh up`. Definitions of "equal", bounds and steps: EXPECTED.md.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid

HELPERS = os.environ["FIX_HELPERS"]
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HELPERS)
from clients import Website, app, deploy, job, shape, via  # noqa: E402

MODE, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)
WORK = os.environ["FIX_WORK"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
web = Website(os.environ["WEB"])
RESULT = {"mode": MODE, "started": time.strftime("%FT%T%z")}
MIB4 = 4 << 20


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def save():
    with open(os.path.join(OUT, MODE + ".json"), "w") as file:
        json.dump(RESULT, file, indent=1)


def wait_load(tag, limit=8.0, most=1800):
    """RULES.md: before a counted part with a bound in time, the 1-minute load is below 8."""
    begin = time.monotonic()
    before = uptime()
    while float(open("/proc/loadavg").read().split()[0]) >= limit and time.monotonic() - begin < most:
        time.sleep(30)
    seen = {"waited_s": round(time.monotonic() - begin), "uptime_before_wait": before, "uptime_start": uptime()}
    log(tag, "load wait:", json.dumps(seen))
    return seen


class Inside:
    """The direct client of the record: it runs in the client container, on the cluster's network."""

    def __init__(self):
        container = os.environ["FIX_PREFIX"] + "-client"
        subprocess.run(["docker", "exec", container, "mkdir", "-p", "/tmp/vfix"], check=True)
        for source in (os.path.join(HELPERS, "clients.py"), os.path.join(HELPERS, "website.py"),
                       os.path.join(HERE, "relay.py")):
            subprocess.run(["docker", "cp", source, container + ":/tmp/vfix/"], check=True, capture_output=True)
        self.process = subprocess.Popen(
            ["docker", "exec", "-i", "-e", "PYTHONPATH=/sdk/src", "-e", "PYTHONDONTWRITEBYTECODE=1", container,
             "python3", "-u", "/tmp/vfix/relay.py"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        with open(os.path.join(WORK, "api_key")) as file:
            self._line(file.read().strip())
        self._line(json.dumps(os.environ["FIX_CONTROLLERS"].split()))
        hello = json.loads(self.process.stdout.readline())
        assert hello["ready"]
        self.address = hello["address"]

    def _line(self, text):
        self.process.stdin.write(text + "\n")
        self.process.stdin.flush()

    def request(self, method, path, body=None, headers=None, timeout=60):
        self._line(json.dumps({"method": method, "path": path, "body": body, "headers": headers,
                               "timeout": timeout}))
        answer = json.loads(self.process.stdout.readline())
        out = shape(answer["status"], answer["headers"], answer["body"])
        if "error" in answer:
            out["error"] = answer["error"]
        return out


def parsed(answer):
    """The body as compared: NDJSON as a list of objects, JSON as a value, else the text."""
    if "ndjson" in answer["headers"].get("content-type", ""):
        return [json.loads(line) for line in answer["body"].splitlines() if line.strip()]
    return answer["json"] if answer["json"] is not None else answer["body"]


def code_of(answer):
    body = answer.get("json")
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return body["error"].get("code")
    return None


def message_of(answer):
    body = answer.get("json")
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return body["error"].get("message")
    return None


def send(way, method, path, body=None, headers=None, timeout=90):
    if way == "direct":
        headers = dict(headers or {})
        if method not in ("GET", "HEAD"):
            headers.setdefault("Idempotency-Key", "v2-" + uuid.uuid4().hex)
        return inside.request(method, path, body, headers, timeout)
    return via(web, "a", method, path, body, headers, timeout=timeout)


# ── normalisation (EXPECTED.md) ─────────────────────────────────────────────────────────────────

ID_KEYS = {"id", "pod_id", "machine_id", "run_id", "deployment_id", "request_id", "leader_id", "voter_ids",
           "addresses", "revision", "cursor", "next_page_token", "incarnation"}
TIME_KEYS = {"created_at", "updated_at", "started_at", "finished_at", "expires_at", "timestamp", "idle_since",
             "last_seen", "deadline"}
MEASURED_KEYS = {"cpu_usage", "memory_usage", "pending_ms"}
MEASURED_TREES = {"usage", "custom"}
NAMES = ["app", "job", "sec", "acct", "idem", "none", "bad"]


def mask(value, tag):
    if value is None:
        return None
    if isinstance(value, list):
        return [mask(v, tag) for v in value]
    if isinstance(value, dict):
        return {k: mask(v, tag) for k, v in value.items()}
    if isinstance(value, str) and value.startswith("<") and value.endswith(">"):
        return value
    return tag


def collect_ids(value, out, key=None):
    if isinstance(value, dict):
        for k, v in value.items():
            collect_ids(v, out, k)
    elif isinstance(value, list):
        for v in value:
            collect_ids(v, out, key)
    elif key in ID_KEYS and isinstance(value, str) and len(value) >= 8:
        out.add(value)


def text_norm(text, prefix, ids):
    if prefix:
        for name in NAMES:
            text = text.replace(prefix + name, "<" + name + ">")
    text = re.sub(r"req_[0-9a-f]{32}", "<ID>", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", "<TIME>", text)
    for one in sorted(ids, key=len, reverse=True):
        text = text.replace(one, "<ID>")
    return text


def normalise(value, prefix, ids, path, key=None, masked_ids=True, in_resources=False):
    if key in MEASURED_TREES or key in MEASURED_KEYS:
        return mask(value, "<MEASURED>")
    if isinstance(value, dict):
        return {text_norm(k, prefix, ()): normalise(v, prefix, ids, path, k, masked_ids,
                                                    in_resources or k == "resources")
                for k, v in value.items()}
    if isinstance(value, list):
        return [normalise(v, prefix, ids, path, key, masked_ids, in_resources) for v in value]
    if in_resources and key == "disk":
        return mask(value, "<MEASURED>")
    if isinstance(value, str):
        value = text_norm(value, prefix, ())
    if key in TIME_KEYS:
        return mask(value, "<TIME>")
    if masked_ids and key in ID_KEYS:
        return mask(value, "<ID>")
    # The resource version of an app or a job is the cluster revision that wrote it.
    if masked_ids and key == "version" and re.fullmatch(r"/v3/(apps|jobs)/[^/?]+", path):
        return mask(value, "<ID>")
    if key == "request_id":
        return mask(value, "<ID>")
    return text_norm(value, None, ids) if isinstance(value, str) else value


HEADER_MASKS = {"x-request-id": "<ID>", "date": "<TIME>", "content-length": "<LEN>", "x-nca-event-cursor": "<ID>",
                "etag": "<ID>"}


def headers_norm(headers, prefix):
    return {k: HEADER_MASKS.get(k, text_norm(v, prefix, ())) for k, v in headers.items()}


def diff(a, b, at="$"):
    if type(a) is not type(b):
        return [(at, a, b)]
    if isinstance(a, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                out.append((at + "." + k, a.get(k, "<absent>"), b.get(k, "<absent>")))
            else:
                out += diff(a[k], b[k], at + "." + k)
        return out
    if isinstance(a, list):
        if len(a) != len(b):
            return [(at + "[len]", len(a), len(b))]
        return [d for i, (x, y) in enumerate(zip(a, b)) for d in diff(x, y, f"{at}[{i}]")]
    return [] if a == b else [(at, a, b)]


# ── (1) one list of requests, direct and through the link ───────────────────────────────────────

class Pass:
    def __init__(self, way, prefix):
        self.way, self.prefix = way, prefix
        self.name = {n: prefix + n for n in NAMES}
        self.steps, self.polls, self.timeouts = [], [], []

    def call(self, method, path, body=None, headers=None):
        return send(self.way, method, path, body, headers)

    def step(self, tag, method, path, body=None, headers=None):
        answer = self.call(method, path, body, headers)
        record = {"tag": tag, "method": method, "path": path, "status": answer["status"], "code": code_of(answer),
                  "headers": answer["headers"], "body": parsed(answer)}
        self.steps.append(record)
        log(self.way, len(self.steps), tag, method, path, "->", record["status"], record["code"] or "")
        return answer

    def until(self, tag, path, pred, most=150):
        end = time.monotonic() + most
        while True:
            answer = self.call("GET", path)
            self.polls.append([tag, path, answer["status"], code_of(answer)])
            if pred(answer):
                return answer
            if time.monotonic() > end:
                self.timeouts.append({"tag": tag, "path": path, "status": answer["status"],
                                      "body": answer["body"][:2000]})
                log(self.way, "TIMEOUT waiting for", tag, answer["body"][:400])
                return answer
            time.sleep(1)


def j(answer):
    return answer["json"] if isinstance(answer["json"], dict) else {}


def items(answer):
    return j(answer).get("items") or []


def run_pass(way, prefix):
    p = Pass(way, prefix)
    n = p.name
    a = "/v3/apps/" + n["app"]
    command = ["sh", "-c", 'echo "started $STAMP"; echo second; echo third; echo "ok $STAMP" > /tmp/index.html; '
                           'exec httpd -f -p 8080 -h /tmp']

    def settled(x):
        s = j(x)
        return s.get("state") == "ready" and s.get("ready_pods") == 1 and s.get("running_pods") == 1 \
            and s.get("pending_pods") == 0

    def one_new_pod(old):
        return lambda x: len(items(x)) == 1 and items(x)[0]["ready"] and items(x)[0]["id"] != old

    def pod_id():
        found = items(p.call("GET", a + "/pods"))
        return found[0]["id"] if found else None

    def deployment_done(x):
        return j(x).get("state") in ("ready", "failed", "superseded")

    d1 = p.step("deploy app", "POST", "/v3/deploy", deploy(app(n["app"], stamp="1", command=command)))
    dep = "/v3/deployments/" + str(j(d1).get("id"))
    p.until("first deployment ready", dep, deployment_done)
    p.step("deployment status", "GET", dep)
    p.step("app status", "GET", a + "/status")
    p.step("app", "GET", a)
    p.until("a usage sample", a + "/metrics", lambda x: j(x).get("cpu_usage") is not None)
    p.until("the pod's sample", a + "/pods", lambda x: bool(items(x)) and items(x)[0].get("cpu_usage") is not None)
    p.step("pods", "GET", a + "/pods")
    p.step("logs", "GET", a + "/logs")
    p.step("metrics", "GET", a + "/metrics")

    p.step("stop", "POST", a + ":stop", {})
    p.until("stopped", a + "/status", lambda x: j(x).get("stopped") is True and j(x).get("running_pods") == 0)
    p.until("no pod", a + "/pods", lambda x: x["status"] == 200 and not items(x))
    p.step("status stopped", "GET", a + "/status")
    p.step("pods stopped", "GET", a + "/pods")

    p.step("start", "POST", a + ":start", {})
    p.until("started", a + "/status", settled)
    p.until("one pod", a + "/pods", one_new_pod(None))
    p.step("status started", "GET", a + "/status")

    old = pod_id()
    p.step("restart", "POST", a + ":restart", {})
    p.until("a new pod", a + "/pods", one_new_pod(old))
    p.until("restarted", a + "/status", settled)
    p.step("status restarted", "GET", a + "/status")

    old = pod_id()
    d2 = p.step("deploy new version", "POST", "/v3/deploy", deploy(app(n["app"], stamp="2", command=command)))
    dep = "/v3/deployments/" + str(j(d2).get("id"))
    p.until("second deployment ready", dep, deployment_done)
    p.until("a new pod", a + "/pods", one_new_pod(old))
    p.until("settled", a + "/status", settled)
    p.step("deployment status v2", "GET", dep)
    p.step("status v2", "GET", a + "/status")
    p.step("app v2", "GET", a)
    history = p.step("history", "GET", a + "/history")

    old = pod_id()
    first = min([r["id"] for r in items(history)] or [0])
    p.step("rollback", "POST", a + ":rollback", {"revision": first})
    p.until("a new pod", a + "/pods", one_new_pod(old))
    p.until("rolled back", a + "/status", settled)
    p.step("status rolled back", "GET", a + "/status")
    p.step("app rolled back", "GET", a)

    p.step("delete", "DELETE", a)
    p.until("gone", a, lambda x: x["status"] == 404)
    p.step("app after delete", "GET", a)

    p.step("deploy job", "POST", "/v3/deploy", deploy(job(n["job"], ["sh", "-c", "echo run-done"])))
    run = p.step("run job", "POST", "/v3/jobs/%s/runs" % n["job"])
    p.run_id = str(j(run).get("id"))
    r = "/v3/runs/" + p.run_id
    p.until("run finished", r, lambda x: j(x).get("state") in ("succeeded", "failed", "cancelled", "skipped"))
    time.sleep(5)
    p.step("run read", "GET", r)
    p.step("runs list", "GET", "/v3/runs?job_id=" + n["job"])
    p.step("run logs", "GET", r + "/logs?attempt=1")

    p.step("set secret", "PUT", "/v3/secrets/" + n["sec"], {"value": "vlink002-value"})
    p.step("list secrets", "GET", "/v3/secrets")
    quota = "/v3/quotas/account/" + n["acct"]
    p.step("set quota", "PUT", quota, {"cpu_milli": 2000, "memory_bytes": 1 << 30, "pods": 5})
    p.step("read quota", "GET", quota)

    p.until("nothing placed", "/v3/machines",
            lambda x: bool(items(x)) and all(m["resources"]["allocated"]["cpu"] == 0 for m in items(x)))
    p.step("list machines", "GET", "/v3/machines")

    p.step("invalid declaration", "POST", "/v3/deploy",
           deploy({"kind": "app", "spec": {"id": n["bad"], "image": IMAGE, "scale": {"min": 3, "max": 1}}}))
    p.step("unknown app", "GET", "/v3/apps/" + n["none"])

    key = {"Idempotency-Key": "vk-" + prefix + "-" + uuid.uuid4().hex}
    p.step("keyed deploy", "POST", "/v3/deploy", deploy(job(n["idem"], ["sh", "-c", "echo a"])), headers=key)
    p.step("same key, another body", "POST", "/v3/deploy", deploy(job(n["idem"], ["sh", "-c", "echo b"])),
           headers=key)
    return p


def cleanup(p):
    """Between the passes and at the end, with the direct client; not compared."""
    out = []
    for path in ("/v3/jobs/" + p.name["idem"], "/v3/jobs/" + p.name["job"], "/v3/secrets/" + p.name["sec"],
                 "/v3/quotas/account/" + p.name["acct"]):
        answer = send("direct", "DELETE", path)
        out.append([path, answer["status"], code_of(answer)])
    RESULT.setdefault("cleanup", []).extend(out)
    log("cleanup", p.way, json.dumps(out))


def compare_passes(d, l):
    rows = []
    for i, (x, y) in enumerate(zip(d.steps, l.steps)):
        ids_x, ids_y = set(), set()
        collect_ids(x["body"], ids_x)
        collect_ids(y["body"], ids_y)
        for earlier in d.steps[:i]:
            collect_ids(earlier["body"], ids_x)
        for earlier in l.steps[:i]:
            collect_ids(earlier["body"], ids_y)
        bare = x["path"].split("?")[0].replace(d.prefix + "app", "APP").replace(d.prefix + "job", "JOB")
        bare = bare.replace("APP", "x").replace("JOB", "x")
        body = diff(normalise(x["body"], d.prefix, ids_x, bare), normalise(y["body"], l.prefix, ids_y, bare))
        head = diff(headers_norm(x["headers"], d.prefix), headers_norm(y["headers"], l.prefix))
        rows.append({"n": i + 1, "tag": x["tag"], "direct": [x["status"], x["code"]], "link": [y["status"], y["code"]],
                     "body_differences": body, "header_differences": head})
    return rows


def part1():
    log("(1) direct pass")
    direct = run_pass("direct", "vd")
    cleanup(direct)
    log("(1) link pass")
    link = run_pass("link", "vl")
    rows = compare_passes(direct, link)
    seq_d = [(s["status"], s["code"]) for s in direct.steps]
    seq_l = [(s["status"], s["code"]) for s in link.steps]
    headers = sorted({(d[0], d[1] == "<absent>", d[2] == "<absent>") for r in rows for d in r["header_differences"]})
    RESULT["part1"] = {
        "steps": len(direct.steps), "steps_link": len(link.steps), "same_status_and_code_sequence": seq_d == seq_l,
        "steps_with_body_differences": [r["n"] for r in rows if r["body_differences"]],
        "header_names_that_differ": headers, "rows": rows,
        "direct": {"steps": direct.steps, "polls": direct.polls, "timeouts": direct.timeouts},
        "link": {"steps": link.steps, "polls": link.polls, "timeouts": link.timeouts},
    }
    for r in rows:
        if r["direct"] != r["link"] or r["body_differences"]:
            log("(1) DIFF step", r["n"], r["tag"], "direct", r["direct"], "link", r["link"],
                json.dumps(r["body_differences"])[:900])
    log("(1) steps", len(direct.steps), "same status/code sequence:", seq_d == seq_l, "steps with body differences:",
        len(RESULT["part1"]["steps_with_body_differences"]), "header names differing:", headers,
        "poll timeouts:", len(direct.timeouts), len(link.timeouts))
    save()
    return link


# ── (2) follow a log by tail ────────────────────────────────────────────────────────────────────

TICK = ('sleep 45; read u _ </proc/uptime; s=${u%.*}${u#*.}; i=0; while [ $i -lt 600 ]; do i=$((i+1)); '
        'echo "line $i"; read u _ </proc/uptime; t=${u%.*}${u#*.}; d=$((s+i*10-t)); '
        '[ $d -gt 0 ] && usleep ${d}0000; done; exec sleep 100000')


def declare_and_wait(resource, what):
    answer = send("direct", "POST", "/v3/deploy", deploy(resource))
    assert answer["status"] == 200, answer["body"]
    path = "/v3/deployments/" + answer["json"]["id"]
    end = time.monotonic() + 180
    while True:
        status = send("direct", "GET", path)
        if (status["json"] or {}).get("state") == "ready":
            log(what, "deployment ready")
            return answer["json"]["id"]
        assert time.monotonic() < end, status["body"]
        time.sleep(1)


def part2():
    seen = {"load": wait_load("(2)")}
    declare_and_wait(app("vtick", command=["sh", "-c", TICK], port=None, health=None), "vtick")
    had, ordered, reads, queued = set(), [], [], []
    start = time.monotonic()
    k = done = 0
    complete_at = None
    while True:
        due = start + 2 * k
        time.sleep(max(0.0, due - time.monotonic()))
        queued.append((web.queue("a", "GET", "/v3/apps/vtick/logs?tail=100"), round(time.monotonic() - start, 3)))
        k += 1
        last = k >= 90 or (complete_at is not None and k >= complete_at + 3)
        while done < len(queued):
            rid, at = queued[done]
            r = web.wait(rid, 30) if last else web.result(rid)
            if not r["answered"]:
                if not last:
                    break
                reads.append({"read": done + 1, "at_s": at, "answered": False})
                done += 1
                continue
            lines = [json.loads(x) for x in r["body"].splitlines() if x.strip()] if r["status"] == 200 else []
            keys = [(e["timestamp"], e["pod_id"], e["stream"], e["message"]) for e in lines]
            new = [(key, e) for key, e in zip(keys, lines) if key not in had]
            reads.append({"read": done + 1, "at_s": at, "status": r["status"], "latency_ms": r["latency_ms"],
                          "lines": len(lines), "first": lines[0]["message"] if lines else None,
                          "last": lines[-1]["message"] if lines else None, "new": len(new),
                          "already_had": len(lines) - len(new)})
            for key, e in new:
                had.add(key)
                ordered.append(e["message"])
            done += 1
            if complete_at is None and "line 600" in ordered:
                complete_at = k
        if last:
            break
    want = ["line %d" % i for i in range(1, 601)]
    full = send("direct", "GET", "/v3/apps/vtick/logs?tail=2000")
    entries = [e for e in parsed(full) if e["message"].startswith("line ")]
    stamps = [e["timestamp"] for e in entries]
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    at = [r["at_s"] for r in reads]
    seen.update({
        "uptime_end": uptime(), "reads": len(reads), "unanswered": sum(1 for r in reads if not r.get("status")),
        "statuses": sorted({str(r.get("status")) for r in reads}),
        "read_spacing_s": [round(min(b - a for a, b in zip(at, at[1:])), 3),
                           round(max(b - a for a, b in zip(at, at[1:])), 3)],
        "latency_ms_max": max(r.get("latency_ms", 0) for r in reads),
        "reads_before_first_line": sum(1 for r in reads if r.get("lines") == 0),
        "max_lines_in_a_read": max(r.get("lines", 0) for r in reads),
        "kept": len(ordered), "exactly_1_to_600_in_order": ordered == want,
        "missing": [m for m in want if m not in set(ordered)][:20],
        "missing_count": len([m for m in want if m not in set(ordered)]),
        "kept_more_than_once": len(ordered) - len(set(ordered)),
        "out_of_order_neighbours": sum(1 for a, b in zip(ordered, ordered[1:])
                                       if int(b.split()[1]) <= int(a.split()[1])),
        "direct_lines": len(entries), "direct_exactly_1_to_600": [e["message"] for e in entries] == want,
        "app_first_to_last_line_ms": stamps[-1] - stamps[0] if stamps else None,
        "app_line_gap_ms_mean_min_max": [round(sum(gaps) / len(gaps), 2), min(gaps), max(gaps)] if gaps else None,
        "per_read": reads,
    })
    RESULT["part2"] = seen
    log("(2)", json.dumps({k: v for k, v in seen.items() if k != "per_read"}))
    save()


# ── (3) follow refused, more than 4 MiB ─────────────────────────────────────────────────────────

def brief(answer):
    out = {"status": answer["status"], "code": code_of(answer), "message": message_of(answer),
           "content_type": answer["headers"].get("content-type"), "bytes": len(answer["body"].encode()),
           "sha256": hashlib.sha256(answer["body"].encode()).hexdigest()}
    if "latency_ms" in answer:
        out["latency_ms"] = answer["latency_ms"]
    return out


BIG = ('P=$(head -c 1000 /dev/zero | tr "\\0" x); i=0; while [ $i -lt 6000 ]; do i=$((i+1)); '
       'echo "$i $P"; done; exec sleep 100000')


def part3(link):
    seen = {"uptime_start": uptime()}
    dep = declare_and_wait(app("vbig", command=["sh", "-c", BIG], port=None, health=None), "vbig")
    logs = "/v3/apps/vbig/logs"
    end = time.monotonic() + 180
    while True:
        direct = send("direct", "GET", logs + "?tail=100000")
        if direct["body"].count("\n") >= 6000 or time.monotonic() > end:
            break
        time.sleep(3)
    seen["direct_tail_100000"] = dict(brief(direct), lines=direct["body"].count("\n"))
    seen["follow"] = {
        "logs follow=true": brief(send("link", "GET", logs + "?follow=true")),
        "events follow=true": brief(send("link", "GET", "/v3/events?follow=true")),
        "run logs follow=true": brief(send("link", "GET", "/v3/runs/%s/logs?follow=true" % link.run_id)),
        "logs follow=false": brief(send("link", "GET", logs + "?tail=1&follow=false")),
    }
    seen["after_follow"] = brief(send("link", "GET", "/v3/info"))
    seen["link_tail_100000"] = brief(send("link", "GET", logs + "?tail=100000"))
    seen["next_info"] = brief(send("link", "GET", "/v3/info"))
    a, b = send("direct", "GET", logs + "?tail=10"), send("link", "GET", logs + "?tail=10")
    seen["next_tail_10"] = {"direct": brief(a), "link": brief(b), "same_body": a["body"] == b["body"]}
    a, b = send("direct", "GET", logs + "?tail=3400"), send("link", "GET", logs + "?tail=3400")
    seen["under_limit_tail_3400"] = {"direct": brief(a), "link": brief(b), "same_body": a["body"] == b["body"]}
    seen["limit_bytes"] = MIB4
    seen["uptime_end"] = uptime()
    RESULT["part3"] = seen
    log("(3)", json.dumps(seen))
    save()
    return dep


# ── specification: every route, the same answer; events by cursor ───────────────────────────────

def sweep(link, big_deployment):
    n = link.name
    machine = items(send("direct", "GET", "/v3/machines"))[0]["id"]
    a, m, r = "/v3/apps/vbig", "/v3/machines/" + machine, "/v3/runs/" + link.run_id
    paths = [
        "/v3/info", "/v3/cluster/status", "/v3/cluster/resources", "/v3/cluster/metrics",
        "/v3/deployments/" + big_deployment, "/v3/events?cursor=0&limit=50", "/v3/apps", a, a + "/status",
        a + "/pods", a + "/history", a + "/logs?tail=3", a + "/metrics", a + "/sources", "/v3/machines", m,
        m + "/metrics", m + "/pods", m + "/drain", "/v3/volumes", "/v3/volumes/nothing", "/v3/secrets",
        "/v3/secrets/" + n["sec"], "/v3/certificates", "/v3/certificates/000000000000",
        "/v3/quotas", "/v3/quotas/account/" + n["acct"], "/v3/links", "/v3/tokens", "/v3/jobs",
        "/v3/jobs/" + n["job"], "/v3/runs", r, r + "/logs", "/v3/webhooks", "/v3/webhooks/nothing",
        "/v3/webhooks/nothing/deliveries", "/v3/machine-scale", "/v3/usage-webhook", "/v3/update", "/v3/nothing",
    ]
    rows = []
    for path in paths:
        x, y = send("direct", "GET", path), send("link", "GET", path)
        # The same objects: identifiers must be equal. Only times, measured values and request IDs are masked.
        bare = path.split("?")[0]
        body = diff(normalise(parsed(x), None, (), bare, masked_ids=False),
                    normalise(parsed(y), None, (), bare, masked_ids=False))
        head = diff(headers_norm(x["headers"], None), headers_norm(y["headers"], None))
        rows.append({"path": path, "direct": [x["status"], code_of(x)], "link": [y["status"], code_of(y)],
                     "body_differences": body, "header_differences": head,
                     "header_names_direct": sorted(x["headers"]), "header_names_link": sorted(y["headers"])})
    RESULT["sweep"] = rows
    bad = [(r["path"], r["direct"], r["link"], r["body_differences"][:4]) for r in rows
           if r["direct"] != r["link"] or r["body_differences"]]
    log("sweep:", len(rows), "GET paths; with another status or body:", len(bad), json.dumps(bad)[:1500])
    log("sweep header names that differ:",
        sorted({(d[0], d[1] == "<absent>", d[2] == "<absent>") for r in rows for d in r["header_differences"]}))
    save()


def events_by_cursor():
    cursor, through, pages = 0, [], 0
    while pages < 200:
        answer = send("link", "GET", "/v3/events?cursor=%s&limit=50" % cursor)
        page = items(answer)
        if answer["status"] != 200 or not page:
            break
        through += page
        pages += 1
        cursor = page[-1].get("cursor", page[-1].get("id"))
        if len(page) < 50:
            break
    direct, cursor = [], 0
    while len(direct) < len(through):
        page = items(send("direct", "GET", "/v3/events?cursor=%s&limit=50" % cursor))
        if not page:
            break
        direct += page
        cursor = page[-1].get("cursor", page[-1].get("id"))
    ids = [e.get("cursor", e.get("id")) for e in through]
    RESULT["events"] = {"pages": pages, "events_through_link": len(through),
                        "equal_to_direct_read": direct[:len(through)] == through,
                        "strictly_increasing_cursors": all(a < b for a, b in zip(ids, ids[1:]))}
    log("events by cursor:", json.dumps(RESULT["events"]))
    save()


# ── (4), (5) the added route ────────────────────────────────────────────────────────────────────

def twenty():
    paths = ["/v3/info", "/v3/cluster/status", "/v3/cluster/resources", "/v3/cluster/metrics", "/v3/apps",
             "/v3/machines", "/v3/secrets", "/v3/jobs", "/v3/runs", "/v3/quotas", "/v3/events?limit=10",
             "/v3/volumes", "/v3/webhooks", "/v3/certificates", "/v3/links", "/v3/tokens"]
    out = [{"method": "GET", "path": "/v3/link-probe"}]          # first: a sequential build does it first
    out += [{"method": "GET", "path": path} for path in paths]
    out += [{"method": "PUT", "path": "/v3/secrets/vp-one", "body": {"value": "vlink002-value"}},
            {"method": "PUT", "path": "/v3/secrets/vp-two", "body": {"value": "vlink002-value"}},
            {"method": "PUT", "path": "/v3/quotas/account/vp", "body": {"pods": 5}}]
    return out


def parts45():
    begin = time.monotonic()
    direct = send("direct", "GET", "/v3/link-probe")
    RESULT["precondition_direct_probe"] = {"status": direct["status"], "body": direct["body"],
                                           "seconds": round(time.monotonic() - begin, 2)}
    log("direct probe", json.dumps(RESULT["precondition_direct_probe"]))
    start = uptime()
    r = web.request("a", "GET", "/v3/link-probe", timeout=120)
    RESULT["part4"] = {"uptime_start": start, "uptime_end": uptime(), "answered": r["answered"],
                       "status": r.get("status"), "body": r.get("body"), "latency_ms": r.get("latency_ms")}
    log("(4)", json.dumps(RESULT["part4"]))
    save()

    seen = {"load": wait_load("(5)")}
    requests = twenty()
    mark = web.mark()
    ids = web.queue_many("a", requests)
    results = []
    for rid, request in zip(ids, requests):
        r = web.wait(rid, 120)
        results.append({"method": request["method"], "path": request["path"], "answered": r["answered"],
                        "status": r.get("status"), "latency_ms": r.get("latency_ms"), "given": r.get("given"),
                        "probe_body": r.get("body") if request["path"] == "/v3/link-probe" else None})
    calls = web.calls(since=max(0, mark["seq"] - 10))
    carried = [{"seq": c["seq"], "requests": len([i for i in c["sent"]["requests"] if i in ids])}
               for c in calls if isinstance(c.get("sent"), dict) and set(c["sent"].get("requests") or []) & set(ids)]
    others = [r for r in results if r["path"] != "/v3/link-probe"]
    probe = results[0]
    seen.update({
        "uptime_end": uptime(), "requests": len(results), "answers_that_carried_them": carried,
        "others": len(others),
        "others_answered_within_5s": sum(1 for r in others if r["answered"] and r["latency_ms"] <= 5000),
        "others_answered_2xx": sum(1 for r in others if r["answered"] and 200 <= r["status"] < 300),
        "others_latency_ms_min_max": [min(r["latency_ms"] for r in others if r["answered"]),
                                      max(r["latency_ms"] for r in others if r["answered"])]
        if any(r["answered"] for r in others) else None,
        "probe": probe, "results": results,
    })
    RESULT["part5"] = seen
    log("(5)", json.dumps({k: v for k, v in seen.items() if k != "results"}))
    for r in results:
        log("   ", r["method"], r["path"], r["status"], r["latency_ms"], "ms")
    save()


inside = Inside()
RESULT["direct_client_address"] = inside.address
info = send("direct", "GET", "/v3/info")
links = send("direct", "GET", "/v3/links")
RESULT["start"] = {"uptime": uptime(), "info": info["json"], "links": links["json"],
                   "website_sha256": hashlib.sha256(open(os.path.join(HELPERS, "website.py"), "rb").read()).hexdigest()}
log("direct client in the cluster network at", inside.address, "| links:", links["body"])
if MODE == "main":
    link_pass = part1()
    part2()
    big = part3(link_pass)
    sweep(link_pass, big)
    events_by_cursor()
    cleanup(link_pass)
else:
    parts45()
RESULT["end"] = {"uptime": uptime(), "links": send("direct", "GET", "/v3/links")["json"],
                 "violations": web.state()["violations"]}
log("end", json.dumps(RESULT["end"]))
save()
