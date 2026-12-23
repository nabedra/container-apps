#!/usr/bin/env python3
"""VZERO-001 followed by VZERO-002: the live check of 1.2.2 sleep and wake.

  python3 scripts/live/vzero.py NCA_BIN OUTDIR [--bootstrap-only]

NCA_BIN is the Linux `nca` binary installed on three Docker machines (scripts/live/vzero.sh, built on
scripts/live/lib.sh): m1 (`nca setup`: controller and ingress), m2 (worker, ingress), m3 (worker, no
ingress). The workload is scripts/live/vzero_server.py in python:3.11-alpine, loaded into every machine
before any wake is timed. The real daemon and the real proxy (Caddy and CoreDNS) run on every machine.

OUTDIR gets `results.json` (one entry per observation: record, name, expected, observed, verdict),
`transcript.txt` (every command, API answer, request and observation with its UTC time), the daemon's wake-call
and warning lines of each machine, Caddy's rendered configuration and the pod samples. No API key or join
token is written to OUTDIR. Exit status: 0 when no observation failed, 1 otherwise, 2 when the machines did not
come up.

--only-burst runs only the 20-request burst of VZERO-001 (one app, deployed and let to sleep first) and a short
confirmation (one GET through each ingress machine from zero pods, then zero pods again), and keeps the full
journal of both ingress machines, Caddy's log, the wake calls and the per-request answers of the burst.

--bootstrap-only brings up the machines, deploys one request-woken app and sends one request through each
ingress machine, then tears everything down.

Observations are independent: an exception or a failed answer is one failed observation, never the end of the
run. The cluster is always torn down at the end (only the prefix's own containers, volumes and network).
"""

import argparse
import datetime
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 7))  # this copy lives under docs/testing/1.2.5
LIVE = os.path.join(ROOT, "scripts", "live")
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.246")
PREFIX = os.environ.get("LIVE_PREFIX", "nca-vzero")
IPS = {"m1": f"{SUBNET}.11", "m2": f"{SUBNET}.12", "m3": f"{SUBNET}.13"}
INGRESS = ("m1", "m2")  # m1 controller, m2 worker
DOMAIN = "vzero.test"
IMAGE = os.environ.get("VZERO_IMAGE", "python:3.11-alpine")
COOLDOWN = "30s"
PROBE = "vzero-probe-7f3a"
with open(os.path.join(LIVE, "vzero_server.py")) as _f:
    SERVER_CODE = _f.read()


def utc(t=None):
    t = time.time() if t is None else t
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


# ── transcript, results, redaction ────────────────────────────────────────────────────────────

class Out:
    def __init__(self, outdir, work):
        self.outdir, self.work = outdir, work
        self.results = []
        self.secrets = set()
        self.t = open(os.path.join(outdir, "transcript.txt"), "w", buffering=1)
        self.lock = threading.Lock()

    def redact(self, text):
        for s in self.secrets:
            if s:
                text = text.replace(s, "[redacted]")
        return re.sub(r"ncaj_[A-Za-z0-9._~+/=-]+", "[token]", text)

    def say(self, text):
        with self.lock:
            self.t.write(f"{utc()} {self.redact(str(text))}\n")

    def obs(self, record, name, expected, observed, verdict):
        assert verdict in ("pass", "fail", "info")
        self.results.append({"record": record, "name": name, "expected": expected, "observed": observed, "verdict": verdict})
        self.say(f"OBS {verdict.upper():4} {record} {name}: expected {expected} | observed {observed}")

    def check(self, record, name, fn):
        """fn() returns (expected, observed, ok) or (expected, observed, ok, 'info'); an exception is a failed observation."""
        try:
            r = fn()
            expected, observed, ok = r[:3]
            verdict = r[3] if len(r) > 3 else ("pass" if ok else "fail")
            self.obs(record, name, expected, observed, verdict)
        except Exception as e:  # noqa: BLE001 - one observation never stops the others
            self.say(traceback.format_exc())
            self.obs(record, name, "(observation completes)", f"{type(e).__name__}: {e}", "fail")


# ── HTTP through the ingress machines ─────────────────────────────────────────────────────────

class Resp:
    def __init__(self, status=None, headers=None, body=b"", t0=0.0, t1=0.0, error=None):
        self.status, self.headers, self.body, self.t0, self.t1, self.error = status, headers or {}, body, t0, t1, error

    @property
    def secs(self):
        return self.t1 - self.t0

    def json(self):
        try:
            return json.loads(self.body.decode())
        except ValueError:
            return None

    def short(self):
        j = self.json()
        shown = ({k: j.get(k) for k in ("method", "path", "probe", "body_sha256", "body_len", "env", "pod", "held")}
                 if isinstance(j, dict) else self.body[:80].decode("latin-1"))
        ra = self.headers.get("retry-after")
        return f"status {self.status} in {self.secs:.2f} s{f' retry-after {ra}' if ra else ''}{f' error {self.error}' if self.error else ''} {shown}"


def route_host(app):
    return f"{app}.{DOMAIN}"


def request(ip, host, method="GET", path="/", body=None, headers=None, timeout=60.0, connected=None, barrier=None):
    t0 = time.time()
    c = http.client.HTTPConnection(ip, 80, timeout=timeout)
    try:
        if barrier is not None:
            c.connect()
            barrier.wait(30)
            t0 = time.time()
        h = {"Host": host, "X-Vzero-Probe": PROBE, **(headers or {})}
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        return Resp(r.status, {k.lower(): v for k, v in r.getheaders()}, data, t0, time.time())
    except Exception as e:  # noqa: BLE001
        return Resp(None, {}, b"", t0, time.time(), f"{type(e).__name__}: {e}"[:200])
    finally:
        c.close()


# ── the cluster: CLI, admin API, machines ──────────────────────────────────────────────────────

def _ctx():
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    c.check_hostname = False
    c.verify_mode = ssl.CERT_NONE
    return c


