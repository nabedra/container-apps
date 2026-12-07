"""EDGE-010 live gap check (tester, 2026-12-07 final gap round): the full 53-document malformed-blueprint corpus
of ADMISSION/review_admission.rs, each document through `nca blueprint plan`, `nca blueprint apply` (CLI on m1)
and raw `PUT /v1/blueprint`, against a live 3-VM cluster. Each bad document must be refused `invalid` naming the
JSON path, with the state snapshot (revision, blueprint, every list route, event count, container set on every
machine) equal before and after; the valid twin must plan and apply.
Usage: LIVE_PREFIX=bbt-gap NCA_TOKEN=... NCA_CA=ca.pem EDGE010_HOST=172.31.248.11 python3 edge010_cli.py OUT.jsonl
"""
import copy
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

PREFIX = os.environ.get("LIVE_PREFIX", "bbt-gap")
HOST = os.environ["EDGE010_HOST"]


def S(x):
    return x


def N(x):
    return x


BASE = {
      "cells": [{"name": "edge"}],
      "registries": [{"name": "reg", "url": "registry.test",
                      "auth": {"username": "u", "password": {"secret": "regpw"}}}],
      "apps": [
        {"name": "web",
         "secrets": {"TOKEN": "apitoken"},
         "pods": [
           {"name": "fe", "image": "img/fe:1", "replicas": 0, "ports": [8080],
            "depends_on": ["be"],
            "readiness": {"type": "http", "path": "/ready", "interval": "5s", "timeout": "2s", "retries": 2},
            "lifecycle": {"grace_period": "10s", "drain_timeout": "1m"},
            "resources": {"cpu": 0.1, "memory": "32Mi"}},
           {"name": "be", "image": "img/be:1", "replicas": 1, "ports": [9090],
            "mounts": [{"volume": "data", "path": "/data"}],
            "resources": {"requests": {"cpu": 0.1, "memory": "32Mi"},
                          "limits": {"cpu": 0.5, "memory": "64Mi"}}}
         ],
         "volumes": [{"name": "data", "type": "persistent", "scope": "pod", "size": "10Mi"}],
         "routes": [{"name": "r1", "domain": "web.test", "target": "fe:8080", "path": "/"}],
         "jobs": [{"name": "j1", "image": "img/j:1", "timeout": "30s", "retries": 2,
                   "resources": {"cpu": 0.1, "memory": "32Mi"}}],
         "crons": [{"name": "c1", "schedule": "*/5 * * * *", "job": "j1", "timezone": "Europe/Madrid"}],
         "connections": [{"name": "c-web-api", "source": "web", "target": "api/srv", "ports": [7000]}]},
        {"name": "api",
         "resources": {"cpu": 2.0, "memory": "1Gi"},
         "pods": [{"name": "srv", "image": "img/api:1", "replicas": 1, "ports": [7000],
                   "resources": {"cpu": 0.1, "memory": "32Mi"}}]},
        {"name": "worker",
         "pods": [{"name": "w", "image": "img/w:1", "replicas": 1,
                   "resources": {"cpu": 0.1, "memory": "32Mi"},
                   "autoscaling": {"min_replicas": 1, "max_replicas": 2,
                                   "metrics": [{"type": "cpu", "target": 0.9}], "cooldown": "60s"}}]}
      ],
      "autoscaling": [{"name": "scale1", "cell": "edge", "min_machines": 0, "max_machines": 1,
                       "idle_timeout": "10m"}]
    }
SLEEP = ["sh", "-c", "trap 'exit 0' TERM; while true; do sleep 1; done"]
for _a in BASE["apps"]:
    for _p in _a["pods"]:
        if _p.get("replicas", 0) > 0:
            _p["image"] = "busybox:stable"
            _p["command"] = SLEEP

