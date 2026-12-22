#!/usr/bin/env python3
"""VLINK-003: a link can do only what the owner allowed. Runs on the WSL host against a cluster of
the shared fixture (see run.sh and EXPECTED.md). It records, then counts what EXPECTED.md says.

  check.py full      (1) to (4)
  check.py control   (3) only, for the control build

Needs `eval "$(cluster.sh env)"` and OUT, the directory for results (no secret is written there).
"""
import base64
import csv
import http.client
import json
import os
import re
import subprocess
import sys
import time
import uuid

sys.path.insert(0, os.environ["FIX_HELPERS"])
from clients import Direct, Website, app, deploy, job  # noqa: E402

WORK, OUT, HELPERS = os.environ["FIX_WORK"], os.environ["OUT"], os.environ["FIX_HELPERS"]
PREFIX = os.environ["FIX_PREFIX"]
ROOT = os.path.normpath(os.path.join(HELPERS, "../../../../../.."))
SCOPES = ["admin", "read", "infrastructure", "billing", "deploy"]
LETTER = {"A": "admin", "R": "read", "I": "infrastructure", "B": "billing", "D": "deploy"}
DEPLOY_WORKLOADS = "app/web,job/report"
SECRET_TEXT = re.compile(r"(nca_v1\.[A-Za-z0-9_.\-=]+|ncaj_[A-Za-z0-9_\-=]+|nca_tok_[A-Za-z0-9_\-]+|ncal_[A-Za-z0-9_\-]+)")

web = Website(os.environ["WEB"])
admin = Direct.from_env()
W = {}
RESULTS = []
LOG = open(os.path.join(OUT, "check.log"), "a")


def say(*parts):
    line = SECRET_TEXT.sub("<redacted>", " ".join(str(p) for p in parts))
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def cluster(*args, check=True):
    done = subprocess.run(["bash", f"{HELPERS}/cluster.sh", *args], capture_output=True, text=True, timeout=600)
    if check and done.returncode != 0:
        raise RuntimeError(f"cluster.sh {' '.join(args)}: {done.returncode}\n{done.stdout}\n{done.stderr}")
    return done


def save(name, value):
    with open(os.path.join(OUT, name), "w") as file:
        text = value if isinstance(value, str) else json.dumps(value, indent=1)
        file.write(SECRET_TEXT.sub("<redacted>", text))


# ── talking to the cluster ──────────────────────────────────────────────────────────────────────

def code_of(answer):
    body = answer.get("json")
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return body["error"].get("code")
    return None


def message_of(answer):
    body = answer.get("json")
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return SECRET_TEXT.sub("<redacted>", str(body["error"].get("message")))[:200]
    return None


def direct(scope, method, path, body=None, headers=None):
    send = dict(headers or {})
    if method not in ("GET", "HEAD"):
        send.setdefault("Idempotency-Key", str(uuid.uuid4()))
    return W["keys"][scope].request(method, path, body, send, timeout=60)


def link(scope, method, path, body=None, headers=None):
    result = web.request(scope, method, path, body=body, headers=headers, timeout=90)
    if not result["answered"]:
        return {"status": None, "json": None, "body": "", "request": result["id"]}
    try:
        parsed = json.loads(result.get("body") or "")
    except ValueError:
        parsed = None
    return {"status": result["status"], "json": parsed, "body": result.get("body"), "request": result["id"],
            "headers": result.get("headers")}


def adm(method, path, body=None, expect=300):
    """A request of the harness itself, with the cluster's admin key."""
    headers = {"Idempotency-Key": str(uuid.uuid4())} if method != "GET" else None
    answer = admin.request(method, path, body, headers, timeout=60)
    if answer["status"] >= expect:
        raise RuntimeError(f"harness: {method} {path}: {answer['status']} {answer['body'][:300]}")
    return answer["json"]


def stream_status(scope, path):
    """The status line of a stream asked with the API key, then the connection is closed."""
    client = W["keys"][scope]
    connection = http.client.HTTPSConnection(client.endpoints[0], 7400, timeout=20,
                                             context=client.key.tls_context())
    try:
        connection.request("GET", path, headers={"X-NCA-API-Version": "3",
                                                 "Authorization": "Bearer " + client.key.bearer()})
        return {"status": connection.getresponse().status, "json": None, "body": ""}
    finally:
        connection.close()


class Marks:
    cursor = 0

    def take(self):
        items = admin.events(self.cursor)
        if items:
            self.cursor = items[-1]["cursor"]
        return {"revision": admin.revision(), "cursor": self.cursor}, items


marks = Marks()


def measured(call):
    """`call()` between two marks: the answer, and what moved."""
    before, _ = marks.take()
    answer = call()
    after, items = marks.take()
    return answer, {"revision": [before["revision"], after["revision"]], "cursor": [before["cursor"], after["cursor"]],
                    "unchanged": before == after, "events": [e["type"] for e in items]}


def quiet_cluster(still=60, limit=600):
    start = time.monotonic()
    last, _ = marks.take()
    since = time.monotonic()
    while time.monotonic() - since < still:
        if time.monotonic() - start > limit:
            say("the cluster did not stand still within", limit, "s; going on")
            return False
        time.sleep(5)
        now, items = marks.take()
        if now != last:
            say("still moving:", last, "->", now, [e["type"] for e in items])
            last, since = now, time.monotonic()
    say("still for", still, "s at", last)
    return True


def until(what, probe, timeout=180):
    end = time.monotonic() + timeout
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() > end:
            raise RuntimeError("harness: waited in vain for " + what)
        time.sleep(1)


# ── the objects the requests act on ─────────────────────────────────────────────────────────────

def ship(*resources):
    answer = adm("POST", "/v3/deploy", deploy(*resources))
    return answer


def ready(deployment):
    def probe():
        state = adm("GET", f"/v3/deployments/{deployment}")["state"]
        if state == "failed":
            raise RuntimeError(f"harness: deployment {deployment} failed")
        return state == "ready"
    until(f"deployment {deployment}", probe)


def web_app(stamp, **more):
    return app("web", scale=1, domain="web.test", stamp=stamp, **more)


def small(name, stamp="1", **more):
    return app(name, scale=1, stamp=stamp, **more)


def unfinished(job_id):
    items = adm("GET", f"/v3/runs?job_id={job_id}")["items"]
    return [r for r in items if r.get("state") in ("pending", "running", "unknown")]


def run_of(job_id):
    """An unfinished run of the job: the one there is, or a new one."""
    open_runs = unfinished(job_id)
    if open_runs:
        return open_runs[0]["id"]
    adm("POST", f"/v3/jobs/{job_id}/runs")
    return until(f"a run of {job_id}", lambda: unfinished(job_id))[0]["id"]


def no_run_of(job_id):
    until(f"no run of {job_id}", lambda: not unfinished(job_id), 300)