class Cluster:
    def __init__(self, out, nca_bin):
        self.out, self.nca_bin = out, nca_bin
        with open(os.path.join(out.work, "api_key")) as f:
            self.key = f.read().strip()
        out.secrets.add(self.key)
        self.env = {**os.environ, "HOME": os.path.join(out.work, "home")}
        self.ctx = _ctx()
        self.endpoint = f"https://{IPS['m1']}:7400"

    def nca(self, *args, timeout=240):
        cmd = [self.nca_bin, "--context", "vzero", "--json", *args]
        t = time.time()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=self.env)
            rc, so, se = p.returncode, p.stdout, p.stderr
        except subprocess.TimeoutExpired:
            rc, so, se = 124, "", f"timed out after {timeout} s"
        shown = " ".join(os.path.basename(a) if os.path.isabs(a) else a for a in args)
        self.out.say(f"$ nca --json {shown}  -> rc {rc} in {time.time() - t:.2f} s")
        if so.strip():
            self.out.say("  stdout: " + so.strip()[:2500])
        if se.strip():
            self.out.say("  stderr: " + se.strip()[:1500])
        return rc, so, se

    def api(self, method, path, body=None, quiet=False):
        data = None if body is None else json.dumps(body).encode()
        headers = {"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            headers["Idempotency-Key"] = uuid.uuid4().hex
        req = urllib.request.Request(self.endpoint + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=30) as r:
                status, text = r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode()
        except (urllib.error.URLError, OSError) as e:
            status, text = None, f"{type(e).__name__}: {e}"
        try:
            payload = json.loads(text) if text.strip() else None
        except ValueError:
            payload = text
        if not quiet:
            self.out.say(f"HTTP {method} {path} -> {status} {json.dumps(payload)[:1200] if not isinstance(payload, str) else payload[:300]}")
        return status, payload

    def pods(self, app, quiet=True):
        status, d = self.api("GET", f"/v3/apps/{app}/pods", quiet=quiet)
        if status != 200:
            return None
        return d.get("items", []) if isinstance(d, dict) else d

    def status(self, app, quiet=True):
        status, d = self.api("GET", f"/v3/apps/{app}/status", quiet=quiet)
        return d if status == 200 else None

    def deploy(self, apps, name, wait="240s"):
        path = os.path.join(self.out.work, f"deploy-{name}.json")
        with open(path, "w") as f:
            json.dump({"resources": [{"kind": "app", "spec": a} for a in apps]}, f)
        args = ["deploy", "-f", path] + (["--wait", wait] if wait else [])
        return self.nca(*args, timeout=300)

    # machine side
    @staticmethod
    def mx(m, *cmd, timeout=60, stdin=None):
        p = subprocess.run(["docker", "exec", "-i", f"{PREFIX}-{m}", *cmd], capture_output=True, text=True, timeout=timeout, input=stdin)
        return p.returncode, p.stdout, p.stderr

    def wake_lines(self, m):
        """The `wake call` lines of the daemon's journal on machine m (UTC ISO times)."""
        rc, so, _ = self.mx(m, "sh", "-c", "journalctl -u nca --no-pager -o short-iso | grep 'wake call' || true", timeout=120)
        return [l for l in so.splitlines() if l.strip()]

    def machines_active(self):
        rc, so, _ = self.nca("machines")
        try:
            items = json.loads(so)["items"]
        except (ValueError, KeyError):
            return None
        return {m.get("address", "").split(":")[0]: m.get("state", m.get("status")) for m in items}


def wait_for(fn, timeout, every=1.0):
    end = time.monotonic() + timeout
    while True:
        v = fn()
        if v:
            return v
        if time.monotonic() >= end:
            return None
        time.sleep(every)


class Sampler(threading.Thread):
    """Samples `apps.pods` of some apps every `interval` seconds: rows (t, n, [(id, state, ready, cpu)])."""

    def __init__(self, cl, apps, interval):
        super().__init__(daemon=True)
        self.cl, self.apps, self.interval = cl, list(apps), interval
        self.rows = {a: [] for a in self.apps}
        self.stop_flag = threading.Event()

    def run(self):
        while not self.stop_flag.is_set():
            for a in self.apps:
                t = time.time()
                items = self.cl.pods(a)
                if items is not None:
                    self.rows[a].append((t, len(items), [(f"{p.get('id')}@{p.get('created_at')}", p.get("state"), p.get("ready"), p.get("cpu_usage"), p.get("machine_id")) for p in items]))
            self.stop_flag.wait(self.interval)

    def stop(self):
        self.stop_flag.set()
        self.join(30)

    def window(self, app, lo, hi=None):
        hi = hi if hi is not None else time.time() + 1
        return [r for r in self.rows[app] if lo <= r[0] <= hi]


def counts(rows):
    return sorted({r[1] for r in rows})


def norm_id(x):
    """A machine id as an integer: `apps.pods` and `nca machines` write the same id differently."""
    try:
        return int(str(x), 16)
    except ValueError:
        return str(x)


# ── the apps ──────────────────────────────────────────────────────────────────────────────────

def app_dict(app, scale, routes=True, env=None, mode="ok", reserved_cpu=0.1, max_runtime=None, connects_to=None, health=True, max_cpu=None):
    sys.path.insert(0, os.path.join(ROOT, "sdk", "python", "src"))
    from nabedra_container_apps import App, Autoscale, Route

    if isinstance(scale, tuple):
        lo, hi, cooldown = scale
        scale = Autoscale(min=lo, max=hi, scale_down_cooldown=cooldown)
    spec = App(
        app, image=IMAGE, port=8080, health="/healthz" if health else None, reserved_cpu=reserved_cpu, max_cpu=max_cpu, reserved_memory="64Mi",
        scale=scale, command=["python", "-u", "-c", SERVER_CODE], env={"VZ_VALUE": env or "one", "VZ_MODE": mode},
        routes=[Route(route_host(app), https=False)] if routes else [], max_runtime=max_runtime, connects_to=connects_to,
    ).to_dict()
    # The object form of `image`: a string `image` is dropped by `v3::split_image` and the deploy is refused with
    # "image: required" (a product defect found by this check, reported in the evidence note).
    spec["image"] = {"ref": spec["image"]}
    return spec


# ── the observations ──────────────────────────────────────────────────────────────────────────

class Check:
    def __init__(self, out, cl):
        self.out, self.cl = out, cl
        self.fast = None  # the fast sampler of the apps under test
        self.slow = None  # vzmin1, the whole run
        self.wake_n = {m: 0 for m in INGRESS}
        self.burst_window = None  # (start, end) epoch seconds of the 20-request burst, for the journals
        self.t_start = time.time()

    def stage(self, record, name, fn):
        """A stage that raises is one failed observation; the next stage still runs."""
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            self.out.say(traceback.format_exc())
            self.out.obs(record, name, "(stage completes)", f"{type(e).__name__}: {e}", "fail")

    # -- helpers
    def new_wake_lines(self, m):
        lines = self.cl.wake_lines(m)
        new = lines[self.wake_n[m]:]
        self.wake_n[m] = len(lines)
        for l in new:
            self.out.say(f"  [{m} daemon] {l}")
        return new

    def pods_now(self, app):
        items = self.cl.pods(app) or []
        return items

    def wait_zero(self, app, timeout, since=None):
        """Seconds until `apps.pods` of app first lists no pod (polled every 0.5 s), or None."""
        since = since if since is not None else time.time()
        got = wait_for(lambda: self.cl.pods(app) == [], timeout, 0.5)
        return time.time() - since if got else None

    def sleeping_message(self, app, timeout=15):
        end = time.monotonic() + timeout
        st = None
        while time.monotonic() < end:
            st = self.cl.status(app)
            if st and "sleeping" in (st.get("message") or ""):
                return st
            time.sleep(0.5)
        return st

    def wake_request(self, m, app, method="GET", path="/", body=None, timeout=60.0, headers=None):
        r = request(IPS[m], route_host(app), method, path, body, {"X-Vzero-Probe": PROBE, **(headers or {})}, timeout=timeout)
        self.out.say(f"REQ {method} {path} via {m} to {route_host(app)} at {utc(r.t0)} -> {r.short()}")
        return r

    @staticmethod
    def served_intact(r, method, path, body):
        j = r.json()
        if r.status != 200 or not isinstance(j, dict):
            return False
        return (j.get("method") == method and j.get("path") == path and j.get("probe") == PROBE
                and j.get("body_sha256") == hashlib.sha256(body or b"").hexdigest() and j.get("body_len") == len(body or b""))

    # ──────────────────────────────────────────── VZERO-001
    def vzero001(self):
        o, cl = self.out, self.cl
        R = "VZERO-001"
        # 1. deploy and one pod
        t0 = time.time()
        rc, _, _ = cl.deploy([app_dict("vzweb", (0, 3, COOLDOWN))], "vzweb")
        t1 = time.time()
        self.t_vzweb_deploy = (t0, t1)
        pods = self.pods_now("vzweb")
        st = cl.status("vzweb")
        o.obs(R, "deploy: one pod runs", "deploy rc 0 and apps.pods lists one ready pod",
              f"rc {rc} after {t1 - t0:.1f} s; pods {[(p['id'], p['state'], p['ready'], p.get('machine_id')) for p in pods]}; status {({k: st.get(k) for k in ('desired_pods', 'ready_pods', 'state', 'message')} if st else None)}",
              "pass" if rc == 0 and len(pods) == 1 and pods[0].get("ready") else "fail")
        # the other apps while vzweb idles
        self.deploy_others()
        z = self.wait_zero("vzweb", 150, t0)
        o.obs(R, "deploy: the idle app reaches zero pods", "zero pods listed after the deploy, with no request",
              f"zero pods {z:.1f} s after the start of the deploy command ({z - (t1 - t0):.1f} s after it returned)" if z else "not at zero pods in 150 s",
              "pass" if z else "fail")

        # 2. GET and POST through each ingress machine, from zero pods each time
        body = os.urandom(1 << 20)
        for m in INGRESS:
            for method, path, payload in (("GET", f"/probe/{m}?q=1", None), ("POST", f"/upload/{m}", body)):
                zero = self.cl.pods("vzweb") == []
                before = self.pods_now("vzweb")
                r = self.wake_request(m, "vzweb", method, path, payload, timeout=90)
                pods = self.pods_now("vzweb")
                j = r.json() or {}
                new = self.new_wake_lines(m)
                o.obs(R, f"{method} through {m} from zero pods",
                      f"app at zero pods before; 200 from the pod with the same method, path, header and SHA-256 of the body; apps.pods lists one pod",
                      f"at zero before: {zero} ({len(before)} pods); {r.short()}; served intact {self.served_intact(r, method, path, payload)}; "
                      f"apps.pods after: {[(p['id'], p['state'], p['ready']) for p in pods]}; {len(new)} wake call line(s) on {m}",
                      "pass" if zero and self.served_intact(r, method, path, payload) and len(pods) == 1 else "fail")
                z = self.wait_zero("vzweb", 180, r.t1)
                o.obs(R, f"sleeps again after the {method} through {m}", "zero pods within 180 s of the response",
                      f"{z:.1f} s after the response" if z else "not at zero pods in 180 s", "info" if z else "fail")

        # 3. twenty requests at once from zero pods
        self.stage(R, "20 requests at once", self.burst)
        # 4. stopped, expired, scale=0; 5. a pod that never becomes ready (concurrently: each window is 30 s or more)
        self.stage(R, "stopped, expired, scale=0 and never-ready apps", self.no_start_block)
        # 6. fifty requests with a ready pod, then the ingress daemon stopped
        self.stage(R, "50 requests with a ready pod and the stopped ingress daemon", self.ready_pod_path)
        # 7. the two invalid deploys
        self.stage(R, "the two invalid deploys", self.invalid_deploys)
        # 8. redeploy the sleeping app with a changed environment variable
        self.stage(R, "redeploy with a changed environment variable", self.redeploy_env)
        # 9. control
        self.stage(R, "control min=1", self.control_min1)

    def deploy_others(self):
        o, cl = self.out, self.cl
        apps = [app_dict("vzmin1", (1, 2, COOLDOWN)),
                app_dict("vzstop", (0, 2, "5m")),
                app_dict("vzexp", (0, 2, "5m"), max_runtime="60s"),
                app_dict("vzzero", 0)]
        rc, _, _ = cl.deploy(apps, "others")
        o.say(f"deploy of vzmin1, vzstop, vzexp, vzzero: rc {rc}")
        self.slow = Sampler(cl, ["vzmin1"], 2.0)
        self.slow.start()
        rc2, _, _ = cl.deploy([app_dict("vzslow", (0, 1, COOLDOWN), mode="never-ready")], "vzslow", wait=None)
        o.say(f"deploy of vzslow (a pod that never becomes ready, no wait): rc {rc2}")
        rc3, _, _ = cl.nca("app", "stop", "vzstop")
        o.say(f"app stop vzstop: rc {rc3}")

    def burst(self):
        o, cl = self.out, self.cl
        R = "VZERO-001"
        zero = wait_for(lambda: cl.pods("vzweb") == [], 120, 1.0)
        samp = Sampler(cl, ["vzweb"], 0.1)
        samp.start()
        t0 = time.time()
        barrier = threading.Barrier(20)

        def one(i):
            m = INGRESS[i % 2]
            path = f"/burst/{i}"
            r = request(IPS[m], route_host("vzweb"), "GET", path, None, None, timeout=90, barrier=barrier)
            return i, m, path, r

        with ThreadPoolExecutor(20) as pool:
            res = list(pool.map(one, range(20)))
        time.sleep(3)
        samp.stop()
        for i, m, path, r in res:
            o.say(f"REQ burst {i} via {m} at {utc(r.t0)} -> {r.short()}")
        rows = samp.window("vzweb", t0)
        mx_pods = max([r[1] for r in rows], default=None)
        ids = sorted({p[0] for r in rows for p in r[2]})
        ok200 = sum(1 for _, _, _, r in res if r.status == 200)
        intact = sum(1 for _, _, path, r in res if self.served_intact(r, "GET", path, b""))
        pod_names = sorted({str((r.json() or {}).get("pod")) for _, _, _, r in res})
        wake_new = {m: self.new_wake_lines(m) for m in INGRESS}
        self.burst_window = (t0 - 2, time.time() + 2)
        # where the pod was placed, and when it first listed as ready (the machine ids are those of `nca machines`)
        names = self.machine_names()
        placed = sorted({names.get(norm_id(p[4]), f"id {p[4]}") for r in rows for p in r[2]})
        first_ready = next((r[0] for r in rows if any(p[2] for p in r[2])), None)
        non_hosting = [m for m in INGRESS if m not in placed]
        per = {}
        for _, m, _, r in res:
            per.setdefault(m, []).append(r)
        per_txt = "; ".join(
            f"{m}: statuses {sorted({r.status for r in rs})}, answer times {min(r.secs for r in rs):.2f} to {max(r.secs for r in rs):.2f} s" for m, rs in sorted(per.items()))
        calls = {m: [re.sub(r"^.*?wake call", "wake call", l) for l in wake_new[m]] for m in INGRESS}
        with open(os.path.join(o.outdir, "burst-requests.txt"), "w") as f:
            f.write("# i machine sent_at(UTC) status seconds retry_after pod\n")
            for i, m, path, r in sorted(res, key=lambda x: (x[1], x[3].t1)):
                f.write(f"{i} {m} {utc(r.t0)} {r.status} {r.secs:.3f} {r.headers.get('retry-after', '-')} {(r.json() or {}).get('pod')} {r.error or ''}\n")
        o.say(f"BURST pod placement {placed}; machines id->name {names}; first listed ready {utc(first_ready) if first_ready else None}; "
              f"ingress machines not hosting the pod {non_hosting}; {per_txt}")
        for m in INGRESS:
            for l in calls[m]:
                o.say(f"BURST wake call on {m}: {l}")
        o.obs(R, "20 requests at once from zero pods", "app at zero pods before; all 20 answered 200 and apps.pods never lists more than one pod",
              f"zero before: {bool(zero)}; {ok200}/20 answered 200, {intact}/20 intact; {len(rows)} samples of apps.pods every 0.1 s from {utc(t0)}: counts seen {counts(rows)}, maximum {mx_pods}; "
              f"pod ids seen {ids}; answering pods {pod_names}; slowest {max(r.secs for _, _, _, r in res):.2f} s; "
              f"pod placed on {placed}, first listed ready {utc(first_ready) if first_ready else None}, ingress machines not hosting it {non_hosting}; {per_txt}; "
              f"wake calls: " + ", ".join(f"{m} {len(calls[m])}" for m in INGRESS),
              "pass" if zero and ok200 == 20 and intact == 20 and mx_pods == 1 else "fail")
        samp.rows["vzweb"] and open(os.path.join(o.outdir, "burst-pod-samples.txt"), "w").write(
            "".join(f"{utc(t)} {n} {pods}\n" for t, n, pods in samp.rows["vzweb"]))

    def machine_names(self):
        """Machine id (as an integer) -> m1/m2/m3, from `nca machines` and the known addresses."""
        rc, so, _ = self.cl.nca("machines")
        names = {}
        try:
            for it in json.loads(so)["items"]:
                ip = it.get("address", "").split(":")[0]
                for m, a in IPS.items():
                    if a == ip:
                        names[norm_id(it.get("id"))] = m
        except (ValueError, KeyError):
            pass
        return names

    def confirm(self):
        """Short confirmation on the final binary, not a sentence of the record: one GET through each ingress machine
        from zero pods is answered 200 by the pod, and the app reaches zero pods again within 120 s with `sleeping`."""
        o, cl = self.out, self.cl
        R = "VZERO-001"
        z0 = self.wait_zero("vzweb", 180, time.time())
        o.say(f"CONFIRM: the app is at zero pods {z0 if z0 is None else round(z0, 1)} s after the end of the burst")
        for m in INGRESS:
            zero = cl.pods("vzweb") == []
            path = f"/confirm/{m}"
            r = self.wake_request(m, "vzweb", "GET", path, None, 90)
            pods = self.pods_now("vzweb")
            new = self.new_wake_lines(m)
            zt = self.wait_zero("vzweb", 150, r.t1)
            st = self.sleeping_message("vzweb")
            o.obs(R, f"confirmation: GET through {m} from zero pods, then zero pods again", "zero before; 200 from the pod, intact; one pod listed; zero pods within 120 s of the response with sleeping in apps.status",
                  f"zero before: {zero}; {r.short()}; intact {self.served_intact(r, 'GET', path, None)}; apps.pods right after: {[(p['id'], p['state'], p['ready'], p.get('machine_id')) for p in pods]}; "
                  f"wake call lines on {m}: {[re.sub(r'^.*?wake call', 'wake call', l) for l in new]}; "
                  + (f"zero pods {zt:.1f} s after the response; status message {(st or {}).get('message')!r}" if zt is not None else "not at zero pods in 150 s"),
                  "pass" if zero and self.served_intact(r, "GET", path, None) and len(pods) == 1 and zt is not None and zt <= 120 and "sleeping" in ((st or {}).get("message") or "") else "fail")

    def only_burst(self):
        """Deploy vzweb, wait for it to sleep, send the 20-request burst once, then the short confirmation."""
        o, cl = self.out, self.cl
        t0 = time.time()
        rc, _, _ = cl.deploy([app_dict("vzweb", (0, 3, COOLDOWN))], "vzweb")
        pods = self.pods_now("vzweb")
        o.obs("VZERO-001", "deploy: one pod runs", "deploy rc 0 and one ready pod", f"rc {rc} after {time.time() - t0:.1f} s; pods {[(p['id'], p['state'], p['ready'], p.get('machine_id')) for p in pods]}",
              "pass" if rc == 0 and len(pods) == 1 else "fail")
        z = self.wait_zero("vzweb", 150, t0)
        o.obs("VZERO-001", "the idle app reaches zero pods", "zero pods with no request", f"{z:.1f} s after the start of the deploy command" if z else "not at zero in 150 s", "pass" if z else "fail")
        self.stage("VZERO-001", "20 requests at once", self.burst)
        self.stage("VZERO-001", "confirmation", self.confirm)

    def only_ready(self):
        """The rerun of the 50-request step alone. First a diagnosis, informational and no sentence of the record:
        one request sent as soon as the last pod is listed `draining`. Then the step itself, unchanged."""
        o, cl = self.out, self.cl
        R = "VZERO-001"
        start = time.time()
        rc, _, _ = cl.deploy([app_dict("vzweb", (0, 3, COOLDOWN))], "vzweb")
        pods = self.pods_now("vzweb")
        o.obs(R, "deploy: one pod runs", "deploy rc 0 and one ready pod", f"rc {rc}; pods {[(p['id'], p['state'], p['ready'], p.get('machine_id')) for p in pods]}",
              "pass" if rc == 0 and len(pods) == 1 and pods[0].get("ready") else "fail")
        draining = wait_for(lambda: [p for p in (cl.pods("vzweb") or []) if p.get("state") == "draining"], 150, 0.2)
        seen = time.time()
        for m in INGRESS:
            self.new_wake_lines(m)
        samp = Sampler(cl, ["vzweb"], 0.5)
        samp.start()
        r = self.wake_request("m1", "vzweb", "GET", "/during-drain", None, 90)
        time.sleep(1)
        samp.stop()
        calls = {m: [re.sub(r"^.*?wake call", "wake call", l) for l in self.new_wake_lines(m)] for m in INGRESS}
        with open(os.path.join(o.outdir, "during-drain-pod-samples.txt"), "w") as f:
            f.write("".join(f"{utc(t)} {n} {[(p[0], p[1], p[2]) for p in ps]}\n" for t, n, ps in samp.rows["vzweb"]))
        changes, last = [], None
        for t, n, ps in samp.rows["vzweb"]:
            now = [(p[0], p[1]) for p in ps]
            if now != last:
                changes.append((utc(t), now))
                last = now
        o.obs(R, "diagnosis: a request while the last pod is draining", "not a sentence of the record: reported as it is",
              f"draining first listed {utc(seen)}: {bool(draining)}; request sent {utc(r.t0)} -> {r.short()}; pods as they changed: {changes}; wake calls {calls}", "info")
        self.stage(R, "50 requests with a ready pod and the stopped ingress daemon", self.ready_pod_path)
        self.burst_window = (start, time.time() + 2)  # keeps both ingress machines' whole journals

    def no_start_block(self):
        """vzstop (stopped), vzexp (max_runtime expired), vzzero (scale=0) and vzslow (never ready): one request each,
        sent at the same moment; pods of each polled for 45 s after it."""
        o, cl = self.out, self.cl
        R = "VZERO-001"
        pre = {}
        for a in ("vzstop", "vzexp", "vzzero", "vzslow"):
            pre[a] = {"pods": self.pods_now(a), "status": cl.status(a)}
        # vzexp must have expired, vzslow must be asleep (its pod never ready)
        wait_for(lambda: (cl.status("vzexp") or {}).get("reason") == "max_runtime" and cl.pods("vzexp") == [], 150, 2.0)
        wait_for(lambda: cl.pods("vzslow") == [], 150, 2.0)
        for a in ("vzstop", "vzexp", "vzzero", "vzslow"):
            pre[a] = {"pods": self.pods_now(a), "status": cl.status(a)}
            o.say(f"before the request: {a}: pods {len(pre[a]['pods'])}, status {json.dumps(pre[a]['status'])[:400]}")
        samp = Sampler(cl, ["vzstop", "vzexp", "vzzero", "vzslow"], 0.5)
        samp.start()
        t0 = time.time()
        apps = {"vzstop": "m1", "vzexp": "m1", "vzzero": "m1", "vzslow": "m1"}
        with ThreadPoolExecutor(4) as pool:
            futs = {a: pool.submit(self.wake_request, m, a, "GET", f"/{a}", None, 90) for a, m in apps.items()}
            # a second request through the other ingress machine to the three that must stay asleep, 15 s later
            time.sleep(15)
            futs2 = {a: pool.submit(self.wake_request, "m2", a, "GET", f"/{a}/second", None, 60) for a in ("vzstop", "vzexp", "vzzero")}
            resp = {a: f.result() for a, f in futs.items()}
            resp2 = {a: f.result() for a, f in futs2.items()}
        while time.time() - t0 < 45:
            time.sleep(1)
        samp.stop()
        open(os.path.join(o.outdir, "no-start-pod-samples.txt"), "w").write(
            "".join(f"{utc(t)} {a} {n} {pods}\n" for a in samp.rows for t, n, pods in samp.rows[a]))
        for m in INGRESS:
            self.new_wake_lines(m)
        for a, what in (("vzstop", "the stopped app"), ("vzexp", "the app whose max_runtime expired"), ("vzzero", "the app with scale=0")):
            r, r2 = resp[a], resp2[a]
            rows = samp.window(a, r.t0, t0 + 45)
            st = cl.status(a)
            ok = (pre[a]["pods"] == [] and r.status == 503 and r2.status == 503 and counts(rows) == [0])
            o.obs(R, f"{what}: 503 and nothing starts", "zero pods before; 503 for the request; no pod listed within 30 s (we watched 45 s)",
                  f"pods before {len(pre[a]['pods'])}; status before {({k: pre[a]['status'].get(k) for k in ('stopped', 'reason', 'state', 'message')} if pre[a]['status'] else None)}; "
                  f"request: {r.short()}; second request via m2 at +15 s: {r2.short()}; counts of apps.pods over {len(rows)} samples: {counts(rows)}; status after {({k: st.get(k) for k in ('stopped', 'reason', 'desired_pods')} if st else None)}",
                  "pass" if ok else "fail")
        a = "vzslow"
        r = resp[a]
        rows = samp.window(a, r.t0, t0 + 45)
        ra = r.headers.get("retry-after")
        within = 30.0 <= r.secs <= 40.0
        o.obs(R, "a pod that never becomes ready: 503 with Retry-After 5 between 30 and 40 s", "zero pods before; 503, Retry-After: 5, answered 30 to 40 s after the request was sent",
              f"pods before {len(pre[a]['pods'])}; {r.short()}; answered at {utc(r.t1)}, {r.secs:.2f} s after sent at {utc(r.t0)}; apps.pods over the 45 s: counts {counts(rows)} states {sorted({p[1] for row in rows for p in row[2]})}",
              "pass" if pre[a]["pods"] == [] and r.status == 503 and ra == "5" and within else "fail")

    def ready_pod_path(self):
        o, cl = self.out, self.cl
        R = "VZERO-001"
        settled = lambda p: p == [] or (p is not None and len(p) == 1 and p[0].get("ready"))
        if not wait_for(lambda: settled(cl.pods("vzweb")), 150, 0.5):
            o.say(f"vzweb neither asleep nor with one ready pod after 150 s: {cl.pods('vzweb')}")
        if cl.pods("vzweb") == []:
            r = self.wake_request("m1", "vzweb", "GET", "/prepare", None, 90)
            o.say(f"vzweb woken for the ready-pod steps: {r.short()}")
        pods = self.pods_now("vzweb")
        ready = len(pods) == 1 and pods[0].get("ready")
        time.sleep(1)
        for m in INGRESS:
            self.new_wake_lines(m)
        before = {m: self.wake_n[m] for m in INGRESS}
        t0 = time.time()
        results = []
        for i in range(50):
            m = INGRESS[i % 2]
            results.append((m, self.wake_request(m, "vzweb", "GET", f"/ready/{i}", None, 30)))
        t1 = time.time()
        counts_after = {m: len(cl.wake_lines(m)) for m in INGRESS}
        ok200 = sum(1 for _, r in results if r.status == 200)
        o.obs(R, "50 requests with one ready pod: no wake call", "one ready pod before; 50 answered 200; no new wake call line in either ingress daemon's log",
              f"ready pod before: {ready} ({[(p['id'], p['state'], p['ready']) for p in pods]}); {ok200}/50 answered 200 between {utc(t0)} and {utc(t1)}; wake call lines before {before}, after {counts_after}",
              "pass" if ready and ok200 == 50 and counts_after == before else "fail")
        # stop the ingress daemon on m2 (the daemon only; Caddy and CoreDNS keep running)
        m = "m2"
        ts = time.time()
        rc, so, se = cl.mx(m, "systemctl", "stop", "nca", timeout=120)
        o.say(f"systemctl stop nca on {m}: rc {rc} in {time.time() - ts:.1f} s {se.strip()[:200]}")
        _, active, _ = cl.mx(m, "systemctl", "is-active", "nca")
        _, caddy, _ = cl.mx(m, "docker", "ps", "--format", "{{.Names}} {{.Image}} {{.Status}}")
        o.say(f"daemon state on {m}: {active.strip()}; containers: {caddy.strip().replace(chr(10), ' | ')}")
        rs = []
        for i in range(6):
            rs.append(self.wake_request(m, "vzweb", "GET", f"/daemon-stopped/{i}", None, 30))
            time.sleep(2)
        ok = sum(1 for r in rs if r.status == 200 and (r.json() or {}).get("path") == f"/daemon-stopped/{rs.index(r)}")
        rc2, so2, se2 = cl.mx(m, "systemctl", "start", "nca", timeout=120)
        o.say(f"systemctl start nca on {m}: rc {rc2}")
        o.obs(R, "route served while the ingress daemon is stopped", "after systemctl stop nca on the ingress machine (Caddy and CoreDNS running), the route answers 200",
              f"daemon {active.strip()} after stop (rc {rc}); 6 requests through {m} over 10 s: statuses {[r.status for r in rs]}, served by pods {sorted({str((r.json() or {}).get('pod')) for r in rs})}; restart rc {rc2}",
              "pass" if active.strip() != "active" and ok == 6 else "fail")
        up = wait_for(lambda: (cl.machines_active() or {}).get(IPS[m]) == "active", 120, 3)
        o.say(f"{m} active again: {bool(up)} after {time.time() - ts:.0f} s since the stop")
        time.sleep(5)
        for mm in INGRESS:
            self.new_wake_lines(mm)

    def invalid_deploys(self):
        o, cl = self.out, self.cl
        R = "VZERO-001"
        a = app_dict("vzinv1", (0, 2, COOLDOWN))
        a["routes"] = []  # the SDK refuses this app itself; the daemon must too
        rc, so, se = cl.deploy([a], "vzinv1", wait=None)
        text = so + se
        o.obs(R, "Autoscale(min=0) with no route and no external total rule is refused", "refused as invalid at scale.min",
              f"rc {rc}; routes {a.get('routes')}; scale {json.dumps(a.get('scale'))[:200]}; answer {text.strip()[:600]}",
              "pass" if rc != 0 and "invalid" in text and "scale.min" in text else "fail")
        gone = (cl.status("vzinv1") is None)
        o.say(f"vzinv1 declared after the refusal: {not gone}")
        b = app_dict("vzinv2", 1, routes=False, connects_to=["vzweb"], health=False)
        rc, so, se = cl.deploy([b], "vzinv2", wait=None)
        text = so + se
        o.obs(R, "connects_to naming a request-woken app is refused", "refused as invalid, at connects_to",
              f"rc {rc}; connects_to {b.get('connects_to')}; answer {text.strip()[:600]}",
              "pass" if rc != 0 and "invalid" in text and "connects_to" in text else "fail")

    def redeploy_env(self):
        o, cl = self.out, self.cl
        R = "VZERO-001"
        z = wait_for(lambda: cl.pods("vzweb") == [], 150, 1.0)
        st0 = cl.status("vzweb")
        t0 = time.time()
        rc, _, _ = cl.deploy([app_dict("vzweb", (0, 3, COOLDOWN), env="two")], "vzweb-env")
        t1 = time.time()
        pods = self.pods_now("vzweb")
        r = self.wake_request("m1", "vzweb", "GET", "/env-check", None, 60)
        j = r.json() or {}
        _, envs, _ = cl.mx("m1", "sh", "-c", "for c in $(docker ps -q --filter label=nca.alloc); do docker inspect -f '{{.Name}} {{range .Config.Env}}{{println .}}{{end}}' $c | grep -E '^/|^VZ_VALUE'; done")
        for m in ("m2", "m3"):
            _, e2, _ = cl.mx(m, "sh", "-c", "for c in $(docker ps -q --filter label=nca.alloc); do docker inspect -f '{{.Name}} {{range .Config.Env}}{{println .}}{{end}}' $c | grep -E '^/|^VZ_VALUE'; done")
            envs += e2
        o.obs(R, "redeploy of the sleeping app with a changed environment variable", "app at zero pods before; one pod runs after the deploy, with VZ_VALUE=two",
              f"zero before: {bool(z)} (status {(st0 or {}).get('message')!r}); deploy rc {rc} in {t1 - t0:.1f} s; apps.pods after: {[(p['id'], p['state'], p['ready'], p.get('generation')) for p in pods]}; "
              f"the pod answers env={j.get('env')!r} ({r.short()}); pod environments on the machines: {envs.strip().replace(chr(10), ' ')}",
              "pass" if z and rc == 0 and len(pods) == 1 and j.get("env") == "two" else "fail")
        for m in INGRESS:
            self.new_wake_lines(m)

    def control_min1(self):
        o, cl = self.out, self.cl
        R = "VZERO-001"
        pods = self.pods_now("vzmin1")
        ready = len(pods) == 1 and pods[0].get("ready")
        obs = []
        for m in INGRESS:
            before = len(cl.wake_lines(m))
            r = self.wake_request(m, "vzmin1", "GET", f"/control/{m}", None, 30)
            after = len(cl.wake_lines(m))
            self.wake_n[m] = after
            obs.append((m, before, after, r))
        o.obs(R, "control: min=1 with one ready pod, first request, no wake call", "one ready pod; the first request through each ingress machine answered 200 with no new wake call line",
              f"ready pod: {ready} ({[(p['id'], p['state'], p['ready']) for p in pods]}); " +
              "; ".join(f"via {m}: wake call lines {b} -> {a}, {r.short()}" for m, b, a, r in obs),
              "pass" if ready and all(r.status == 200 and a == b for _, b, a, r in obs) else "fail")

    # ──────────────────────────────────────────── VZERO-002
    def vzero002(self):
        o, cl = self.out, self.cl
        R = "VZERO-002"
        self.fast = Sampler(cl, ["vzsleep", "vzcpu"], 1.0)
        self.fast.start()
        # 1. deploy, no request, zero pods 30 to 120 s later, status sleeping
        t0 = time.time()
        rc, _, _ = cl.deploy([app_dict("vzsleep", (0, 3, COOLDOWN)), app_dict("vzcpu", (0, 1, COOLDOWN), reserved_cpu=0.25, max_cpu=1.0)], "sleep")
        t1 = time.time()
        zs = {}
        for a in ("vzsleep", "vzcpu"):
            z = wait_for(lambda a=a: cl.pods(a) == [], 150, 0.5)
            zs[a] = time.time() - t0 if z else None
            st = self.sleeping_message(a)
            lag = time.time() - t0 - zs[a] if z else None
            o.obs(R, f"{a}: deploy, no request, zero pods 30 to 120 s later, status sleeping",
                  "deploy rc 0; zero pods between 30 and 120 s after the deploy; apps.status contains sleeping",
                  f"deploy rc {rc} ({t1 - t0:.1f} s, command ran {utc(t0)} to {utc(t1)}); zero pods listed {zs[a]:.1f} s after the start of the deploy command ({zs[a] - (t1 - t0):.1f} s after it returned) at {utc(t0 + zs[a])}; "
                  f"status {({k: st.get(k) for k in ('desired_pods', 'ready_pods', 'state', 'message')} if st else None)} ({lag:.1f} s later)" if z else f"not at zero pods in 150 s; status {st}",
                  "pass" if z and 30 <= zs[a] <= 120 and st and "sleeping" in (st.get("message") or "") else "fail")
        # 2. one request every 10 s for 3 minutes: exactly one pod
        self.stage(R, "steady requests", self.steady)
        # 3. hold-open request
        self.stage(R, "held request", self.hold_open)
        # 4. busy CPU
        self.stage(R, "busy CPU", self.cpu_busy)
        # 5. control
        self.stage(R, "control min=1", self.min1_control)

    def only_cpu(self):
        o, cl = self.out, self.cl
        self.fast = Sampler(cl, ["vzcpu"], 1.0)
        self.fast.start()
        t0 = time.time()
        rc, _, _ = cl.deploy([app_dict("vzcpu", (0, 1, COOLDOWN), reserved_cpu=0.25, max_cpu=1.0)], "cpu")
        z = wait_for(lambda: cl.pods("vzcpu") == [], 150, 0.5)
        o.say(f"vzcpu deployed (rc {rc}) and asleep after {time.time() - t0:.1f} s: {bool(z)}")
        self.cpu_busy()

    def steady(self):
        o, cl = self.out, self.cl
        R = "VZERO-002"
        z = cl.pods("vzsleep") == []
        t0 = time.time()
        r = self.wake_request("m1", "vzsleep", "GET", "/wake", None, 90)
        t_first = r.t1
        reqs = [(r.t0, "m1", r)]
        for i in range(1, 19):
            target = t_first + 10 * i
            time.sleep(max(0.0, target - time.time()))
            m = INGRESS[i % 2]
            reqs.append((time.time(), m, self.wake_request(m, "vzsleep", "GET", f"/tick/{i}", None, 30)))
        t_last = reqs[-1][2].t1
        rows = [x for x in self.fast.window("vzsleep", t0, t_last + 1)]
        # exactly one pod throughout: every sample from the first one on
        first_one = next((i for i, x in enumerate(rows) if x[1] == 1), None)
        after = rows[first_one:] if first_one is not None else []
        ids = sorted({p[0] for x in after for p in x[2]})
        bad = [(utc(x[0]), x[1]) for x in after if x[1] != 1]
        statuses = [x[2].status for x in reqs]
        o.obs(R, "wake, then one request every 10 s for 3 minutes: exactly one pod throughout", "zero pods before; 19 requests over 3 minutes all 200; every sample of apps.pods lists exactly one pod, the same pod",
              f"zero before: {z}; first request {utc(t0)} answered {r.secs:.2f} s later; {len(reqs)} requests from {utc(t0)} to {utc(t_last)} statuses {sorted(set(statuses))}; "
              f"{len(rows)} samples (every 1 s), first with a pod at {utc(rows[first_one][0]) if first_one is not None else None}; counts {counts(after)}, samples not equal to one {bad[:5]}; pod ids {ids}",
              "pass" if z and set(statuses) == {200} and after and not bad and len(ids) == 1 else "fail")
        # 3. stop the requests: zero pods within 120 s
        zt = self.wait_zero("vzsleep", 150, t_last)
        st = self.sleeping_message("vzsleep")
        o.obs(R, "stop the requests: zero pods within 120 s", "zero pods within 120 s of the last request",
              f"last request answered at {utc(t_last)}; zero pods {zt:.1f} s later; status message {(st or {}).get('message')!r}" if zt else f"not at zero pods in 150 s after {utc(t_last)}",
              "pass" if zt is not None and zt <= 120 else "fail")

    def hold_open(self):
        o, cl = self.out, self.cl
        R = "VZERO-002"
        z = cl.pods("vzsleep") == []
        t0 = time.time()
        r = self.wake_request("m1", "vzsleep", "GET", "/hold/90", None, 200)
        rows = self.fast.window("vzsleep", t0, r.t1 + 1)
        first_one = next((i for i, x in enumerate(rows) if x[1] >= 1), None)
        during = rows[first_one:] if first_one is not None else []
        ids = sorted({p[0] for x in during for p in x[2]})
        zeros = [utc(x[0]) for x in during if x[1] == 0]
        held = (r.json() or {}).get("held")
        o.obs(R, "wake with a request the pod holds open for 90 s: the pod is not stopped, the answer is 200", "zero pods before; the pod stays listed (never zero, one pod id) while the request is open; the response completes with 200",
              f"zero before: {z}; request sent {utc(t0)}, answered {utc(r.t1)} after {r.secs:.1f} s: {r.short()}; held {held}; samples while open: {len(during)}, counts {counts(during)}, zero-pod samples {zeros[:5]}; pod ids {ids}",
              "pass" if z and r.status == 200 and held == 90 and r.secs >= 90 and not zeros and len(ids) == 1 else "fail")
        zt = self.wait_zero("vzsleep", 150, r.t1)
        o.obs(R, "after the held request: the app sleeps again", "zero pods within 120 s of the response", f"{zt:.1f} s after the response" if zt else "not at zero in 150 s",
              "info" if zt is not None and zt <= 120 else "fail")

    def cpu_busy(self):
        o, cl = self.out, self.cl
        R = "VZERO-002"
        z = cl.pods("vzcpu") == []
        r1 = self.wake_request("m1", "vzcpu", "GET", "/wake", None, 90)
        r2 = self.wake_request("m1", "vzcpu", "GET", "/burn", None, 30)
        t_last = r2.t1
        usage, ids = [], set()
        end = time.time() + 150
        zero_at = None
        while time.time() < end:
            items = cl.pods("vzcpu") or []
            usage.append((time.time(), len(items), [p.get("cpu_usage") for p in items]))
            ids.update(p.get("id") for p in items)
            if not items:
                zero_at = time.time()
                break
            time.sleep(2)
        peak = max([u for _, _, us in usage for u in us if u is not None], default=None)
        # what the pod container itself shows, before it stops (best effort: it may already be gone)
        open(os.path.join(o.outdir, "cpu-pod-samples.txt"), "w").write("".join(f"{utc(t)} pods {n} cpu_usage {us}\n" for t, n, us in usage))
        o.obs(R, "one CPU core kept busy in the pod and no request: zero pods within 120 s", "zero pods before; the pod burns one core (cpu_usage near 1.0); zero pods within 120 s of the last request",
              f"zero before: {z}; wake {r1.short()}; burn {r2.short()}; last request answered {utc(t_last)}; peak cpu_usage seen {peak}; "
              + (f"zero pods {zero_at - t_last:.1f} s after the last request" if zero_at else "not at zero pods in 150 s")
              + f"; pod ids {sorted(i for i in ids if i)}",
              "pass" if z and r2.status == 200 and zero_at is not None and zero_at - t_last <= 120 else "fail")

    def min1_control(self):
        o, cl = self.out, self.cl
        R = "VZERO-002"
        self.slow.stop()
        rows = self.slow.rows["vzmin1"]
        ids = sorted({p[0] for x in rows for p in x[2]})
        bad = [(utc(x[0]), x[1]) for x in rows if x[1] != 1]
        span = rows[-1][0] - rows[0][0] if rows else 0
        o.obs(R, "control: min=1 with the same cooldown keeps one pod for the whole run", "one pod, the same pod, in every sample from its deploy to the end of the run",
              f"{len(rows)} samples every 2 s over {span:.0f} s ({utc(rows[0][0]) if rows else None} to {utc(rows[-1][0]) if rows else None}); counts {counts(rows)}; samples not equal to one {bad[:5]}; pod ids {ids}",
              "pass" if rows and not bad and len(ids) == 1 else "fail")
        o.obs(R, "missing activity sample from one ingress machine (simulated cluster)", "covered by daemon/tests/v3_wake.rs, not observed here",
              "not observed in this live check", "info")


# ── evidence from the machines ──────────────────────────────────────────────────────────────────

def collect(out, cl, outdir, burst_window=None):
    for m in IPS:
        try:
            rc, so, _ = cl.mx(m, "sh", "-c", "journalctl -u nca --no-pager -o short-iso | grep -E 'wake call|WARN|ERROR' | tail -n 4000", timeout=180)
            with open(os.path.join(outdir, f"daemon-wake-and-warnings-{m}.log"), "w") as f:
                f.write(out.redact(so))
            rc, so, _ = cl.mx(m, "docker", "ps", "-a", "--format", "{{.Names}} {{.Image}} {{.Status}}")
            names = [l.split()[0] for l in so.splitlines() if l.strip()]
            rc, fwd, _ = cl.mx(m, "iptables", "-S", "FORWARD")
            with open(os.path.join(outdir, f"forward-at-end-{m}.txt"), "w") as f:
                f.write(fwd)
            with open(os.path.join(outdir, f"containers-{m}.txt"), "w") as f:
                f.write(so)
            if m in INGRESS:
                rc, cfg, _ = cl.mx(m, "curl", "-s", "127.0.0.1:2019/config/")
                try:
                    cfg = json.dumps(json.loads(cfg), indent=1)
                except ValueError:
                    pass
                with open(os.path.join(outdir, f"caddy-config-{m}.json"), "w") as f:
                    f.write(out.redact(cfg))
                for n in names:
                    if n == "nca-caddy":
                        rc, lg, _ = cl.mx(m, "sh", "-c", f"docker logs --tail 400 {n} 2>&1 | tail -n 400", timeout=120)
                        with open(os.path.join(outdir, f"caddy-log-{m}.txt"), "w") as f:
                            f.write(out.redact(lg))
        except Exception:  # noqa: BLE001
            out.say(f"collect {m}: {traceback.format_exc()}")
    if burst_window:
        collect_burst(out, cl, outdir, burst_window)


def collect_burst(out, cl, outdir, window):
    """The full daemon journal and Caddy's log of both ingress machines, and the part of each inside the burst window
    (from 2 s before the first request to 2 s after the samples ended), with every `wake call` line of the window."""
    iso = lambda t: datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")
    lo, hi = iso(window[0]), iso(window[1])
    for m in INGRESS:
        try:
            rc, journal, _ = cl.mx(m, "sh", "-c", "journalctl -u nca --no-pager -o short-iso-precise", timeout=300)
            journal = out.redact(journal)
            lines = journal.splitlines()
            inside = [l for l in lines if lo <= l[:26] <= hi]
            with open(os.path.join(outdir, f"daemon-journal-full-{m}.log"), "w") as f:
                f.write(journal)
            with open(os.path.join(outdir, f"daemon-journal-burst-window-{m}.log"), "w") as f:
                f.write(f"# journalctl -u nca -o short-iso-precise, lines from {lo} to {hi} UTC, {len(inside)} of {len(lines)} lines\n" + "\n".join(inside) + "\n")
            with open(os.path.join(outdir, f"wake-calls-{m}.txt"), "w") as f:
                f.write(f"# every `wake call` line of {m} (the first three are not the burst); the burst window is {lo} to {hi} UTC\n")
                for l in lines:
                    if "wake call" in l:
                        f.write(("BURST " if lo <= l[:26] <= hi else "      ") + l + "\n")
            rc, lg, _ = cl.mx(m, "sh", "-c", "docker logs nca-caddy 2>&1", timeout=120)
            lg = out.redact(lg)
            with open(os.path.join(outdir, f"caddy-log-full-{m}.txt"), "w") as f:
                f.write(lg)
            keep = []
            for l in lg.splitlines():
                try:
                    ts = json.loads(l).get("ts")
                except (ValueError, AttributeError):
                    ts = None
                if isinstance(ts, (int, float)) and window[0] <= ts <= window[1]:
                    keep.append(l)
            with open(os.path.join(outdir, f"caddy-log-burst-window-{m}.txt"), "w") as f:
                f.write(f"# docker logs nca-caddy on {m}, lines whose `ts` is in {lo} to {hi} UTC (epoch {window[0]:.3f} to {window[1]:.3f}): {len(keep)} of {len(lg.splitlines())} lines\n")
                f.write("\n".join(keep) + "\n")
        except Exception:  # noqa: BLE001
            out.say(f"collect_burst {m}: {traceback.format_exc()}")


# ── main ─────────────────────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("nca_bin")
    ap.add_argument("outdir")
    ap.add_argument("--bootstrap-only", dest="boot", action="store_true")
    ap.add_argument("--keep-work", action="store_true")
    ap.add_argument("--only-cpu", action="store_true", help="deploy only the CPU app and run only its observation")
    ap.add_argument("--only-burst", dest="only_burst", action="store_true",
                    help="deploy the wake app, let it sleep, send the 20-request burst once, then a GET through each ingress machine; keep the journals of the ingress machines")
    ap.add_argument("--only-ready", dest="only_ready", action="store_true", help="rerun only the 50-request step, with a diagnosis first")
    a = ap.parse_args()
    nca_bin = os.path.abspath(a.nca_bin)
    outdir = os.path.abspath(a.outdir)
    os.makedirs(outdir, exist_ok=True)
    work = os.environ.get("VZERO_WORK") or tempfile.mkdtemp(prefix="vzero-work-")
    os.makedirs(work, exist_ok=True)
    os.chmod(work, 0o700)
    out = Out(outdir, work)
    started = time.time()
    up = None
    code = 0
    ck = None
    try:
        out.say(f"vzero: nca {nca_bin} ({'bootstrap only' if a.boot else 'full'}), prefix {PREFIX}, subnet {SUBNET}.0/24, work {work}, image {IMAGE}")
        up = subprocess.run(["bash", os.path.join(HERE, "vzero.sh"), "up", nca_bin, work], capture_output=True, text=True)
        out.say(f"vzero.sh up -> rc {up.returncode} after {time.time() - started:.0f} s {up.stdout[-500:]} {up.stderr[-800:]}")
        if up.returncode != 0:
            out.obs("SETUP", "three machines up and enrolled", "m1 setup, m2 worker --ingress, m3 worker", f"vzero.sh up rc {up.returncode}: {up.stderr.strip()[-300:]}", "fail")
            code = 2
            return
        cl = Cluster(out, nca_bin)
        ck = Check(out, cl)

        def machines():
            rc, so, _ = cl.nca("machines")
            items = json.loads(so)["items"]
            got = sorted((m.get("address", "").split(":")[0], m.get("role"), bool(m.get("ingress"))) for m in items)
            want = sorted([(IPS["m1"], "controller", True), (IPS["m2"], "worker", True), (IPS["m3"], "worker", False)])
            return "m1 controller ingress, m2 worker ingress, m3 worker without ingress", str(got), got == want

        out.check("SETUP", "the three machines", machines)
        if a.boot:
            rc, _, _ = cl.deploy([app_dict("vzweb", (0, 3, COOLDOWN))], "boot")
            for m in INGRESS:
                ck.wake_request(m, "vzweb", "GET", "/boot", None, 60)
        elif a.only_cpu:
            ck.stage("VZERO-002", "busy CPU", ck.only_cpu)
        elif a.only_ready:
            ck.stage("VZERO-001", "the 50-request step", ck.only_ready)
        elif a.only_burst:
            ck.stage("VZERO-001", "burst and confirmation", ck.only_burst)
        else:
            ck.stage("VZERO-001", "VZERO-001", ck.vzero001)
            ck.stage("VZERO-002", "VZERO-002", ck.vzero002)
    except Exception:  # noqa: BLE001
        out.say(traceback.format_exc())
        out.obs("SETUP", "the check runs to its end", "no exception", traceback.format_exc().strip().splitlines()[-1], "fail")
        code = code or 1
    finally:
        if ck is not None:
            try:
                collect(out, ck.cl, outdir, ck.burst_window)
            except Exception:  # noqa: BLE001
                out.say(traceback.format_exc())
        for s in (ck.fast if ck else None, ck.slow if ck else None):
            if s is not None and s.is_alive():
                s.stop()
        down = subprocess.run(["bash", os.path.join(HERE, "vzero.sh"), "down", work], capture_output=True, text=True) \
            if up is None or up.returncode != 2 else None
        out.say(f"vzero.sh down -> rc {down.returncode if down else 'skipped (the prefix was not ours)'}")
        key = ""
        try:
            key = open(os.path.join(work, "api_key")).read().strip()
        except OSError:
            pass
        fails = [o for o in out.results if o["verdict"] == "fail"]
        summary = {"mode": "bootstrap-only" if a.boot else "full", "nca_bin": nca_bin, "seconds": round(time.time() - started, 1),
                   "observations": len(out.results), "failed": len(fails), "passed": sum(1 for o in out.results if o["verdict"] == "pass"),
                   "info": sum(1 for o in out.results if o["verdict"] == "info")}
        out.t.close()
        with open(os.path.join(outdir, "results.json"), "w") as f:
            json.dump({"summary": summary, "observations": out.results}, f, indent=1)
        try:  # the machine-setup log of vzero.sh, without join tokens
            with open(os.path.join(work, "live.log"), errors="replace") as f:
                log = re.sub(r"ncaj_[A-Za-z0-9._~+/=-]+", "[token]", f.read())
            with open(os.path.join(outdir, "machines.log"), "w") as f:
                f.write(log[-200000:])
        except OSError:
            pass
        # nothing secret may be left in the evidence
        for name in os.listdir(outdir):
            path = os.path.join(outdir, name)
            text = open(path, errors="replace").read()
            if "PRIVATE KEY" in text or (key and key in text) or re.search(r"ncaj_[A-Za-z0-9]", text) or re.search(r"nca_v1_[A-Za-z0-9]{8}", text):
                os.remove(path)
                print(f"vzero: removed {name}: it held a secret", file=sys.stderr)
                code = code or 1
        if not a.keep_work and not os.environ.get("VZERO_WORK"):
            shutil.rmtree(work, ignore_errors=True)
        print(json.dumps(summary))
        for o in fails:
            print(f"FAIL {o['record']} {o['name']}: expected {o['expected']} | observed {o['observed']}")
        sys.exit(code or (1 if fails else 0))


if __name__ == "__main__":
    main()