# (id, pointer, bad, good, expected path)
CASES = [
    ("unknown-top", "/bogus", N(1), None, "bogus"),
    ("unknown-app", "/apps/0/bogus", N(1), None, "apps[0].bogus"),
    ("unknown-pod", "/apps/0/pods/0/bogus", N(1), None, "apps[0].pods[0].bogus"),
    ("unknown-readiness", "/apps/0/pods/0/readiness/bogus", N(1), None, "apps[0].pods[0].readiness.bogus"),
    ("unknown-lifecycle", "/apps/0/pods/0/lifecycle/bogus", N(1), None, "apps[0].pods[0].lifecycle.bogus"),
    ("unknown-route", "/apps/0/routes/0/bogus", N(1), None, "apps[0].routes[0].bogus"),
    ("unknown-volume", "/apps/0/volumes/0/bogus", N(1), None, "apps[0].volumes[0].bogus"),
    ("unknown-job", "/apps/0/jobs/0/bogus", N(1), None, "apps[0].jobs[0].bogus"),
    ("unknown-cron", "/apps/0/crons/0/bogus", N(1), None, "apps[0].crons[0].bogus"),
    ("unknown-resources", "/apps/0/pods/0/resources/bogus", N(1), None, "apps[0].pods[0].resources.bogus"),
    ("unknown-limits", "/apps/0/pods/1/resources/limits/bogus", N(1), None, "apps[0].pods[1].resources.limits.bogus"),
    ("unknown-connection", "/apps/0/connections/0/bogus", N(1), None, "apps[0].connections[0].bogus"),
    ("unknown-registry-auth", "/registries/0/auth/bogus", N(1), None, "registries[0].auth.bogus"),
    ("unknown-autoscaling", "/apps/2/pods/0/autoscaling/bogus", N(1), None, "apps[2].pods[0].autoscaling.bogus"),
    ("unknown-machine-autoscaling", "/autoscaling/0/bogus", N(1), None, "autoscaling[0].bogus"),
    ("type-replicas-string", "/apps/0/pods/0/replicas", S("two"), N(1), "apps[0].pods[0].replicas"),
    ("type-ports-string", "/apps/0/pods/0/ports", S("8080"), (([8080])), "apps[0].pods[0].ports"),
    ("type-name-number", "/apps/2/name", N(5), S("worker"), "apps[2].name"),
    ("type-env-int", "/apps/0/env", (({"A": 1})), (({"A": "1"})), "apps[0].env"),
    ("type-apps-object", "/apps", (({})), (BASE["apps"]), "apps"),
    ("type-cpu-string", "/apps/0/pods/0/resources/cpu", S("1"), ((0.1)), "apps[0].pods[0].resources.cpu"),
    ("type-retries-string", "/apps/0/jobs/0/retries", S("3"), N(2), "apps[0].jobs[0].retries"),
    ("dur-interval-10x", "/apps/0/pods/0/readiness/interval", S("10x"), S("5s"), "apps[0].pods[0].readiness.interval"),
    ("dur-interval-neg", "/apps/0/pods/0/readiness/interval", S("-5s"), S("5s"), "apps[0].pods[0].readiness.interval"),
    ("dur-interval-zero", "/apps/0/pods/0/readiness/interval", S("0s"), S("5s"), "apps[0].pods[0].readiness.interval"),
    ("dur-interval-empty", "/apps/0/pods/0/readiness/interval", S(""), S("5s"), "apps[0].pods[0].readiness.interval"),
    ("dur-timeout-zero", "/apps/0/pods/0/readiness/timeout", S("0s"), S("2s"), "apps[0].pods[0].readiness.timeout"),
    ("dur-job-timeout-zero", "/apps/0/jobs/0/timeout", S("0s"), S("30s"), "apps[0].jobs[0].timeout"),
    ("dur-job-timeout-neg", "/apps/0/jobs/0/timeout", S("-5s"), S("30s"), "apps[0].jobs[0].timeout"),
    ("dur-job-timeout-10x", "/apps/0/jobs/0/timeout", S("10x"), S("30s"), "apps[0].jobs[0].timeout"),
    ("dur-job-timeout-numneg", "/apps/0/jobs/0/timeout", N(-5), S("30s"), "apps[0].jobs[0].timeout"),
    ("dur-grace", "/apps/0/pods/0/lifecycle/grace_period", S("5 minutes"), S("10s"), "apps[0].pods[0].lifecycle.grace_period"),
    ("dur-drain-neg", "/apps/0/pods/0/lifecycle/drain_timeout", S("-1m"), S("1m"), "apps[0].pods[0].lifecycle.drain_timeout"),
    ("dur-cooldown", "/apps/2/pods/0/autoscaling/cooldown", S("abc"), S("60s"), "apps[2].pods[0].autoscaling.cooldown"),
    ("dur-machine-idle", "/autoscaling/0/idle_timeout", S("10x"), S("10m"), "autoscaling[0].idle_timeout"),
    ("size-volume-8GB2", "/apps/0/volumes/0/size", S("8GB2"), S("10Mi"), "apps[0].volumes[0].size"),
    ("size-volume-neg", "/apps/0/volumes/0/size", S("-1Mi"), S("10Mi"), "apps[0].volumes[0].size"),
    ("size-memory-8GB2", "/apps/0/pods/0/resources/memory", S("8GB2"), S("32Mi"), "apps[0].pods[0].resources.memory"),
    ("size-memory-neg", "/apps/0/pods/0/resources/memory", S("-1Mi"), S("32Mi"), "apps[0].pods[0].resources.memory"),
    ("size-limit-memory", "/apps/0/pods/1/resources/limits/memory", S("1.2.3Gi"), S("64Mi"), "apps[0].pods[1].resources.limits.memory"),
    ("size-quota", "/apps/1/resources/memory", S("lots"), S("1Gi"), "apps[1].resources.memory"),
    ("cpu-negative", "/apps/0/pods/0/resources/cpu", N(-1), ((0.1)), "apps[0].pods[0].resources.cpu"),
    ("cpu-request-negative", "/apps/0/pods/1/resources/requests/cpu", ((-0.5)), ((0.1)), "apps[0].pods[1].resources.requests.cpu"),
    ("cpu-limit-negative", "/apps/0/pods/1/resources/limits/cpu", N(-2), ((0.5)), "apps[0].pods[1].resources.limits.cpu"),
    ("cpu-quota-negative", "/apps/1/resources/cpu", N(-2), ((2.0)), "apps[1].resources.cpu"),
    ("cron-garbage", "/apps/0/crons/0/schedule", S("not a cron"), S("*/5 * * * *"), "apps[0].crons[0].schedule"),
    ("cron-never", "/apps/0/crons/0/schedule", S("0 0 30 2 *"), S("0 0 28 2 *"), "apps[0].crons[0].schedule"),
    ("cron-range", "/apps/0/crons/0/schedule", S("61 * * * *"), S("59 * * * *"), "apps[0].crons[0].schedule"),
    ("cron-tz", "/apps/0/crons/0/timezone", S("Mars/Phobos"), S("Europe/Madrid"), "apps[0].crons[0].timezone"),
    ("retries-negative", "/apps/0/jobs/0/retries", N(-1), N(2), "apps[0].jobs[0].retries"),
    ("retries-health-zero", "/apps/0/pods/0/readiness/retries", N(0), N(2), "apps[0].pods[0].readiness.retries"),
    ("name-uppercase", "/apps/2/pods/0/name", S("Bad_Name"), S("w"), "apps[2].pods[0].name"),
]