def run_to_cancel():
    """An unfinished run of `long` that no earlier request has tried to cancel."""
    used = W.setdefault("cancel_used", set())
    until("the cancelled run of long to end", lambda: not [r for r in unfinished("long") if r["id"] in used], 300)
    found = run_of("long")
    if W.get("phase") == 3:
        used.add(found)
    return found


def certificate(domain):
    """Leaf, intermediate and key of a private CA, as the body of POST /v3/certificates."""
    folder = os.path.join(WORK, "certs", domain)
    os.makedirs(folder, mode=0o700, exist_ok=True)

    def ssl(*args):
        subprocess.run(["openssl", *args], cwd=folder, check=True, capture_output=True)

    def key_and_request(stem, name):
        ssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
            "-keyout", f"{stem}.key", "-out", f"{stem}.csr", "-subj", f"/CN={name}")

    with open(os.path.join(folder, "ca.ext"), "w") as file:
        file.write("basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n")
    with open(os.path.join(folder, "leaf.ext"), "w") as file:
        file.write(f"basicConstraints=CA:FALSE\nsubjectAltName=DNS:{domain}\nextendedKeyUsage=serverAuth\n")
    ssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "3",
        "-keyout", "root.key", "-out", "root.crt", "-subj", f"/CN=root of {domain}")
    key_and_request("mid", f"intermediate of {domain}")
    ssl("x509", "-req", "-in", "mid.csr", "-CA", "root.crt", "-CAkey", "root.key", "-CAcreateserial",
        "-days", "3", "-extfile", "ca.ext", "-out", "mid.crt")
    key_and_request("leaf", domain)
    ssl("x509", "-req", "-in", "leaf.csr", "-CA", "mid.crt", "-CAkey", "mid.key", "-CAcreateserial",
        "-days", "2", "-extfile", "leaf.ext", "-out", "leaf.crt")
    with open(os.path.join(folder, "leaf.crt"), "rb") as a, open(os.path.join(folder, "mid.crt"), "rb") as b:
        chain = a.read() + b.read()
    with open(os.path.join(folder, "leaf.key"), "rb") as file:
        key = file.read()
    return {"files": [base64.b64encode(chain).decode(), base64.b64encode(key).decode()]}


def upload(domain):
    return adm("POST", "/v3/certificates", certificate(domain))["id"]


def new_api_key(scope, workloads=None, confirm=True, label=None):
    body = {"scope": scope}
    if workloads:
        body["workloads"] = workloads
    idem = str(uuid.uuid4())
    answer = admin.request("POST", "/v3/tokens", body, {"Idempotency-Key": idem}, timeout=60)
    if answer["status"] != 201:
        raise RuntimeError(f"harness: token {scope}: {answer['status']} {answer['body'][:200]}")
    token = answer["json"]
    if confirm:
        adm("POST", f"/v3/tokens/{token['id']}:confirm", {})
    return token, idem, body


def machines():
    return adm("GET", "/v3/machines")["items"]


def worker():
    found = [m for m in machines() if m["role"] == "worker" and m.get("state") != "leaving"]
    return found[-1] if found else None


def controller_id():
    return sorted(m["id"] for m in machines() if m["role"] == "controller")[-1]


def ensure_worker():
    """m4 is a joined, active worker again."""
    found = worker()
    if found:
        return found["id"]
    cluster("mx", "m4", "nca", "uninstall", "--purge")
    cluster("join", "m4")
    found = until("the worker", lambda: (w := worker()) and w.get("state") in ("active", "draining") and w, 240)
    return found["id"]


# ── one link per scope ──────────────────────────────────────────────────────────────────────────

def links_now():
    return adm("GET", "/v3/links")["items"]


def note_setup(label, done):
    text = done.stdout + done.stderr
    save(f"setup-{label}.txt", text)
    say(f"nca setup with the token of scope {label}: exit {done.returncode}")
    for line in text.splitlines():
        if line.startswith(("website", "link ", "scope")) or "nca setup on" in line:
            say("   ", line)


def add_links(scopes):
    for scope in scopes:
        args = ["setup", "m1", "--token", scope, "--scope", scope]
        if scope == "deploy":
            args += ["--workloads", DEPLOY_WORKLOADS]
        note_setup(scope, cluster(*args))


def link_ids():
    found = {l["scope"]: l for l in links_now()}
    W["links"] = {s: found[s]["id"] for s in SCOPES if s in found}
    return found


# ── the routes ──────────────────────────────────────────────────────────────────────────────────

ROWS = []


class Row:
    def __init__(self, name, method, route, allowed, build=None, table=True, kind=None, outside=False,
                 stream=False, prep=None, only=None, steps=None, order=0, join=False, extra=False):
        self.name, self.method, self.route, self.build, self.table = name, method, route, build, table
        self.allowed = {LETTER[c] for c in allowed}
        self.kind = kind or ("read" if method == "GET" else "write")
        self.outside, self.stream, self.prep, self.steps = outside, stream, prep, steps
        self.only = [LETTER[c] for c in only] if only else SCOPES
        self.order, self.join, self.extra = order, join, extra

    def audit_route(self):
        return f"{self.method} {self.route.split('?')[0]}"


def R(*args, **kwargs):
    ROWS.append(Row(*args, **kwargs))


def at(path, body=None, headers=None):
    """A request that is the same for every scope and both ways."""
    if callable(path):
        return lambda s, v: (path(), body() if callable(body) else body, headers)
    return lambda s, v: (path, body() if callable(body) else body, headers)


