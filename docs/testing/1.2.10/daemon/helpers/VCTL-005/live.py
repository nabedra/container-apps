"""VCTL-005 traffic driver adapted from VCTL-003 with voter failover."""
import concurrent.futures
import http.client
import json
import os
import subprocess
import sys
import threading
import time
import uuid

from nabedra_container_apps import App


clock = time.monotonic
start = clock()
failed = []
lock = threading.Lock()
subnet = os.environ["LIVE_SUBNET_PREFIX"]
prefix = os.environ["LIVE_PREFIX"]
image = sys.argv[1]
admin = ingress = "A"
domain = "probe.vctl005.test"
addresses = {alias: f"{subnet}.{11+i}" for i, alias in enumerate("ABCDEFGHIJ")}
key = None
stop = threading.Event()


def elapsed(t):
    return round(clock() - t, 3)


def record(step, ok=True, **details):
    with lock:
        if not ok:
            failed.append(step)
        print(json.dumps(dict(t=elapsed(start), step=step, ok=bool(ok), **details)), flush=True)


def mx(alias, *args, data="", timeout=30, check=True):
    name = f"{prefix}-m{ord(alias)-64}"
    result = subprocess.run(["docker", "exec", "-i", name, *args], input=data, text=True,
                            timeout=timeout, capture_output=True)
    if check and result.returncode:
        # Never pass subprocess output or invocation to the record.
        reason = next((s for s in ("conflict", "invalid", "forbidden", "unavailable", "unauthenticated", "missing",
                                   "configuration", "timeout", "machine", "permission", "checksum")
                       if s in result.stderr.lower() + result.stdout.lower()), "other")
        raise RuntimeError(f"{alias} {args[0]} exit {result.returncode} ({reason})")
    return result


def cli(alias, *args, **kw):
    result = mx(alias, "nca", "--context", "local", "--json", *args, **kw)
    return json.loads(result.stdout or "null")


def wait(description, fn, deadline):
    while clock() < deadline:
        try:
            if result := fn():
                return result
        except (OSError, RuntimeError, http.client.HTTPException):
            pass
        time.sleep(0.25)
    raise RuntimeError("deadline " + description)


def request_api(path, body=None, host=None, idem=None):
    conn = http.client.HTTPSConnection(addresses[host or admin], 7400,
                                      context=key.tls_context(), timeout=6)
    headers = {"Authorization": "Bearer " + key.bearer(), "X-NCA-API-Version": "3",
               "Accept": "application/json", "Connection": "close"}
    if body is not None:
        headers.update({"Content-Type": "application/json", "Idempotency-Key": idem or str(uuid.uuid4())})
    try:
        conn.request("GET" if body is None else "POST", "/v3/" + path,
                     None if body is None else json.dumps(body), headers)
        reply = conn.getresponse()
        obj = json.loads(reply.read())
        if not 200 <= reply.status < 300:
            raise RuntimeError(f"{path.split('/')[0]} HTTP {reply.status}")
        return obj
    finally:
        conn.close()


def api(path, body=None, host=None, idem=None):
    if host:
        return request_api(path, body, host, idem)
    idem = idem or str(uuid.uuid4())
    for a in "ABC":
        try:
            return request_api(path, body, a, idem)
        except (OSError, RuntimeError, http.client.HTTPException) as exc:
            if " HTTP 4" in str(exc) or a == "C":
                raise


def machines(rows=None):
    if rows is None:
        rows = api("machines")
    lookup = {ip + ":7400": alias for alias, ip in addresses.items()}
    return {lookup[m["address"]]: m for m in rows["items"]}


def get_route(a, host):
    conn = http.client.HTTPConnection(addresses[a], 80, timeout=4)
    try:
        conn.request("GET", "/", headers={"Host": host, "Connection": "close"})
        reply = conn.getresponse()
        return reply.status if reply.read().strip() == b"ok" else -1
    except (OSError, http.client.HTTPException):
        return 0
    finally:
        conn.close()


def deploy(name, **options):
    t = clock()
    app = App(name, image=image, port=8080, scale=1, reserved_cpu=0.05, reserved_memory="32Mi",
              max_memory="64Mi", stop_timeout="1s",
              command=["sh", "-c", "echo ok >/tmp/index.html; exec httpd -f -p 8080 -h /tmp"],
              **options)
    body = {"resources": [{"kind": "app", "spec": app.to_dict()}]}
    idem = str(uuid.uuid4())
    state = "unavailable"
    while clock() - t < 90:
        try:
            if state == "unavailable":
                deployment = api("deploy", body, idem=idem)
                state = "submitted"
            state = api("deployments/" + deployment["id"])["state"]
            if state in ("ready", "failed", "superseded", "stopped"):
                break
        except (OSError, http.client.HTTPException, RuntimeError) as e:
            if type(e) is RuntimeError and " HTTP 4" in str(e):
                state = str(e)
                break
        time.sleep(0.3)
    seconds = elapsed(t)
    record("deploy", state == "ready" and seconds <= 90, app=name, at=round(t-start, 3),
           state=state, seconds=seconds)
    return state == "ready"


def traffic():
    base = clock()
    jobs = []
    with concurrent.futures.ThreadPoolExecutor(16) as pool:
        def request(n, a, dest):
            delta = elapsed(base + n)
            status = get_route(a, dest)
            record("GET", status == 200 and delta < 1, n=n, delay=delta, via=a, route=dest, http=status)

        n = 0
        while not stop.wait(max(0, base + n - clock())):
            jobs.append(pool.submit(request, n, ingress, domain))
            if n % 10 == 0:
                jobs.append(pool.submit(deploy, f"change-{n//10}"))
            n += 1
        record("traffic", n > 0 and all(job.exception() is None for job in jobs), gets=n,
               deploys=(n + 9) // 10)


def sql(alias, db, query):
    return mx(alias, "sqlite3", "-readonly", f"/var/lib/nca/{db}.db",
              ".timeout 1500", query).stdout.strip()
