#!/usr/bin/env python3
"""COR-006: steps 2, 3, 5 and 8 of the live check, on 1.2.2, run inside the client container.

    live client m2 python3 - PHASE < steps.py        PHASE: s2 | s3 | s5 | s8 | again

(``live client`` sets NCA_ENDPOINT, NCA_API_KEY and NCA_FIXTURE_IMAGE and runs the SDK from /sdk/src. The key is never
printed.) One line per step, ``STEP <n> <name>: PASS|FAIL <detail>``; the process exits 1 when a step fails. Routes
use ``https="internal"`` only: the proxy of each ingress machine issues from its own local CA and no name ever reaches
a certificate authority. The routes are read over TLS with the name as SNI and without checking the certificate
(each ingress machine has its own root); that the handshake completes is part of the check.

Names of the plan's live check (plans/1.0.0.md, "Live check") on 1.2.2:
  step 2  deploy a web app (two replicas, spread, a route) and a seed-plus-workers app: ``olap-seed`` and
          ``olap-worker``, the worker with ``connects_to=["olap-seed"]``. ``depends_on`` and the drain hook do not exist
          in 1.2.2 (the SDK has neither): left out and named in the note.
  step 3  a worker pod reaches the seed on another machine by DNS name (olap-seed.internal); an app without
          ``connects_to`` (``outsider``) is refused.
  step 5  scale the web app 2 -> 3 -> 2 by redeploy, then roll it to a new image.
  step 8  a manual job runs, a scheduled job fires, a webhook receiver gets signed deliveries, a secret reaches the
          container environment and is in no declaration.
"""
import hashlib
import http.client
import json
import os
import secrets
import socket
import ssl
import sys
import time

from nabedra_container_apps import App, Cluster, Job, Route, Secret, Webhook

PHASE = sys.argv[1]
ENDPOINT = os.environ["NCA_ENDPOINT"]
SUB = ENDPOINT.split("//")[1].rsplit(".", 1)[0]  # 172.31.254
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]  # <sub>.29:5000/live/busybox:stable
IMAGE2 = IMAGE.rsplit(":", 1)[0] + ":v2"  # pushed by run.sh: busybox plus one label, so another digest
INGRESS = [f"{SUB}.11", f"{SUB}.12"]
RECEIVER = f"https://{SUB}.32:8443/hook"
SMALL = dict(reserved_cpu=0.1, reserved_memory="64Mi")
FAILED = []
T0 = time.monotonic()


def say(*a):
    print(f"{time.monotonic() - T0:7.1f}s", *a, flush=True)


def machine(mid):
    return "m" + str(int(mid)) if mid else "-"


def step(n, name):
    def deco(fn):
        def run(*a):
            try:
                detail = fn(*a)
                print(f"STEP {n} {name}: PASS {detail}", flush=True)
                return True
            except Exception as e:  # noqa: BLE001
                FAILED.append(n)
                print(f"STEP {n} {name}: FAIL {type(e).__name__}: {e}", flush=True)
                return False
        return run
    return deco


def until(what, fn, timeout=120, every=2):
    end = time.monotonic() + timeout
    last = None
    while time.monotonic() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            last = e
        time.sleep(every)
    raise AssertionError(f"{what}: not true after {timeout} s" + (f" (last error {last})" if last else ""))