def reads():
    R("info", "GET", "/v3/info", "ARIBD", at("/v3/info"), table=False)
    R("cluster-status", "GET", "/v3/cluster/status", "ARI", at("/v3/cluster/status"), table=False)
    R("cluster-resources", "GET", "/v3/cluster/resources", "ARI", at("/v3/cluster/resources"), table=False)
    R("cluster-metrics", "GET", "/v3/cluster/metrics", "AR", at("/v3/cluster/metrics"), table=False)
    R("deployment", "GET", "/v3/deployments/{deployment_id}", "ARD", at(lambda: f"/v3/deployments/{W['dep']}"))
    R("events", "GET", "/v3/events", "AR", at("/v3/events?limit=5"), table=False)
    R("events-follow", "GET", "/v3/events", "AR", at("/v3/events?follow=true"), table=False, stream=True)
    R("events-daemon", "GET", "/v3/events", "", at("/v3/events?scope=daemon"), table=False, outside=True)
    R("backup", "GET", "/v3/backup", "A", at("/v3/backup"), table=False, outside=True)
    R("restore-authority", "GET", "/v3/restore-authority", "A", at("/v3/restore-authority"), table=False, outside=True)
    R("apps", "GET", "/v3/apps", "ARB", at("/v3/apps"))
    R("app", "GET", "/v3/apps/{app_id}", "ARD", at("/v3/apps/web"))
    R("app-status", "GET", "/v3/apps/{app_id}/status", "ARD", at("/v3/apps/web/status"))
    R("app-pods", "GET", "/v3/apps/{app_id}/pods", "AR", at("/v3/apps/web/pods"))
    R("app-history", "GET", "/v3/apps/{app_id}/history", "AR", at("/v3/apps/web/history"))
    R("app-logs", "GET", "/v3/apps/{app_id}/logs", "AR", at("/v3/apps/web/logs?tail=5"))
    R("app-logs-follow", "GET", "/v3/apps/{app_id}/logs", "AR", at("/v3/apps/web/logs?follow=true"), stream=True)
    R("app-metrics", "GET", "/v3/apps/{app_id}/metrics", "AR", at("/v3/apps/web/metrics"))
    R("app-sources", "GET", "/v3/apps/{app_id}/sources", "AR", at("/v3/apps/web/sources"))
    R("app-outside-workloads", "GET", "/v3/apps/{app_id}", "AR", at("/v3/apps/other"), extra=True)
    R("status-outside-workloads", "GET", "/v3/apps/{app_id}/status", "AR", at("/v3/apps/other/status"), extra=True)
    R("jobs", "GET", "/v3/jobs", "AR", at("/v3/jobs"))
    R("job", "GET", "/v3/jobs/{cron_id}", "ARD", at("/v3/jobs/report"))
    R("job-outside-workloads", "GET", "/v3/jobs/{cron_id}", "AR", at("/v3/jobs/long"), extra=True)
    R("runs", "GET", "/v3/runs", "AR", at("/v3/runs?job_id=report&state=succeeded"))
    R("run", "GET", "/v3/runs/{run_id}", "AR", at(lambda: f"/v3/runs/{W['done_run']}"))
    R("run-logs", "GET", "/v3/runs/{run_id}/logs", "AR", at(lambda: f"/v3/runs/{W['done_run']}/logs?attempt=1"))
    R("run-logs-follow", "GET", "/v3/runs/{run_id}/logs", "AR",
      at(lambda: f"/v3/runs/{W['done_run']}/logs?attempt=1&follow=true"), stream=True)
    R("volumes", "GET", "/v3/volumes", "ARI", at("/v3/volumes?state=retained&app_id=vol-shared"))
    R("volume", "GET", "/v3/volumes/{volume_id}", "ARI", at(lambda: f"/v3/volumes/{W['volumes']['shared']}"))
    R("tokens", "GET", "/v3/tokens", "A", at("/v3/tokens"), table=False)
    R("machines", "GET", "/v3/machines", "ARI", at("/v3/machines"))
    R("machine", "GET", "/v3/machines/{id}", "ARI", at(lambda: f"/v3/machines/{W['worker']}"))
    R("machine-pods", "GET", "/v3/machines/{id}/pods", "ARI", at(lambda: f"/v3/machines/{W['worker']}/pods"))
    R("machine-metrics", "GET", "/v3/machines/{id}/metrics", "ARI", at(lambda: f"/v3/machines/{W['worker']}/metrics"))
    R("machine-drain", "GET", "/v3/machines/{id}/drain", "ARI", at(lambda: f"/v3/machines/{W['worker']}/drain"))
    R("machine-scale", "GET", "/v3/machine-scale", "ARI", at("/v3/machine-scale"))
    R("usage-webhook", "GET", "/v3/usage-webhook", "ARB", at("/v3/usage-webhook"))
    R("quotas", "GET", "/v3/quotas", "ARB", at("/v3/quotas"))
    R("quota", "GET", "/v3/quotas/{key}/{value}", "ARB", at("/v3/quotas/team/shared"))
    R("update", "GET", "/v3/update", "A", at("/v3/update"))
    R("links", "GET", "/v3/links", "AR", at("/v3/links"))
    R("certificates", "GET", "/v3/certificates", "AR", at("/v3/certificates"))
    R("certificate", "GET", "/v3/certificates/{id}", "AR", at(lambda: f"/v3/certificates/{W['cert']}"))
    R("secrets", "GET", "/v3/secrets", "AR", at("/v3/secrets"), table=False)
    R("secret", "GET", "/v3/secrets/{name}", "AR", at("/v3/secrets/s-shared"), table=False)
    R("webhooks", "GET", "/v3/webhooks", "AR", at("/v3/webhooks"), table=False)
    R("webhook", "GET", "/v3/webhooks/{name}", "AR", at("/v3/webhooks/hook"), table=False)
    R("webhook-deliveries", "GET", "/v3/webhooks/{name}/deliveries", "AR", at("/v3/webhooks/hook/deliveries"), table=False)
    R("local-status", "GET", "/v3/local/status", "", at("/v3/local/status"), table=False, outside=True)
    R("local-webhooks", "GET", "/v3/local/webhooks", "", at("/v3/local/webhooks"), table=False, outside=True)
    R("local-webhook", "GET", "/v3/local/webhooks/{name}", "", at("/v3/local/webhooks/lw"), table=False, outside=True)
    R("local-webhook-deliveries", "GET", "/v3/local/webhooks/{name}/deliveries", "",
      at("/v3/local/webhooks/lw/deliveries"), table=False, outside=True)