def set_ptr(doc, ptr, v):
    parent, last = ptr.rsplit("/", 1)
    p = doc
    if parent:
        for part in parent.split("/")[1:]:
            p = p[int(part)] if isinstance(p, list) else p[part]
    if isinstance(p, dict):
        if v is None:
            p.pop(last, None)
        else:
            p[last] = v
    else:
        if last == "-":
            p.append(v)
        elif v is None:
            p.pop(int(last))
        else:
            p[int(last)] = v


def edit(base, edits):
    d = copy.deepcopy(base)
    for ptr, v in edits:
        set_ptr(d, ptr, v)
    return d


def api(method, path, body=None):
    ctx = ssl.create_default_context(cafile=os.environ["NCA_CA"])
    ctx.check_hostname = False
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(f"https://{HOST}:7400{path}", data=data, method=method)
    req.add_header("Authorization", "Bearer " + os.environ["NCA_TOKEN"])
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def items(path):
    out, cursor = [], ""
    while True:
        code, text = api("GET", path + (("&" if "?" in path else "?") + "limit=1000"
                                        + (f"&after={cursor}" if cursor else "")))
        try:
            d = json.loads(text)
        except ValueError:
            return text
        out += d.get("items", [])
        cursor = d.get("next") or ""
        if not cursor:
            return out