def get(ip, host, path="/", timeout=5):
    """GET https://host/path through the ingress at ip (SNI host, certificate not verified); (status, body)."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPConnection(ip, 443, timeout=timeout)
    conn.sock = ctx.wrap_socket(socket.create_connection((ip, 443), timeout), server_hostname=host)
    try:
        conn.request("GET", path, headers={"Host": host})
        r = conn.getresponse()
        return r.status, r.read().decode("utf-8", "replace").strip()
    finally:
        conn.close()


def routes_answer(host, needle=None, path="/"):
    out = {}
    for ip in INGRESS:
        status, body = get(ip, host, path)
        assert status == 200, f"{host} via {ip}: HTTP {status}"
        if needle:
            assert needle in body, f"{host} via {ip}: {body!r} lacks {needle!r}"
        out[ip] = body
    return out


COMMAND_WEB = ("mkdir -p /www && echo web-$VER-$(hostname) > /www/index.html && "
               "echo out-$VER && echo err-$VER >&2 && exec httpd -f -p 8080 -h /www")
COMMAND_SEED = ("mkdir -p /www/cgi-bin && : > /www/seen && echo seed-$(hostname) > /www/index.html && "
                "printf '#!/bin/sh\\necho Content-type: text/plain\\necho\\necho seed-$(hostname)\\necho $REMOTE_ADDR >> /www/seen\\n' "
                "> /www/cgi-bin/who && chmod +x /www/cgi-bin/who && exec httpd -f -p 8080 -h /www")
COMMAND_PEER = ("mkdir -p /www && hostname > /www/me && echo none > /www/peer && httpd -p 8080 -h /www && "
                "while true; do if wget -q -T 3 -O /www/peer.tmp http://olap-seed.internal:8080/cgi-bin/who; then "
                "mv /www/peer.tmp /www/peer; else echo refused > /www/peer; fi; sleep 2; done")
COMMAND_SECRET = ("mkdir -p /www && echo \"$LIVE_SECRET\" | sha256sum | cut -c1-64 > /www/secret && "
                  "exec httpd -f -p 8080 -h /www")


def web(scale, ver, image=None):
    return App("web", image=image or IMAGE, command=["sh", "-c", COMMAND_WEB], env={"VER": ver}, port=8080,
               health="/", scale=scale, routes=[Route("web.live.test", https="internal")], labels={"live": "true"},
               **SMALL)


def seed():
    return App("olap-seed", image=IMAGE, command=["sh", "-c", COMMAND_SEED], port=8080, health="/", scale=1,
               routes=[Route("olap-seed.live.test", https="internal")], **SMALL)


def worker():
    return App("olap-worker", image=IMAGE, command=["sh", "-c", COMMAND_PEER], port=8080, health="/peer", scale=2,
               connects_to=["olap-seed"], routes=[Route("olap-worker.live.test", https="internal")], **SMALL)


def outsider():
    return App("outsider", image=IMAGE, command=["sh", "-c", COMMAND_PEER], port=8080, health="/peer", scale=1,
               routes=[Route("outsider.live.test", https="internal")], **SMALL)


def pods_of(c, app):
    return [p for p in c.apps.pods(app) if p.state in ("running", "ready", "starting", "pending")] or c.apps.pods(app)


def placement(c, app):
    return sorted(machine(p.machine_id) for p in c.apps.pods(app) if p.ready)


# ------------------------------------------------------------------------------------------------ the steps
@step(2, "deploy")
def s2(c):
    d = c.deploy(web(2, "1"), seed(), worker(), outsider())
    d.wait_ready(timeout="300s")
    place = {a: placement(c, a) for a in ("web", "olap-seed", "olap-worker", "outsider")}
    assert len(place["web"]) == 2 and len(set(place["web"])) == 2, f"web is not spread over two machines: {place['web']}"
    assert len(place["olap-seed"]) == 1 and len(place["olap-worker"]) == 2, place
    seen = until("web answers through both ingress machines", lambda: routes_answer("web.live.test", "web-1-"), 90)
    return f"web on {place['web']} answers via {sorted(seen)}; olap-seed on {place['olap-seed']}, olap-worker on {place['olap-worker']}, outsider on {place['outsider']}"


@step(3, "dns-and-policy")
def s3(c):
    seed_pods = [p for p in c.apps.pods("olap-seed") if p.ready]
    seed_machine = machine(seed_pods[0].machine_id)
    workers = [p for p in c.apps.pods("olap-worker") if p.ready]
    out = [p for p in c.apps.pods("outsider") if p.ready]
    want = sorted(a for p in workers for a in p.addresses)
    refused = sorted(a for p in out for a in p.addresses)

    def seen():
        # every request the seed has served, by the address it saw (the seed's own log, read through its route); the
        # busybox server writes an IPv4 client as [::ffff:a.b.c.d]
        return sorted({a.strip("[]").removeprefix("::ffff:") for a in get(INGRESS[0], "olap-seed.live.test", "/seen")[1].split()})

    until("both worker addresses in the seed's log", lambda: all(a in seen() for a in want), 90)
    got = seen()
    assert not any(a in got for a in refused), f"the outsider {refused} reached the seed: {got}"
    cross = [machine(p.machine_id) for p in workers if machine(p.machine_id) != seed_machine]
    assert cross, f"no worker on a machine other than the seed's {seed_machine}"
    peer = get(INGRESS[0], "olap-worker.live.test", "/peer")[1]
    assert peer.startswith("seed-"), peer
    until("outsider reports refused", lambda: get(INGRESS[1], "outsider.live.test", "/peer")[1] == "refused", 60)
    return (f"seed on {seed_machine} saw {got}; workers {[(machine(p.machine_id), p.addresses) for p in workers]} "
            f"(one on another machine: {cross}); a worker's own report {peer!r}; outsider {refused} (no connects_to) "
            f"never reached the seed and reports 'refused'")


@step(5, "scale-and-update")
def s5(c):
    log = []
    stop = {"fail": 0, "ok": 0}
    c.deploy(web(3, "1")).wait_ready(timeout="300s")
    until("3 web pods ready", lambda: c.apps.status("web").ready_pods == 3, 90)
    log.append(f"scale 3: {placement(c, 'web')}")
    c.deploy(web(2, "1")).wait_ready(timeout="300s")
    until("2 web pods ready", lambda: c.apps.status("web").ready_pods == 2 and len(placement(c, "web")) == 2, 90)
    log.append(f"scale 2: {placement(c, 'web')}")
    # rolling update to a new image (another digest); count failed requests while it rolls
    g0 = c.apps.status("web").generation
    images0 = sorted({p.image for p in c.apps.pods("web") if p.ready})
    d = c.deploy(web(2, "1", image=IMAGE2))
    end = time.monotonic() + 240
    while time.monotonic() < end:
        for ip in INGRESS:
            try:
                st, _ = get(ip, "web.live.test", timeout=3)
                stop["ok" if st == 200 else "fail"] += 1
            except Exception:  # noqa: BLE001
                stop["fail"] += 1
        try:
            if d.wait_ready(timeout="2s"):
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    d.wait_ready(timeout="60s")
    pods = [p for p in c.apps.pods("web") if p.ready]
    g1 = c.apps.status("web").generation
    images1 = sorted({p.image for p in pods})
    assert len(pods) == 2 and g1 > g0 and all(p.generation == g1 for p in pods) and images1 != images0, (g0, g1, images0, images1)
    routes_answer("web.live.test", "web-1-")
    log.append(f"rolled generation {g0} -> {g1}, image {images0} -> {images1}, on {placement(c, 'web')}; "
               f"requests during the roll: ok {stop['ok']} failed {stop['fail']}")
    return "; ".join(log)


@step(8, "job-cron-webhook-secret")
def s8(c):
    detail = []
    hook_secret = open("/signals/hook_secret").read().strip()
    app_secret = secrets.token_hex(16)
    c.secrets.set("hook-key", hook_secret)
    c.secrets.set("live-secret", app_secret)
    report = Job("report", image=IMAGE, command=["sh", "-c", "echo job-ran-$(hostname)"], **SMALL)
    tick = Job("tick", image=IMAGE, command=["sh", "-c", "echo tick-ran"], schedule="* * * * *", **SMALL)
    hook = Webhook("hook", url=RECEIVER, events=["app.*", "run.*"], secret=Secret("hook-key"))
    client = App("client", image=IMAGE, command=["sh", "-c", COMMAND_SECRET], port=8080, health="/secret",
                 env={"LIVE_SECRET": Secret("live-secret")}, routes=[Route("client.live.test", https="internal")], **SMALL)
    c.deploy(report, tick, hook, client).wait_ready(timeout="300s")
    run = c.jobs.run("report")
    done = c.jobs.runs.wait(run.id, timeout="120s")
    assert done.state == "succeeded", f"job run state {done.state}"
    text = "\n".join(line.message for line in c.jobs.runs.logs(run.id))
    assert "job-ran-" in text, f"job log {text!r}"
    detail.append(f"job run {done.state}, log {text.strip()!r}")
    want = hashlib.sha256((app_secret + "\n").encode()).hexdigest()
    got = until("secret reaches the app", lambda: get(INGRESS[0], "client.live.test", "/secret")[1] == want, 90)
    detail.append("secret reaches the container environment (sha256 of the value served by the app equals the value's)")
    for res in (c.apps.get("client"), c.apps.get("web")):
        dump = json.dumps(res.to_dict() if hasattr(res, "to_dict") else str(res))
        assert app_secret not in dump, "the secret's value is in a declaration"
    detail.append("the value is in no declaration read back")
    # a scheduled job fires: a run of "tick" that this deploy did not start
    first = until("a scheduled run of tick", lambda: [r for r in c.jobs.runs.list(job_id="tick")
                                                      if r.state in ("succeeded", "failed")], 200, every=5)
    assert first[0].state == "succeeded", f"scheduled run {first[0].state}"
    detail.append(f"scheduled job fired: {len(first)} finished run(s), first {first[0].state} (trigger {first[0].trigger})")
    assert first[0].trigger != "manual", first[0].trigger
    # the webhook receiver (a container on the subnet) logs the signed deliveries; run.sh and analyse.py verify them
    time.sleep(10)
    deliveries = c.webhooks.deliveries("hook", limit=50)
    detail.append("webhook deliveries by state: " + json.dumps({s: sum(1 for d in deliveries if d.state == s)
                                                                for s in {d.state for d in deliveries}}))
    return "; ".join(detail)


@step("R", "recheck")
def again(c):
    out = []
    for a in ("web", "olap-seed", "olap-worker", "outsider", "client"):
        s = c.apps.status(a)
        assert s.state == "ready", f"{a}: {s.state} {s.message}"
        out.append(f"{a} {s.ready_pods}/{s.desired_pods}")
    until("web and client answer through both ingress machines",
          lambda: routes_answer("web.live.test", "web-1-") and routes_answer("client.live.test", path="/secret"), 60)
    return "; ".join(out) + "; web and client answer through both ingress machines"


def main():
    with Cluster.from_env() as c:
        {"s2": s2, "s3": s3, "s5": s5, "s8": s8, "again": again}[PHASE](c)
    sys.exit(1 if FAILED else 0)


main()