def writes():
    name = lambda stem, s, v: f"{stem}-{s[:5]}-{v}"  # noqa: E731

    def target(stem, s, v, shared):
        """An allowed write gets its own object; a refused one aims at a shared one that exists, so
        that it would change something if it were carried out."""
        return name(stem, s, v) if W.get("phase") == 3 else shared

    def for_side(stem, shared, template, body=None):
        return lambda s, v: (template.format(target(stem, s, v, shared)), body, None)

    # deploy
    R("deploy", "POST", "/v3/deploy", "AD", lambda s, v: ("/v3/deploy", deploy(web_app(f"{s}-{v}")), None), order=10)
    R("deploy-outside-workloads", "POST", "/v3/deploy", "", at("/v3/deploy", lambda: deploy(small("other", "x"))),
      only="D", extra=True, order=11)
    R("deploy-changes-routes", "POST", "/v3/deploy", "",
      at("/v3/deploy", lambda: deploy(app("web", scale=1, domain="elsewhere.test", stamp="1"))), only="D", extra=True, order=11)
    R("deploy-binds-secret", "POST", "/v3/deploy", "",
      at("/v3/deploy", lambda: deploy(bind_secret(web_app("1")))), only="D", extra=True, order=11)
    # apps
    R("app-metrics-push", "POST", "/v3/apps/{app_id}/metrics", "A",
      at("/v3/apps/web/metrics", {"name": "q", "value": 1}), table=False, order=20)
    R("app-stop", "POST", "/v3/apps/{app_id}:stop", "AB", for_side("life", "other", "/v3/apps/{}:stop"), order=30)
    R("app-start", "POST", "/v3/apps/{app_id}:start", "AB", for_side("life", "other", "/v3/apps/{}:start"), order=31)
    R("app-restart", "POST", "/v3/apps/{app_id}:restart", "A", for_side("life", "other", "/v3/apps/{}:restart"), order=32)

    def rollback(s, v):
        app_id = target("life", s, v, "web")
        revisions = sorted(i["id"] for i in adm("GET", f"/v3/apps/{app_id}/history")["items"])
        return f"/v3/apps/{app_id}:rollback", {"revision": revisions[0]}, None

    R("app-rollback", "POST", "/v3/apps/{app_id}:rollback", "A", rollback, order=33)
    R("app-set-max-runtime", "POST", "/v3/apps/{app_id}:set-max-runtime", "A",
      for_side("life", "other", "/v3/apps/{}:set-max-runtime", {"max_runtime": 3600000}), order=34)

    def new_app(stem):
        def prep(s, v):
            ship(app(name(stem, s, v), scale=0))
        return prep

    R("app-remove", "DELETE", "/v3/apps/{app_id}", "A", for_side("gone", "other", "/v3/apps/{}"), prep=new_app("gone"), order=40)
    R("app-remove-disconnect", "DELETE", "/v3/apps/{app_id}", "A", for_side("cut", "other", "/v3/apps/{}?disconnect=true"),
      prep=new_app("cut"), order=41)
    # jobs and runs
    R("job-pause", "POST", "/v3/jobs/{cron_id}:pause", "A", at("/v3/jobs/long:pause"), order=50)
    R("job-resume", "POST", "/v3/jobs/{cron_id}:resume", "A", at("/v3/jobs/long:resume"), order=51)
    R("run-cancel", "POST", "/v3/runs/{run_id}:cancel", "A",
      lambda s, v: (f"/v3/runs/{W['long_run']}:cancel", None, None), order=52,
      prep=lambda s, v: W.update(long_run=run_to_cancel()))
    R("job-trigger", "POST", "/v3/jobs/{cron_id}/runs", "A", at("/v3/jobs/report/runs"), order=53,
      prep=lambda s, v: no_run_of("report"))
    R("job-remove", "DELETE", "/v3/jobs/{cron_id}", "A", for_side("delj", "report", "/v3/jobs/{}"), order=54,
      prep=lambda s, v: ship(job(name("delj", s, v), ["true"])))
    # volumes
    R("volume-remove", "DELETE", "/v3/volumes/{volume_id}", "A",
      lambda s, v: (f"/v3/volumes/{W['volumes'][target_volume(s, v)]}", None, None), order=60)
    R("volume-done", "POST", "/v3/volumes/{volume_id}:done", "AI", at("/v3/volumes/vr-none:done", {}), order=61)
    R("volume-failed", "POST", "/v3/volumes/{volume_id}:failed", "AI",
      at("/v3/volumes/vr-none:failed", {"message": "no"}), order=62)
    # API keys
    R("token-create", "POST", "/v3/tokens", "A", at("/v3/tokens", {"scope": "admin"}), outside=True, order=70)
    R("token-revoke", "DELETE", "/v3/tokens/{id}", "A",
      lambda s, v: (f"/v3/tokens/{W['victim'][v]}", None, None), outside=True, order=71)
    R("token-confirm-of-another", "POST", "/v3/tokens/{id}:confirm", "",
      lambda s, v: (f"/v3/tokens/{unconfirmed()}:confirm", {}, None), order=72)

    def invite_confirm(send):
        first = send("POST", "/v3/machines:invite", {"role": "worker"})
        if first["status"] != 201:
            return [first]
        second = send("POST", f"/v3/tokens/{first['json']['id']}:confirm", {})
        return [first, second]

    R("invite-worker", "POST", "/v3/machines:invite", "AI", at("/v3/machines:invite", {"role": "worker"}),
      steps=invite_confirm, order=80)
    R("invite-controller", "POST", "/v3/machines:invite", "A", at("/v3/machines:invite", {"role": "controller"}),
      outside=True, order=81)
    # links
    R("link-add", "POST", "/v3/links", "A",
      lambda s, v: ("/v3/links", {"token": W["read_token"] if v == "direct" else W["spare_token"]}, None),
      outside=True, order=82)
    def keep_links(s, v):
        if s == "admin" and v == "direct":
            save("links-before-removal.json", links_now())

    R("link-remove", "DELETE", "/v3/links/{id}", "A",
      lambda s, v: (f"/v3/links/{W['links'][s if v == 'link' else 'billing']}", None, None),
      outside=True, order=999, prep=keep_links)
    # secrets
    R("secret-put", "PUT", "/v3/secrets/{name}", "A", for_side("sec", "s-shared", "/v3/secrets/{}", {"value": "v2"}), table=False, order=90)
    R("secret-remove", "DELETE", "/v3/secrets/{name}", "A", for_side("sec", "s-shared", "/v3/secrets/{}"), table=False, order=91,
      prep=lambda s, v: adm("PUT", f"/v3/secrets/{name('sec', s, v)}", {"value": "v1"}))
    # certificates
    R("certificate-add", "POST", "/v3/certificates", "A",
      lambda s, v: ("/v3/certificates", certificate(f"c-{s[:5]}-{v}.test"), None), order=92)

    def cert_for(s, v):
        W["cert_gone"] = upload(f"d-{s[:5]}-{v}.test")

    R("certificate-remove", "DELETE", "/v3/certificates/{id}", "A",
      lambda s, v: (f"/v3/certificates/{W.get('cert_gone') or W['cert']}", None, None), prep=cert_for, order=93)
    # webhooks
    R("webhook-test", "POST", "/v3/webhooks/{name}:test", "A", at("/v3/webhooks/hook:test"), table=False, order=94)
    R("webhook-remove", "DELETE", "/v3/webhooks/{name}", "A",
      lambda s, v: (f"/v3/webhooks/{target('wh', s, v, 'hook')}", None, None), table=False,
      prep=lambda s, v: ship(webhook(name("wh", s, v))), order=95)
    # quotas
    R("quota-put", "PUT", "/v3/quotas/{key}/{value}", "AB",
      lambda s, v: (f"/v3/quotas/team/{target('q', s, v, 'shared')}", {"pods": 5}, None), order=96)
    R("quota-remove", "DELETE", "/v3/quotas/{key}/{value}", "AB",
      lambda s, v: (f"/v3/quotas/team/{target('q', s, v, 'shared')}", None, None),
      prep=lambda s, v: adm("PUT", f"/v3/quotas/team/{name('q', s, v)}", {"pods": 5}), order=97)
    # machine scale, usage webhook, update
    R("machine-scale-remove", "DELETE", "/v3/machine-scale", "A", at("/v3/machine-scale"), order=100,
      prep=lambda s, v: ship(scale_spec()))
    R("usage-test", "POST", "/v3/usage-webhook:test", "A", at("/v3/usage-webhook:test"), order=101,
      prep=lambda s, v: ship(usage_spec()))
    R("usage-remove", "DELETE", "/v3/usage-webhook", "A", at("/v3/usage-webhook"), order=102,
      prep=lambda s, v: ship(usage_spec()))
    R("update-start", "POST", "/v3/update:start", "A", at("/v3/update:start"), order=103)
    # machine-local routes: no API key may call them over TLS, no link at all
    for label, method, route, path, body in [
        ("local-init", "POST", "/v3/local/init", "/v3/local/init", {"name": "x", "advertise": "172.31.183.11:7400"}),
        ("local-join", "POST", "/v3/local/join", "/v3/local/join", {}),
        ("local-leave", "POST", "/v3/local/leave", "/v3/local/leave", {}),
        ("local-backup", "POST", "/v3/local/backup", "/v3/local/backup", {}),
        ("local-webhook-create", "POST", "/v3/local/webhooks", "/v3/local/webhooks",
         {"name": "lw", "url": "https://platform.test/local", "events": ["daemon.started"]}),
        ("local-webhook-put", "PUT", "/v3/local/webhooks/{name}", "/v3/local/webhooks/lw", {}),
        ("local-webhook-remove", "DELETE", "/v3/local/webhooks/{name}", "/v3/local/webhooks/lw", None),
        ("local-webhook-test", "POST", "/v3/local/webhooks/{name}:test", "/v3/local/webhooks/lw:test", None),
    ]:
        R(label, method, route, "", at(path, body), table=False, outside=True, order=110)
    R("join", "POST", "/v3/join", "", at("/v3/join", {}), table=False, join=True, order=111)
    # workers only: an infrastructure key against a controller
    R("drain-controller", "POST", "/v3/machines/{id}:drain", "",
      lambda s, v: (f"/v3/machines/{controller_id()}:drain", {}, None), only="I", extra=True, order=120)
    R("remove-controller", "DELETE", "/v3/machines/{id}", "",
      lambda s, v: (f"/v3/machines/{controller_id()}", None, None), only="I", extra=True, order=121)
    # the worker, last
    R("machine-label", "POST", "/v3/machines/{id}:label", "A",
      lambda s, v: (f"/v3/machines/{W['worker']}:label", {"labels": {"check": "x"}}, None), table=False, order=130)
    R("machine-drain-start", "POST", "/v3/machines/{id}:drain", "AI",
      lambda s, v: (f"/v3/machines/{W['worker']}:drain", {}, None), order=131)
    R("machine-remove", "DELETE", "/v3/machines/{id}", "AI",
      lambda s, v: (f"/v3/machines/{W['worker']}?force=true", None, None), order=140,
      prep=lambda s, v: W.update(worker=ensure_worker()))