def containers():
    res = {}
    for m in ("m1", "m2", "m3"):
        p = subprocess.run(["docker", "exec", f"{PREFIX}-{m}", "docker", "ps", "-a", "-q", "--filter", "label=nca.alloc"],
                           capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        res[m] = sorted(p.stdout.split())
    return res


def snapshot():
    s = {}
    code, t = api("GET", "/v1/status")
    s["status_revision"] = json.loads(t).get("revision") if code == 200 else t
    s["blueprint"] = api("GET", "/v1/blueprint")[1]
    apps = items("/v1/apps")
    s["apps"] = apps
    for p in ["/v1/cells", "/v1/registries", "/v1/secrets", "/v1/blueprint/history", "/v1/webhooks", "/v1/autoscaling",
              "/v1/connections"]:
        s[p] = items(p)
    for a in apps if isinstance(apps, list) else []:
        for k in ["pods", "volumes", "routes", "jobs", "crons", "connections"]:
            s[f"/v1/apps/{a['name']}/{k}"] = items(f"/v1/apps/{a['name']}/{k}")
    ev = items("/v1/events?cursor=0")
    keep = ("blueprint.", "app.created", "app.updated", "app.deleted", "cell.", "route.created", "route.deleted")
    s["events"] = sum(1 for e in ev if isinstance(e, dict) and str(e.get("type", "")).startswith(keep)) if isinstance(ev, list) else ev
    s["containers"] = containers()
    return json.dumps(s, sort_keys=True, default=str)


def cli(*args):
    p = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m1", "nca", "--json", *args], capture_output=True, text=True,
                       timeout=180, stdin=subprocess.DEVNULL)
    return p.returncode, (p.stdout + p.stderr).strip().replace("\n", " ")[:600]


def put_file(doc, name):
    subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m1", "sh", "-c", f"mkdir -p /tmp/e010 && cat > /tmp/e010/{name}.json"],
                   input=json.dumps(doc), text=True, capture_output=True, timeout=60)
    return f"/tmp/e010/{name}.json"


def stable():
    prev = snapshot()
    for _ in range(20):
        time.sleep(1.5)
        cur = snapshot()
        if cur == prev:
            return cur
        prev = cur
    return prev


def one(cid, bad, twin, expects, out):
    before = stable()
    f = put_file(bad, cid)
    arc, aout = cli("blueprint", "apply", f)
    prc, pout = cli("blueprint", "plan", f)
    code, ptext = api("PUT", "/v1/blueprint", bad)
    after = snapshot()
    problems = []
    for what, rc, text in (("apply", arc, aout), ("plan", prc, pout)):
        if rc == 0 or "invalid" not in text.lower():
            problems.append(f"{what} rc={rc} {text[:200]}")
        else:
            for e in expects:
                if e not in text:
                    problems.append(f"{what} lacks {e!r}: {text[:200]}")
    if code != 400 or "invalid" not in ptext.lower() or not all(e in ptext for e in expects):
        problems.append(f"PUT {code} {ptext[:200]}")
    if before != after:
        keys = [k for k in json.loads(before) if json.loads(before)[k] != json.loads(after)[k]]
        problems.append(f"state changed: {keys}")
    tf = put_file(twin, cid + "-twin")
    trc, tout = cli("blueprint", "plan", tf)
    trc2, tout2 = cli("blueprint", "apply", tf)
    if trc or trc2:
        problems.append(f"twin plan rc={trc} apply rc={trc2}: {tout[:150]} {tout2[:150]}")
    row = {"id": cid, "ok": not problems, "apply_rc": arc, "plan_rc": prc, "put_status": code,
           "apply_out": aout[:220], "problems": problems, "twin_rc": [trc, trc2]}
    out.write(json.dumps(row) + "\n")
    out.flush()
    print(("OK  " if not problems else "BAD ") + cid, flush=True)
    return not problems


def main():
    out = open(sys.argv[1], "w")
    for k, v in (("regpw", "x"), ("apitoken", "y")):
        subprocess.run(["docker", "exec", "-i", f"{PREFIX}-m1", "nca", "secret", "set", k], input=v,
                       text=True, capture_output=True)
    b = BASE
    f = put_file(b, "base")
    rc, o = cli("blueprint", "apply", f)
    print("base apply", rc, o[:300], flush=True)
    if rc:
        sys.exit(2)
    time.sleep(20)
    results = []
    for cid, ptr, bad, good, expect in CASES:
        results.append(one(cid, edit(b, [(ptr, bad)]), edit(b, [(ptr, good)]), [expect], out))
    five = edit(b, [("/apps/0/pods/0/readiness/interval", "10x"), ("/apps/0/jobs/0/timeout", "0s"),
                    ("/apps/0/volumes/0/size", "8GB2"), ("/apps/0/crons/0/schedule", "0 0 30 2 *"),
                    ("/apps/2/pods/0/bogus", 1)])
    results.append(one("five-defects", five, b, ["apps[0].pods[0].readiness.interval", "apps[0].jobs[0].timeout",
                                                   "apps[0].volumes[0].size", "apps[0].crons[0].schedule",
                                                   "apps[2].pods[0].bogus"], out))
    print(f"SUMMARY total={len(results)} ok={sum(results)} bad={len(results) - sum(results)}")


main()