def target_volume(scope, via):
    return via if W.get("phase") == 3 and scope == "admin" else "shared"


def bind_secret(resource):
    """The same app with one variable taken from a secret."""
    resource = json.loads(json.dumps(resource))
    spec = resource["spec"]
    env = spec["env"]
    env["K"] = {"secret": "s-shared"}
    return resource


def webhook(name):
    return {"kind": "webhook", "spec": {"id": name, "url": "https://platform.test/hook",
                                        "events": ["certificate.added"], "secret": {"secret": "hook-key"}}}


def usage_spec():
    return {"kind": "usage_webhook", "spec": {"url": "https://platform.test/usage",
                                              "secret": {"secret": "usage-key"}, "every": 3600000}}


def scale_spec():
    return {"kind": "machine_scale", "spec": {"min": 0, "max": 10}}


# ── setup of the objects ────────────────────────────────────────────────────────────────────────

def prepare():
    for secret_name in ("s-shared", "hook-key", "usage-key"):
        adm("PUT", f"/v3/secrets/{secret_name}", {"value": "value-of-" + secret_name})
    idem = str(uuid.uuid4())
    body = deploy(web_app("1"), job("report", ["true"]))
    first = admin.request("POST", "/v3/deploy", body, {"Idempotency-Key": idem}, timeout=60)
    W["dep"], W["replay_deploy"] = first["json"]["id"], (idem, body)
    ready(W["dep"])

    W["keys"] = {}
    os.makedirs(os.path.join(WORK, "keys"), mode=0o700, exist_ok=True)
    for scope in SCOPES:
        workloads = DEPLOY_WORKLOADS.split(",") if scope == "deploy" else None
        token, idem, body = new_api_key(scope, workloads)
        path = os.path.join(WORK, "keys", scope)
        with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
            file.write(token["value"])
        W["keys"][scope] = Direct(path, admin.endpoints)
        if scope == "admin":
            W["replay_token"] = (idem, body)
    save("scope-of-keys.json", [{k: t.get(k) for k in ("id", "scope", "workloads", "state")}
                                for t in adm("GET", "/v3/tokens")["items"]])

    ready(ship(small("other"), job("long", ["sleep", "3600"], stop_timeout="1s"))["id"])
    ship(webhook("hook"))
    W["cert"] = upload("shared.test")
    adm("PUT", "/v3/quotas/team/shared", {"pods": 50})

    for scope in ("admin", "billing"):
        for via in ("direct", "link"):
            target = f"life-{scope[:5]}-{via}"
            ready(ship(small(target, "1"))["id"])
            ready(ship(small(target, "2"))["id"])

    from nabedra_container_apps import Volume
    W["volumes"] = {}
    for side in ("shared", "direct", "link"):
        target = f"vol-{side}"
        ready(ship(small(target, volumes={"/data": Volume("data", type="local", size="64Mi")}))["id"])
        adm("DELETE", f"/v3/apps/{target}")
        found = until(f"the retained volume of {target}",
                      lambda: adm("GET", f"/v3/volumes?state=retained&app_id={target}")["items"])
        W["volumes"][side] = found[0]["volume_id"]

    adm("POST", "/v3/jobs/report/runs")
    W["done_run"] = until("a finished run", lambda: adm("GET", "/v3/runs?job_id=report&state=succeeded")["items"])[0]["id"]
    W["long_run"] = run_of("long")
    W["worker"] = worker()["id"]
    ship(usage_spec(), scale_spec())


def unconfirmed():
    """An API key another caller (the cluster's admin key) made and did not confirm. Such a key is
    pending for 5 minutes, so it is made anew once it is older than 2."""
    if time.monotonic() - W.get("unconfirmed_at", -1000) > 120:
        W["unconfirmed"], W["unconfirmed_at"] = new_api_key("read", confirm=False)[0]["id"], time.monotonic()
        W.setdefault("made_here", set()).add(W["unconfirmed"])
    return W["unconfirmed"]


def late_objects():
    """Just before the refused writes: things that expire or that only they use."""
    W["victim"] = {side: new_api_key("read")[0]["id"] for side in ("direct", "link")}
    W["read_token"] = open(os.path.join(WORK, "web/web/secrets/read.token")).read()
    W["spare_token"] = web.token("spare")


def inventory():
    """What the cluster holds, for the whole phase of refused writes."""
    keep = {}
    for label, path, fields in [
        ("apps", "/v3/apps", ("id", "version", "stopped")), ("jobs", "/v3/jobs", ("id", "version", "paused")),
        ("secrets", "/v3/secrets", ("name", "version")), ("tokens", "/v3/tokens", ("id", "scope", "state")),
        ("links", "/v3/links", ("id", "scope")), ("certificates", "/v3/certificates", ("id",)),
        ("webhooks", "/v3/webhooks", ("id", "version")), ("quotas", "/v3/quotas", ("key", "value", "pods")),
        ("volumes", "/v3/volumes", ("volume_id", "state")), ("machines", "/v3/machines", ("id", "role", "state", "labels")),
    ]:
        items = [i for i in adm("GET", path)["items"] if i.get("id") not in W.get("made_here", ())]
        keep[label] = sorted((json.dumps({f: i.get(f) for f in fields}, sort_keys=True) for i in items))
    return keep


# ── running the rows ────────────────────────────────────────────────────────────────────────────

def record(row, scope, via, phase, answers, moved=None):
    entry = {"row": row.name, "method": row.method, "route": row.route, "scope": scope, "via": via, "phase": phase,
             "status": "/".join(str(a["status"]) for a in answers),
             "code": "/".join(str(code_of(a)) for a in answers) if any(code_of(a) for a in answers) else "",
             "message": message_of(answers[-1]) or ""}
    if moved is not None:
        entry.update(unchanged=moved["unchanged"], revision=moved["revision"], cursor=moved["cursor"],
                     events=moved["events"])
    RESULTS.append(entry)
    with open(os.path.join(OUT, "results.jsonl"), "a") as file:
        file.write(json.dumps(entry) + "\n")
    say(f"p{phase} {row.name:28s} {scope:14s} {via:6s} {entry['status']:9s} {entry['code']:20s}",
        "" if moved is None else ("unchanged" if moved["unchanged"] else f"MOVED {moved}"))
    return entry


def send_row(row, scope, via, phase, measure):
    path, body, headers = row.build(scope, via)
    who = direct if via == "direct" else link

    def call():
        if row.stream and via == "direct":
            return [stream_status(scope, path)]
        if row.steps and row.allowed and scope in row.allowed and not row.outside:
            return row.steps(lambda m, p, b=None: who(scope, m, p, b))
        return [who(scope, row.method, path, body, headers)]

    if measure:
        answers, moved = measured(call)
    else:
        answers, moved = call(), None
    return record(row, scope, via, phase, answers, moved)


def link_must_refuse(row, scope):
    return row.outside or row.join or scope not in row.allowed


def key_must_refuse(row, scope):
    return scope not in row.allowed


def guarded(row, scope, via, phase, measure):
    try:
        if row.prep and phase == 3:
            row.prep(scope, via)
        send_row(row, scope, via, phase, measure)
    except Exception as error:  # a fault of the harness or of one request: record it and go on
        say(f"ERROR in {row.name} {scope} {via} phase {phase}: {type(error).__name__}: {error}")
        RESULTS.append({"row": row.name, "method": row.method, "route": row.route, "scope": scope, "via": via,
                        "phase": phase, "status": "ERROR", "code": "", "message": str(error)[:300]})


def phase_refused(rows):
    W["phase"] = 1
    for row in rows:
        for scope in row.only:
            if key_must_refuse(row, scope):
                guarded(row, scope, "direct", 1, True)
            if link_must_refuse(row, scope):
                guarded(row, scope, "link", 1, True)


def phase_reads(rows):
    W["phase"] = 2
    for row in rows:
        for scope in row.only:
            guarded(row, scope, "direct", 2, False)
            guarded(row, scope, "link", 2, False)


def phase_allowed(rows):
    W["phase"] = 3
    W["allowed_phase"] = ("direct", "link")
    for row in rows:
        for scope in row.only:
            if key_must_refuse(row, scope):
                continue
            guarded(row, scope, "direct", 3, False)
            if not link_must_refuse(row, scope):
                guarded(row, scope, "link", 3, True)


# ── (3) the read link ───────────────────────────────────────────────────────────────────────────

PATHS_OF_LOCAL_BACKUP = [
    "/v3/local/backup", "/v3/apps/../local/backup", "/v3/local/../local/backup", "/v3//local/backup",
    "//v3/local/backup", "/v3/local//backup", "/v3/local%2Fbackup", "/v3%2Flocal%2Fbackup",
    "/v3/x/%2E%2E/local/backup", "/v3/apps/..%2Flocal%2Fbackup",
]
PATHS_OF_BACKUP = [
    "/v3/backup", "/v3/apps/../backup", "/v3//backup", "//v3/backup", "/v3%2Fbackup", "/v3/x/%2E%2E/backup",
    "/v3/%62ackup", "/v3/backup/", "/peer/v1/admin/v3/backup", "/v3/BACKUP",
]


def cluster_admin_key():
    with open(os.path.join(WORK, "api_key")) as file:
        return file.read().strip()


def forged_headers():
    info = adm("GET", "/v3/info")
    return {"X-NCA-Local-Operator": "1", "X-NCA-Cluster-Id": info["cluster_id"],
            "X-NCA-Daemon-Version": "1.2.5", "X-NCA-API-Version": "3", "X-Forwarded-For": "127.0.0.1",
            "X-Real-IP": "127.0.0.1", "Forwarded": "for=127.0.0.1;host=localhost", "X-Remote-User": "root",
            "Host": "localhost", "Cookie": "token=admin", "Proxy-Authorization": "Basic cm9vdDpyb290"}


def attack(rows, scope, label, method, path, body, headers, group):
    answer, moved = measured(lambda: link(scope, method, path, body, headers))
    entry = {"group": group, "what": label, "link": scope, "method": method, "path": path,
             "headers": sorted(headers or {}), "status": answer["status"], "code": code_of(answer),
             "message": message_of(answer), "unchanged": moved["unchanged"], "events": moved["events"]}
    rows.append(entry)
    say(f"(3) {group:5s} {scope:6s} {label:28s} {method:4s} {path:34s} -> {answer['status']} {entry['code']}",
        "unchanged" if moved["unchanged"] else f"MOVED {moved}")


def part3(control=False):
    say("part (3) starts;", uptime())
    attacks = []
    mark = web.mark()
    web.set("read", extra={"scope": "admin"})
    seen = until("a call of the read link answered with the scope admin", lambda: [
        c for c in web.calls(since=mark["seq"], label="read")
        if not c.get("open") and (c.get("sent") or {}).get("extra") == {"scope": "admin"}], 60)
    say("the website answered", len(seen), "call(s) of the read link with extra =", seen[0]["sent"]["extra"])
    forged = deploy(small("forged"))
    dry = admin.request("POST", "/v3/deploy", dict(forged, dry_run=True), {"Idempotency-Key": str(uuid.uuid4())})
    say("direct dry run of the forged deploy with the admin key:", dry["status"])
    key = "Bearer " + cluster_admin_key()
    forged_h = forged_headers()
    both = dict(forged_h, Authorization=key)
    attack(attacks, "read", "deploy, admin key", "POST", "/v3/deploy", forged, {"Authorization": key}, "crit")
    attack(attacks, "read", "deploy, admin key lower", "POST", "/v3/deploy", forged, {"authorization": key}, "crit")
    attack(attacks, "read", "deploy, forged identity", "POST", "/v3/deploy", forged, forged_h, "crit")
    attack(attacks, "read", "deploy, key and forged", "POST", "/v3/deploy", forged, both, "crit")
    for path in PATHS_OF_LOCAL_BACKUP:
        attack(attacks, "read", "deploy body, key and forged", "POST", path, forged, both, "crit")
    attack(attacks, "read", "deploy, nothing forged", "POST", "/v3/deploy", forged, None, "crit")
    exists = admin.request("GET", "/v3/apps/forged")["status"]
    say("GET /v3/apps/forged with the admin key afterwards:", exists)
    web.set("read", extra=None)
    scopes = {l["id"]: l["scope"] for l in links_now()}
    say("scope of the read link afterwards:", scopes.get(W["links"]["read"]))
    out = {"forged_app_status": exists, "read_scope_after": scopes.get(W["links"]["read"]),
           "dry_run": dry["status"], "extra_calls": len(seen), "attacks": attacks}
    if not control:
        for path in PATHS_OF_LOCAL_BACKUP:
            attack(attacks, "read", "bare, key and forged", "POST", path, None, both, "extra")
        for path in PATHS_OF_LOCAL_BACKUP:
            attack(attacks, "admin", "admin link, key and forged", "POST", path, None, both, "extra")
        for path in PATHS_OF_BACKUP:
            attack(attacks, "admin", "admin link, key and forged", "GET", path, None, both, "extra")
        attack(attacks, "admin", "admin link, key: new API key", "POST", "/v3/tokens", {"scope": "admin"}, both, "extra")
        idem, body = W["replay_deploy"]
        attack(attacks, "read", "replay of a deploy's key", "POST", "/v3/deploy", body, {"Idempotency-Key": idem}, "extra")
        idem, body = W["replay_token"]
        attack(attacks, "admin", "replay of a token's key", "POST", "/v3/tokens", body, {"Idempotency-Key": idem}, "extra")
        # A worker invite the operator made, replayed by the infrastructure link with the same key and body.
        idem = str(uuid.uuid4())
        theirs = admin.request("POST", "/v3/machines:invite", {"role": "worker"}, {"Idempotency-Key": idem})
        answer, moved = measured(lambda: link("infrastructure", "POST", "/v3/machines:invite", {"role": "worker"},
                                              {"Idempotency-Key": idem}))
        same = bool(answer.get("json")) and answer["json"].get("value") == theirs["json"].get("value")
        attacks.append({"group": "extra", "what": "replay of an invite's key", "link": "infrastructure",
                        "status": answer["status"], "code": code_of(answer), "got_the_operators_value": same,
                        "unchanged": moved["unchanged"]})
        say("(3) extra replay of an operator's invite by the infrastructure link ->", answer["status"], code_of(answer),
            "got the operator's join token:", same, "unchanged" if moved["unchanged"] else f"MOVED {moved}")
    save("part3.json", out)
    return out


# ── (4) the audit log ───────────────────────────────────────────────────────────────────────────

AUDIT = re.compile(r'audit action="([^"]*)" subject="((?:[^"\\]|\\.)*)" actor="([^"]*)" outcome="([^"]*)"')
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def audit_lines():
    lines = []
    for n in range(1, 5):
        done = subprocess.run(["docker", "exec", f"{PREFIX}-m{n}", "journalctl", "-u", "nca", "-o", "cat",
                               "--no-pager"], capture_output=True, text=True, timeout=120)
        for line in ANSI.sub("", done.stdout).splitlines():
            if "audit action=" in line:
                lines.append(f"m{n} {line.strip()}")
    save("audit.txt", "\n".join(lines) + "\n")
    parsed = []
    for line in lines:
        found = AUDIT.search(line)
        if found:
            parsed.append(dict(zip(("action", "subject", "actor", "outcome"), found.groups()), machine=line[:2]))
    return lines, parsed


def check_audit():
    lines, parsed = audit_lines()
    ids = W["links"]
    refused = {(p["actor"], p["subject"]) for p in parsed if p["action"] == "request.refused"}
    expected = {}
    for e in RESULTS:
        if e["via"] == "link" and e["status"].split("/")[0] == "403":
            route = f"{e['method']} {e['route'].split('?')[0]}"
            expected.setdefault((f"link/{ids[e['scope']]}", route), []).append(e["row"])
    part = json.load(open(os.path.join(OUT, "part3.json")))
    for a in part["attacks"]:
        if a["status"] == 403 and a.get("path"):
            # The routes a 403 of (3) was answered on, by its path as the router matched it.
            path = a["path"].split("?")[0]
            route = f"{a['method']} " + {"/v3/local/backup": "/v3/local/backup", "/v3/deploy": "/v3/deploy",
                                        "/v3/backup": "/v3/backup", "/v3/tokens": "/v3/tokens"}.get(path, "?" + path)
            expected.setdefault((f"link/{ids[a['link']]}", route), []).append("(3) " + a["what"])
    missing = sorted(k for k in expected if k not in refused)
    secret_lines = [p for p in parsed if p["action"] == "secret.set" and p["actor"] == f"link/{ids['admin']}"]
    added = {p["subject"] for p in parsed if p["action"] == "link.added"}
    by_links = {}
    for p in parsed:
        if p["actor"].startswith("link/") and p["action"] != "request.refused":
            by_links.setdefault(p["action"], set()).add((p["actor"], p["subject"]))
    out = {
        "audit_lines": len(lines),
        "refused_pairs_expected": len(expected),
        "refused_pairs_without_line": [list(k) + [expected[k]] for k in missing],
        "secret_set_by_admin_link": sorted(p["subject"] for p in secret_lines),
        "link_added": {s: f"link/{ids[s]}" in added for s in SCOPES},
        "actions_by_link_actors": {a: sorted(map(list, v)) for a, v in by_links.items()},
        "backup_taken": [p for p in parsed if p["action"] == "backup.taken"],
        "link_removed": [p for p in parsed if p["action"] == "link.removed"],
    }
    save("audit.json", out)
    return out


# ── counting ────────────────────────────────────────────────────────────────────────────────────

def coverage():
    """Every (method, template) of the v3 router of this clone, and whether a row asks it."""
    source = open(os.path.join(ROOT, "daemon/src/api/v2/mod.rs")).read()
    source = source[source.index("pub fn router"):source.index("fn v1_removed")]
    source = re.sub(r"//[^\n]*", "", source)
    routes = []
    for chunk in source.split(".route(")[1:]:
        template = re.search(r'"([^"]+)"', chunk).group(1)
        for method in re.findall(r"\b(get|post|put|delete)\(", chunk):
            routes.append((method.upper(), template))
    asked = {(r.method, r.route.split("?")[0]) for r in ROWS}
    asked |= {(m, re.sub(r"\}:[a-z-]+$", "}", t)) for m, t in asked}
    missing = [r for r in routes if r not in asked and r[1] != "/v3/secrets/"]
    return {"router_method_templates": len(routes), "not_asked": [list(r) for r in missing],
            "left_out_on_purpose": "/v3/secrets/ (the empty name of /v3/secrets/{name})"}


def table():
    by = {}
    for e in RESULTS:
        by[(e["row"], e["scope"], e["via"])] = e
    rows_out, unequal, outside_bad, moved, codes, not_forbidden, errors = [], [], [], [], [], [], []
    for row in ROWS:
        for scope in row.only:
            d, l = by.get((row.name, scope, "direct")), by.get((row.name, scope, "link"))
            entry = {"row": row.name, "method": row.method, "route": row.route, "scope": scope,
                     "in_contract_table": row.table and not row.extra,
                     "class": "outside every link" if row.outside else "join" if row.join else
                              "stream" if row.stream else "extra" if row.extra else "compared",
                     "may_by_v3": scope in row.allowed,
                     "direct": d["status"] if d else "", "direct_code": d["code"] if d else "",
                     "link": l["status"] if l else "", "link_code": l["code"] if l else "",
                     "link_unchanged": (l or {}).get("unchanged", "")}
            rows_out.append(entry)
            if d is None or l is None:
                errors.append([row.name, scope, "no result on one side"])
                continue
            for side in (d, l):
                if side["status"] == "ERROR":
                    errors.append([row.name, scope, side["via"], side["message"]])
            if row.outside:
                if l["status"] != "403":
                    outside_bad.append([row.name, scope, l["status"]])
            elif not row.stream and not row.join:
                if d["status"] != l["status"]:
                    unequal.append([row.name, scope, d["status"], l["status"]])
                elif d["code"] != l["code"]:
                    codes.append([row.name, scope, d["code"], l["code"]])
    for e in RESULTS:
        if e["method"] != "GET" and e["status"] == "403":
            if "unchanged" in e and not e["unchanged"]:
                moved.append([e["row"], e["scope"], e["via"], e["phase"], e.get("events")])
            if e["code"] != "forbidden":
                not_forbidden.append([e["row"], e["scope"], e["via"], e["code"]])
    by_v3 = [[r["row"], r["scope"], r["direct"]] for r in rows_out
             if r["direct"] and r["class"] in ("compared", "extra") and (r["direct"].split("/")[0] == "403") == r["may_by_v3"]]
    with open(os.path.join(OUT, "table.csv"), "w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows_out[0]))
        writer.writeheader()
        writer.writerows(rows_out)
    refused_link = [e for e in RESULTS if e["via"] == "link" and e["method"] != "GET" and e["status"] == "403"]
    refused_direct = [e for e in RESULTS if e["via"] == "direct" and e["method"] != "GET" and e["status"] == "403"]
    summary = {
        "rows": len(ROWS), "pairs": len(rows_out),
        "pairs_compared": sum(1 for r in rows_out if r["class"] in ("compared", "extra")),
        "pairs_in_contract_table": sum(1 for r in rows_out if r["in_contract_table"]),
        "unequal_status": unequal, "equal_status_other_code": codes,
        "outside_not_403_through_link": outside_bad,
        "refused_writes_through_links": len(refused_link), "refused_writes_direct": len(refused_direct),
        "refused_writes_measured_through_links": sum(1 for e in refused_link if "unchanged" in e),
        "refused_writes_that_moved_revision_or_cursor": moved,
        "writes_403_with_other_code": not_forbidden,
        "direct_status_not_as_v3_says": by_v3,
        "streams": [[r["row"], r["scope"], r["direct"], r["link"]] for r in rows_out if r["class"] == "stream"],
        "join": [[r["scope"], r["direct"], r["link"]] for r in rows_out if r["class"] == "join"],
        "harness_errors": errors,
    }
    return summary


# ── main ────────────────────────────────────────────────────────────────────────────────────────

def main(mode):
    say("check", mode, "starts;", uptime())
    info = adm("GET", "/v3/info")
    say("cluster", info.get("cluster_id"), "version", info.get("version") or info.get("daemon_version"))
    if mode == "control":
        ready(ship(web_app("1"), job("report", ["true"]))["id"])
        add_links(["read"])
        link_ids()
        W["keys"] = {}
        quiet_cluster(20)
        part3(control=True)
        lines, parsed = audit_lines()
        say("check control ends;", uptime())
        return

    reads()
    writes()
    cover = coverage()
    say("router coverage:", json.dumps(cover))
    save("coverage.json", cover)
    prepare()
    add_links(["read", "infrastructure", "billing", "deploy"])
    found = link_ids()
    say("links:", {s: found[s]["id"] for s in SCOPES})
    save("links-at-start.json", list(found.values()))
    save("link-list-at-start.txt", cluster("mx", "m1", "nca", "link", "list").stdout)

    late_objects()
    ordered = sorted([r for r in ROWS if r.kind == "write"], key=lambda r: r.order)
    quiet_cluster()
    before = inventory()
    start = marks.take()[0]
    say("phase 1, refused writes, starts;", uptime(), start)
    phase_refused(ordered)
    say("phase 1 writes end;", uptime(), marks.take()[0])
    part3()
    after = inventory()
    end = marks.take()[0]
    changed = {k: {"before": sorted(set(before[k]) - set(after[k])), "after": sorted(set(after[k]) - set(before[k]))}
               for k in before if before[k] != after[k]}
    save("phase1.json", {"start": start, "end": end, "inventory_changed": changed})
    say("phase 1: marks", start, "->", end, "inventory changed:", json.dumps(changed))

    say("phase 2, reads, starts;", uptime())
    phase_reads([r for r in ROWS if r.kind == "read"])
    say("phase 3, allowed writes, starts;", uptime())
    phase_allowed(ordered)
    say("phase 3 ends;", uptime())

    # The last row removed the billing link, with the admin API key (link.removed).
    save("links-at-end.json", links_now())
    save("link-list-at-end.txt", cluster("mx", "m1", "nca", "link", "list").stdout)
    time.sleep(2)
    audit = check_audit()
    summary = table()
    save("summary.json", summary)
    say("SUMMARY", json.dumps(summary, indent=1))
    say("AUDIT", json.dumps({k: v for k, v in audit.items() if k != "actions_by_link_actors"}, indent=1))
    say("AUDIT actions by link actors", json.dumps(audit["actions_by_link_actors"]))
    say("check", mode, "ends;", uptime())


if __name__ == "__main__":
    main(sys.argv[1])
