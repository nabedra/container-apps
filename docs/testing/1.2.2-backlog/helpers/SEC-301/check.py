#!/usr/bin/env python3
"""SEC-301 on a live cluster: event payloads and deliveries never carry join tokens or keys.

    check.py product OUT       stages S0 to S6 of EXPECTATIONS.md (about 30 minutes)
    check.py control OUT       stages S0 to S3 and S6, against the mutant daemon (the plant file is written first)

Runs on the WSL host beside the cluster made by ``run.sh up``: SDK of this clone (standard library only), the admin API over HTTPS with the
CA carried in the key, the receiver and the capture endpoint in the client container. Secret values (join tokens, keys, secrets) are held in
memory and in ``$LIVE_WORK/sentinels.json`` (mode 0600, outside the repository); nothing prints or stores one, and every file written to OUT
is passed through ``redact`` first. Expectations are in EXPECTATIONS.md and were fixed before the first run.
"""
import collections
import http.client
import json
import os
import sqlite3
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
sys.path[:0] = [os.path.join(HERE, "..", "shared"), os.path.join(ROOT, "sdk", "python", "src"), HERE]
MODE, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)
import restore_lib as R  # noqa: E402
import scan  # noqa: E402
from nabedra_container_apps import App, Cluster, Job, MachineScale, Secret, Volume, Webhook  # noqa: E402
from nabedra_container_apps.errors import ContainerAppsError  # noqa: E402

CONTROL = MODE == "control"
RESUME = bool(os.environ.get("SEC301_RESUME"))  # a later part on the cluster the first part left up: no init, sentinels read back
INFRA_KEY = None
S5_FROM = 0
STAGES = set((os.environ.get("SEC301_STAGES") or ("S0,S1,S2,S3,S6" if CONTROL else "S0,S1,S2,S3,S4,S5,S6")).split(","))
SUBNET, WORK = R.SUBNET, R.WORK
CAP = f"http://{SUBNET}.30:9080"
HOOK_URL = f"https://{SUBNET}.30:9443/hook"
HANDLER_IMG = f"{SUBNET}.29:5000/live/sec301-handler:1"
BUSY = f"{SUBNET}.29:5000/live/busybox:stable"
CONTROLLERS = ("m1", "m2", "m4")
MIN_EVENTS = 250
T0 = time.time()
FAILS, OBS = [], {}

# ------------------------------------------------------------------------------------------------ plumbing


def load():
    return open("/proc/loadavg").read().split()[0]


def say(text):
    line = f"{time.strftime('%H:%M:%S')} +{time.time() - T0:5.0f}s load {load()}  {text}"
    print(line, flush=True)


def expect(name, ok, **detail):
    say(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  {json.dumps(detail, default=str)[:600]}" if detail else ""))
    OBS.setdefault("lines", []).append({"name": name, "ok": bool(ok), **detail})
    if not ok:
        FAILS.append(name)


S = scan.Scanner()
VALUES = {}  # label -> value, in memory and in WORK/sentinels.json (0600)


def sent(label, value, cls):
    if label in VALUES or not value:
        return
    VALUES[label] = value
    S.add(label, value, cls)
    path = os.path.join(WORK, "sentinels.json")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(VALUES, f)


def redact(obj):
    """A copy of ``obj`` (JSON value) with every string that holds a sentinel or a credential prefix replaced by a label."""
    if isinstance(obj, str):
        hits = S.find(obj.encode())
        return f"<REDACTED {','.join(sorted(hits))}>" if hits else obj
    if isinstance(obj, dict):
        return {redact(k) if isinstance(k, str) else k: redact(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    return obj


def save(name, obj):
    with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
        json.dump(redact(obj), f, indent=1, default=str, sort_keys=True)


class RawApi(R.Api):
    def raw(self, path, params=None, method="GET", timeout=60):
        if params:
            path += "?" + "&".join(f"{k}={v}" for k, v in params.items())
        c = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=timeout)
        try:
            c.request(method, path, headers={"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3"})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()


KEY = None


def api(m):
    return RawApi(R.ip(m), KEY)


def cl(m, key=None):
    return Cluster(f"https://{R.ip(m)}:7400", api_key=key or KEY)


def raw_pages(m, path, params=None, key=None):
    a = RawApi(R.ip(m), key or KEY)
    pages, items, tok = [], [], None
    while True:
        p = dict(params or {}, limit=1000)
        if tok:
            p["page_token"] = tok
        st, raw = a.raw(path, p)
        if st != 200:
            raise RuntimeError(f"GET {path} -> {st}")
        pages.append(raw)
        body = json.loads(raw)
        items += body["items"]
        tok = body.get("next_page_token")
        if not tok:
            return pages, items


def wait(what, fn, timeout, every=3):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception as e:  # noqa: BLE001
            last = None
            OBS.setdefault("wait_errors", []).append(f"{what}: {repr(e)[:120]}")
        time.sleep(every)
    return None


def client_cat(path):
    r = subprocess.run(["docker", "exec", R.CLIENT, "cat", path], capture_output=True, timeout=60)
    return r.stdout if r.returncode == 0 else b""


def jsonl(raw):
    return [json.loads(l) for l in raw.decode("utf-8", "replace").splitlines() if l.strip()]


def bodies():
    return jsonl(client_cat("/tmp/sec301/out/bodies.jsonl"))


def capture():
    """The pods' reports: register per-run keys and the handlers' own invites as sentinels; returns the rows."""
    rows = jsonl(client_cat("/tmp/sec301/out/capture.jsonl"))
    for r in rows:
        if r["path"] == "/key":
            sent(f"key:runkey#{r['n']}", r["value"], "key")
        elif r["path"] == "/invite":
            sent(f"join:handler#{r['n']}", r["value"], "join")
    return rows


# ------------------------------------------------------------------------------------------------ event log

EV = {}  # id -> event dict (leader's reading, incremental)


def refresh_events(m=None):
    m = m or LEADER
    cursor = max(EV) if EV else 0
    a = api(m)
    tok = None
    while True:
        p = {"limit": 1000}
        if tok:
            p["page_token"] = tok
        elif cursor:
            p["cursor"] = cursor
        st, raw = a.raw("/v3/events", p)
        if st != 200:
            raise RuntimeError(f"GET /v3/events -> {st}")
        body = json.loads(raw)
        for e in body["items"]:
            EV[e["id"]] = e
        tok = body.get("next_page_token")
        if not tok:
            return


def events_of(*types):
    out = []
    for e in sorted(EV.values(), key=lambda e: e["id"]):
        if any(e["type"] == t or (t.endswith("*") and e["type"].startswith(t[:-1])) for t in types):
            out.append(e)
    return out


def wait_event(pred, timeout, types, every=3):
    def look():
        refresh_events()
        return [e for e in events_of(*types) if pred(e)]
    return wait("event " + ",".join(types), look, timeout, every)


# ------------------------------------------------------------------------------------------------ the volume handler (host side)

class VolumeHandler(threading.Thread):
    """Answers volume requests with the infrastructure key (REC-009's handler). A request is answered only after the run of
    the volume job for its event has ended (at most 90 s), so that the job's pod sees every volume event; a run that is
    still open after 90 s is not waited for. Loop devices are made on the machine a row names (``names``: machine id -> m1 or m3)."""

    OPS = {"creating": "volume.create", "attaching": "volume.attach", "detaching": "volume.detach", "deleting": "volume.delete"}

    def __init__(self, clients, names, admin):
        super().__init__(daemon=True)
        self.clients, self.names, self.admin = clients, names, admin
        self.stop = threading.Event()
        self.answered, self.log, self.errors, self.device, self.images, self.where, self.n = set(), [], [], {}, set(), {}, 0

    def event_of(self, row):
        st, raw = RawApi(R.ip(LEADER), KEY).raw("/v3/events", {"types": self.OPS[row.state], "limit": 1000})
        mine = [e for e in json.loads(raw)["items"] if e["data"].get("volume_id") == row.id]
        return max((e["id"] for e in mine), default=None)

    def wait_run(self, event_id):
        end = time.time() + 90
        while event_id is not None and time.time() < end:
            runs = [r for r in self.admin.jobs.runs.list("sec301-vol") if r.event_id == event_id]
            if runs and runs[0].state in ("succeeded", "failed", "cancelled", "skipped"):
                return runs[0].state
            time.sleep(1)
        return None

    def answer(self, row):
        waited = time.time()
        event_id = self.event_of(row)
        run_state = self.wait_run(event_id)
        waited = round(time.time() - waited, 1)
        name = self.names.get(row.machine_id) or self.where.get(row.id) or "m3"
        done = self.clients[self.n % 3].volumes.done
        if row.state in ("creating", "attaching"):
            if (name, row.id) not in self.device:
                img = f"/var/lib/nca/sec301-{row.id}.img"
                rc, out, err = R.mx(name, "sh", "-ec", f"test -f {img} || truncate -s 64M {img}; losetup --find --show {img}")
                node = out.decode().strip()
                if rc or not node.startswith("/dev/loop"):
                    raise RuntimeError(f"loop device on {name}: rc {rc} {err[:100]!r}")
                self.device[(name, row.id)] = node
                self.images.add((name, img))
            self.where[row.id] = name
            done(row.request_id, external_id=f"sec301-{row.id}", device=self.device[(name, row.id)])
        elif row.state == "detaching":
            node = self.device.pop((self.where.get(row.id, name), row.id), None)
            if node:
                R.mx(self.where.get(row.id, name), "losetup", "-d", node)
            done(row.request_id)
        elif row.state == "deleting":
            for m, img in [x for x in self.images if x[1].endswith(f"sec301-{row.id}.img")] or [(mm, f"/var/lib/nca/sec301-{row.id}.img") for mm in ("m3", "m1")]:
                R.mx(m, "rm", "-f", img)
                self.images.discard((m, img))
            done(row.request_id)
        self.log.append({"t": time.time(), "op": row.state, "volume": row.id, "app_id": row.app_id, "request_id": row.request_id,
                         "event_id": event_id, "job_run_state_before_answer": run_state, "waited_s": waited, "machine": name})

    def run(self):
        while not self.stop.is_set():
            try:
                self.n += 1
                for row in self.clients[self.n % 3].volumes.list():
                    if row.state in self.OPS and row.request_id and row.request_id not in self.answered:
                        self.answered.add(row.request_id)
                        try:
                            self.answer(row)
                        except Exception:  # noqa: BLE001
                            self.answered.discard(row.request_id)
                            raise
            except Exception as exc:  # noqa: BLE001
                self.errors.append({"t": time.time(), "error": repr(exc)[:200]})
            time.sleep(0.4)

    def cleanup(self):
        for (m, vid), node in list(self.device.items()):
            R.mx(m, "losetup", "-d", node)
        for m, img in list(self.images):
            R.mx(m, "rm", "-f", img)


# ------------------------------------------------------------------------------------------------ the run

DOC = {
    "capacity.needed": {"shortage_id", "pending_since", "reason", "room", "needed", "pending_pods", "requested", "largest_pod", "architectures",
                        "preferred_zone", "required_zone", "requires", "joining", "machines"},
    "machine.idle": {"machine_id", "instance_id", "instance_type", "zone", "idle_since", "pods", "labels", "machines"},
    "volume.create": {"volume_id", "app_id", "name", "slot", "type", "labels", "size", "zone", "machine_id", "instance_id"},
    "volume.attach": {"volume_id", "app_id", "name", "slot", "type", "labels", "external_id", "zone", "machine_id", "instance_id"},
    "volume.detach": {"volume_id", "app_id", "name", "slot", "type", "labels", "external_id", "machine_id", "instance_id", "force"},
    "volume.resize": {"volume_id", "app_id", "name", "slot", "type", "labels", "external_id", "size"},
    "volume.delete": {"volume_id", "app_id", "name", "slot", "type", "labels", "external_id"},
}
ISSUED = []  # ids of tokens this run issued (never values)
WATCHED, WATCH_STOP = [], threading.Event()


WATCH_CLUSTER = []


def start_watch(cluster, cursor=None):
    WATCH_CLUSTER.append(cluster)  # keeps the transport alive for the run
    watch = cluster.watch(cursor=cursor)

    def pump():
        try:
            for ev in watch:
                WATCHED.append({"id": ev.id, "cursor": ev.cursor, "type": ev.type, "timestamp": ev.timestamp.isoformat(), "cluster_id": ev.cluster_id,
                                "app_id": ev.app_id, "machine_id": ev.machine_id, "data": ev.data, "job_id": ev.job_id, "run_id": ev.run_id})
        except Exception as e:  # noqa: BLE001
            OBS["watch_error"] = repr(e)[:200]
    threading.Thread(target=pump, daemon=True).start()
    return watch


def join_machine(m, peer, role, token_value, label):
    rc, body = R.nca(m, "join", "--peer", f"{R.ip(peer)}:7400", "--token-stdin", "--advertise", f"{R.ip(m)}:7400", input=(token_value + "\n").encode())
    return rc, body


def enrol_with_invite(m, peer, role):
    token = R.invite(peer, role, None, "30m")
    sent(f"join:enrol-{m}", token, "join")
    t = time.time()
    rc, body = join_machine(m, peer, role, token, f"enrol-{m}")
    return rc, time.time() - t


def main():
    global KEY, LEADER, INFRA_KEY, S5_FROM
    say(f"SEC-301 {MODE}, stages {sorted(STAGES)}, uptime: {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    OBS["uptime_start"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    OBS["binary_sha256_m1"] = R.mx("m1", "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-64")[1].decode().strip()
    if RESUME:
        say("resume: the cluster of the first part is up; sentinels read back from the work folder")
        KEY = R.read_key("main")
        for label, value in json.load(open(os.path.join(WORK, "sentinels.json"))).items():
            VALUES[label] = value
            S.add(label, value, label.split(":")[0])
        status = R.nca("m1", "cluster", "status")[1]
        LEADER = "m" + str(int(status["leader_id"]))
        OBS["leader"] = LEADER
        admin = cl(LEADER)
        watch = start_watch(cl(LEADER), cursor=0)
        time.sleep(2)
        tok_infra = None
        INFRA_KEY = VALUES["key:infra"]
        say(f"leader {LEADER}; sentinels: {S.counts()} ({len(S.needles)} strings incl. derived)")
    else:
        # ---------------------------------------------------------------- S0
        say("S0: init m1, join m2 and m4 as controllers with invites whose values this script holds")
        KEY = R.init_cluster("m1", R.P, "main")
        sent("key:admin-init", KEY, "key")
        for m, peer in (("m2", "m1"), ("m4", "m2")):
            rc, took = enrol_with_invite(m, peer, "controller")
            expect(f"S0 {m} joined as controller", rc == 0, rc=rc, seconds=round(took, 1))
        ok = R.wait_until("3 active", lambda: len(RawApi(R.ip("m1"), KEY).items("/v3/machines")) == 3 and all(x["state"] == "active" for x in RawApi(R.ip("m1"), KEY).items("/v3/machines")), 120)
        expect("S0 three controllers active", bool(ok))
        status = R.nca("m1", "cluster", "status")[1]
        LEADER = "m" + str(int(status["leader_id"]))
        OBS["leader"] = LEADER
        OBS["voters"] = status.get("voter_ids")
        say(f"leader {LEADER}, voters {status.get('voter_ids')}")
        admin = cl(LEADER)
        watch = start_watch(cl(LEADER))
        time.sleep(1)
        tok_admin = admin.tokens.create(scope="admin", expires_in="6h")
        tok_read = admin.tokens.create(scope="read", expires_in="6h")
        tok_infra = admin.tokens.create(scope="infrastructure", expires_in="6h")
        # a deploy key names an existing workload (the first run stopped here: harness fault, see the note)
        admin.deploy(App("sec301-x", image=BUSY, command=["sleep", "3600"], port=None, scale=0, reserved_cpu=0.05, reserved_memory="16Mi"))
        tok_deploy = admin.tokens.create(scope="deploy", expires_in="6h", workloads=["app/sec301-x"])
        for label, t in (("admin", tok_admin), ("read", tok_read), ("infra", tok_infra), ("deploy", tok_deploy)):
            sent(f"key:{label}", t.value, "key")
            ISSUED.append(t.id)
        secrets = {}
        for name in ("sec301-hook", "sec301-env", "sec301-file", "sec301-volenv"):
            value = f"SEC301-{name[7:]}-" + os.urandom(12).hex()
            admin.secrets.set(name, value)
            sent(f"secret:{name[7:]}", value, "secret")
            secrets[name] = value
        say(f"sentinels: {S.counts()} ({len(S.needles)} strings incl. derived)")

    # ---------------------------------------------------------------- S1
    if "S1" in STAGES:
        say("S1: invite I1 (2 uses), then the responders, the webhook and MachineScale(min=4, max=6) in one deploy")
        i1 = admin.machines.invite(role="worker", max_uses=2, expires_in="1h")
        sent("join:I1", i1.value, "join")
        ISSUED.append(i1.id)
        if CONTROL:
            for m in CONTROLLERS:
                subprocess.run(["docker", "exec", "-i", R.ctr(m), "sh", "-c", "cat > /etc/nca/sec301-plant"], input=i1.value.encode(), check=True)
            say("control: plant file with I1 written on the 3 controllers")
        base = dict(image=HANDLER_IMG, command=["python", "/handler.py"], reserved_cpu=0.1, reserved_memory="64Mi", timeout="3m", stop_timeout="5s",
                    env={"SEC301_CAPTURE": CAP, "SEC301_SECRET": Secret("sec301-env")})
        jobs = [Job("sec301-cap", on=["capacity.needed"], infrastructure=True, **base),
                Job("sec301-idle", on=["machine.idle"], infrastructure=True, **base),
                Job("sec301-vol", on=["volume.*"], infrastructure=True, **base)]
        hook = Webhook("sec301-w", url=HOOK_URL, events=["capacity.needed", "machine.*", "volume.*", "app.*", "route.*"], secret=Secret("sec301-hook"))
        t_deploy = time.time()
        dep = admin.deploy(*jobs, hook, MachineScale(min=4, max=6))
        say(f"deploy answered {dep.action} revision {dep.revision}")
        ms_before = api(LEADER).raw("/v3/machine-scale")
        OBS["machine_scale_after_deploy"] = json.loads(ms_before[1]) if ms_before[0] == 200 else ms_before[0]
        got = wait_event(lambda e: e["data"].get("reason") == "min", 90, ("capacity.needed",), 2)
        expect("S1 capacity.needed with reason min within 90 s of the deploy", bool(got), seconds=round(time.time() - t_deploy, 1))
        if got:
            e1 = got[0]
            d = e1["data"]
            expect("S1 that event: joining 2, needed 2, room 4, machines 0, pending_pods 0",
                   (d.get("joining"), d.get("needed"), d.get("room"), d.get("machines"), d.get("pending_pods")) == (2, 2, 4, 0, 0),
                   data={k: d.get(k) for k in ("reason", "joining", "needed", "room", "machines", "pending_pods")}, event_id=e1["id"])
            OBS["S1_event_id"] = e1["id"]
            run = wait("run of sec301-cap for the event", lambda: [r for r in admin.jobs.runs.list("sec301-cap") if r.event_id == e1["id"] and r.state in ("succeeded", "failed", "cancelled")], 240, 4)
            expect("S1 the capacity job's run ended succeeded", bool(run) and run[0].state == "succeeded", state=run[0].state if run else None, run=run[0].id if run else None)
            rows = capture()
            kinds = collections.Counter(r["path"] for r in rows)
            expect("S1 the pod reported its run key and the join token its own invite() call returned", kinds["/key"] >= 1 and kinds["/invite"] >= 1, reports=dict(kinds))
            hooked = wait("webhook body of the event", lambda: [b for b in bodies() if json.loads(b["body"]).get("id") == e1["id"]], 60, 3)
            expect("S1 the webhook receiver got the event, signed", bool(hooked) and any(k.lower() == "x-nca-signature" for k in hooked[0]["headers"]), n=len(hooked or []))
            ms = json.loads(api(LEADER).raw("/v3/machine-scale")[1])
            OBS["machine_scale_after_S1"] = ms
            expect("S1 machine-scale joining is now 3 (I1 two uses, the handler's invite one use)", ms.get("joining") == 3, machine_scale=ms)

    # ---------------------------------------------------------------- S2
    if "S2" in STAGES:
        say("S2: m3 joins as a worker with I1")
        before = json.loads(api(LEADER).raw("/v3/machine-scale")[1])
        t = time.time()
        rc, body = join_machine("m3", "m2", "worker", VALUES["join:I1"], "I1")
        expect("S2 m3 joined with I1", rc == 0, rc=rc, seconds=round(time.time() - t, 1))
        ok = R.wait_until("m3 active", lambda: any(x["address"].startswith(R.ip("m3")) and x["state"] == "active" for x in RawApi(R.ip("m1"), KEY).items("/v3/machines")), 120)
        after = json.loads(api(LEADER).raw("/v3/machine-scale")[1])
        expect("S2 m3 active and joining fell by 1", bool(ok) and after.get("joining") == before.get("joining", 0) - 1, before=before, after=after)
        m3 = [x for x in admin.machines.list() if x.address.startswith(R.ip("m3"))][0]
        admin.machines.label(m3.id, {"sec301": "vol"})
        OBS["m3_id"] = m3.id

    # ---------------------------------------------------------------- S3
    if "S3" in STAGES:
        say("S3: app sec301-big (8 CPU x 2) that fits no machine")
        ms_pre = json.loads(api(LEADER).raw("/v3/machine-scale")[1])
        t_big = time.time()
        known = {e["id"] for e in events_of("capacity.needed")}
        admin.deploy(App("sec301-big", image=BUSY, command=["sleep", "3600"], port=None, reserved_cpu=8, reserved_memory="64Mi", scale=2))
        got = wait_event(lambda e: e["data"].get("reason") == "pending" and e["id"] not in known, 180, ("capacity.needed",), 3)
        expect("S3 capacity.needed with reason pending within 180 s", bool(got), seconds=round(time.time() - t_big, 1))
        if got:
            e2, d = got[0], got[0]["data"]
            ms_now = json.loads(api(LEADER).raw("/v3/machine-scale")[1])
            expect("S3 that event: joining above 0 and equal to machine-scale joining before it; room = max - (workers + joining); pending_pods 2",
                   d.get("joining", 0) > 0 and d.get("joining") == ms_pre.get("joining") and d.get("room") == 6 - (d.get("machines", 0) + d.get("joining", 0)) and d.get("pending_pods") == 2,
                   data={k: d.get(k) for k in ("reason", "joining", "room", "machines", "pending_pods")}, machine_scale_before=ms_pre, event_id=e2["id"])
            run = wait("run for the pending event", lambda: [r for r in admin.jobs.runs.list("sec301-cap") if r.event_id == e2["id"] and r.state in ("succeeded", "failed", "cancelled")], 240, 4)
            expect("S3 the capacity job's run for it ended succeeded", bool(run) and run[0].state == "succeeded", state=run[0].state if run else None)
            capture()
            hooked = wait("webhook body", lambda: [b for b in bodies() if json.loads(b["body"]).get("id") == e2["id"]], 60, 3)
            expect("S3 the webhook receiver got it", bool(hooked))

    # ---------------------------------------------------------------- S4
    if "S4" in STAGES:
        say("S4: sec301-big removed, MachineScale(min=0, max=6); tokens and event volume while the idle clock runs")
        admin.apps.remove("sec301-big")
        t_scale = time.time()
        admin.deploy(MachineScale(min=0, max=6))
        # tokens
        rows = admin.tokens.list()
        bad = [t.id for t in rows if t.value is not None or t.bootstrap is not None]
        st, raw = api(LEADER).raw("/v3/tokens", {"limit": 1000})
        raw_rows = json.loads(raw)["items"] if st == 200 else []
        raw_bad = [r.get("id") for r in raw_rows if r.get("value") is not None or r.get("bootstrap") is not None]
        gets = {}
        for tid in ISSUED:
            st, raw = api(LEADER).raw(f"/v3/tokens/{tid}")
            gets[tid] = st
        got_value = [tid for tid in ISSUED if gets[tid] == 200 and (json.loads(api(LEADER).raw(f"/v3/tokens/{tid}")[1]).get("value") is not None)]
        expect("S4 tokens.list(): value and bootstrap None on every row", not bad and len(rows) >= 5, rows=len(rows), with_value=len(bad), scopes=dict(collections.Counter(t.scope for t in rows)))
        expect("S4 raw GET /v3/tokens: no row with a value or bootstrap", not raw_bad and len(raw_rows) == len(rows), rows=len(raw_rows), with_value=len(raw_bad))
        expect("S4 GET /v3/tokens/{id} of the issued tokens carries no value", not got_value, statuses=dict(collections.Counter(gets.values())))
        OBS["tokens_list"] = {"rows": len(rows), "sdk_with_value": len(bad), "raw_rows": len(raw_rows), "raw_with_value": len(raw_bad), "get_by_id_statuses": dict(collections.Counter(gets.values()))}
        # event volume
        rounds = 0
        while rounds < 6:
            refresh_events()
            if len(EV) >= MIN_EVENTS:
                break
            rounds += 1
            apps = [App(f"sec301-g{i:02d}", image=BUSY, command=["sleep", "3600"], port=None, scale=0, reserved_cpu=0.05, reserved_memory="16Mi",
                        env={"ROUND": str(rounds), "SEC301_SECRET": Secret("sec301-env")}, files={"/etc/sec301": Secret("sec301-file")}) for i in range(30)]
            admin.deploy(*apps)
            admin.deploy(*[App(a.id, image=BUSY, command=["sleep", "3600"], port=None, scale=0, reserved_cpu=0.05, reserved_memory="16Mi",
                               env={"ROUND": str(rounds) + "b", "SEC301_SECRET": Secret("sec301-env")}, files={"/etc/sec301": Secret("sec301-file")}) for a in apps])
            for a in apps:
                admin.apps.remove(a.id)
            say(f"event volume round {rounds}: {len(EV)} events before the round")
        refresh_events()
        expect(f"S4 the event log holds at least {MIN_EVENTS} events", len(EV) >= MIN_EVENTS, events=len(EV), rounds=rounds)
        # machine.idle
        got = wait_event(lambda e: True, 9 * 60 - (time.time() - t_scale), ("machine.idle",), 5)
        expect("S4 machine.idle within 9 minutes of the scale redeploy", bool(got), seconds=round(time.time() - t_scale, 1), uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
        if got:
            e3 = got[0]
            expect("S4 machine.idle names m3 and not earlier than 5 minutes after the redeploy", e3["machine_id"] == OBS.get("m3_id") and time.time() - t_scale >= 300 - 20,
                   machine_id_is_m3=e3["machine_id"] == OBS.get("m3_id"), seconds=round(time.time() - t_scale, 1))
            run = wait("run for machine.idle", lambda: [r for r in admin.jobs.runs.list("sec301-idle") if r.event_id == e3["id"] and r.state in ("succeeded", "failed", "cancelled")], 240, 4)
            expect("S4 the idle job's run ended succeeded", bool(run) and run[0].state == "succeeded", state=run[0].state if run else None)
            capture()
            hooked = wait("webhook body", lambda: [b for b in bodies() if json.loads(b["body"]).get("id") == e3["id"]], 60, 3)
            expect("S4 the webhook receiver got machine.idle", bool(hooked))

    # ---------------------------------------------------------------- S5
    handler = None
    if "S5" in STAGES:
        say("S5: persistent volume on m3 (create), then a drain of m3 moves the pod to m1 (detach, attach); host-side handler with the infrastructure key")
        refresh_events()
        S5_FROM = max(EV) if EV else 0
        OBS["S5_from_event"] = S5_FROM
        ms = admin.machines.list()
        by_name = {n: [x for x in ms if x.address.startswith(R.ip(n))][0] for n in ("m1", "m3")}
        names = {x.id: n for n, x in by_name.items()}
        OBS["m3_id"] = by_name["m3"].id
        admin.machines.label(by_name["m3"].id, {"sec301": "vol"})
        handler = VolumeHandler([cl(m, VALUES["key:infra"]) for m in CONTROLLERS], names, cl(LEADER))
        handler.start()
        old = [v for v in admin.volumes.list() if v.state == "retained"]
        for v in old:
            admin.volumes.remove(v.id)
        if old:
            got_x0 = wait_event(lambda e: e["type"] == "volume.delete" and e["id"] > S5_FROM, 150, ("volume.delete",), 3)
            expect("S5 retained disposal of the disk left by the first part: a volume.delete event", bool(got_x0), retained_volumes=len(old))
        admin.deploy(App("sec301-vol2", image=BUSY, command=["sleep", "3600"], port=None, scale=1, reserved_cpu=0.05, reserved_memory="16Mi", requires={"sec301": "vol"},
                         env={"SEC301_SECRET": Secret("sec301-volenv")}, files={"/etc/sec301": Secret("sec301-file")},
                         volumes={"/data": Volume("data", type="persistent", size="64Mi")}))
        got_c = wait_event(lambda e: e["type"] == "volume.create" and e["id"] > S5_FROM, 150, ("volume.create",), 3)
        expect("S5 volume.create event", bool(got_c))
        pod = wait("pod of sec301-vol2 ready on m3", lambda: [p for p in admin.apps.pods("sec301-vol2") if p.state == "ready" and p.machine_id == by_name["m3"].id], 240, 3)
        expect("S5 the pod of sec301-vol2 is ready on m3 with the volume", bool(pod))
        admin.machines.label(by_name["m1"].id, {"sec301": "vol"})
        t_drain = time.time()
        drain_result = {}

        def do_drain():
            try:
                admin.machines.drain(by_name["m3"].id, timeout="4m")
                drain_result["ok"] = True
            except Exception as err:  # noqa: BLE001
                drain_result["error"] = f"{type(err).__name__}: {str(err)[:200]}"
        drain = threading.Thread(target=do_drain, daemon=True)
        drain.start()
        got_d = wait_event(lambda e: e["type"] == "volume.detach" and e["id"] > S5_FROM, 240, ("volume.detach",), 3)
        got_a = wait_event(lambda e: e["type"] == "volume.attach" and e["id"] > S5_FROM, 240, ("volume.attach",), 3)
        expect("S5 volume.detach and volume.attach events after the drain of m3", bool(got_d) and bool(got_a), seconds=round(time.time() - t_drain, 1), drain=drain_result)
        pod2 = wait("pod of sec301-vol2 ready on m1", lambda: [p for p in admin.apps.pods("sec301-vol2") if p.state == "ready" and p.machine_id == by_name["m1"].id], 240, 3)
        expect("S5 the pod of sec301-vol2 is ready on m1 with the volume", bool(pod2))
        drain.join(240)
        OBS["drain"] = drain_result
        admin.apps.remove("sec301-vol2")
        vols = wait("retained volume", lambda: [v for v in admin.volumes.list() if v.app_id == "sec301-vol2" and v.state == "retained"], 120, 3)
        mark = max(EV) if EV else 0
        refresh_events()
        mark = max(EV)
        if vols:
            try:
                admin.volumes.remove(vols[0].id)
            except ContainerAppsError as err:
                OBS["volume_remove_error"] = f"{type(err).__name__} {str(err)[:200]}"
            got_x = wait_event(lambda e: e["type"] == "volume.delete" and e["id"] > mark, 150, ("volume.delete",), 3)
        else:
            got_x = None
        OBS["volume_delete_after_removal_observed"] = bool(got_x)
        say(f"volume.delete after the removal observed: {bool(got_x)}")
        time.sleep(15)  # the handler's last answers and the jobs' runs
        capture()
        for e in events_of("volume.*"):
            if e["id"] <= S5_FROM:
                continue
            run = wait(f"run for {e['type']} {e['id']}", lambda: [r for r in admin.jobs.runs.list("sec301-vol") if r.event_id == e["id"] and r.state in ("succeeded", "failed", "cancelled", "skipped")], 240, 4)
            hooked = wait("webhook body", lambda: [b for b in bodies() if json.loads(b["body"]).get("id") == e["id"]], 60, 3)
            expect(f"S5 {e['type']} {e['id']}: a succeeded run of the volume job and a webhook delivery", bool(run) and run[0].state == "succeeded" and bool(hooked),
                   run=run[0].state if run else None, delivered=bool(hooked))
        handler.stop.set()
        OBS["volume_handler_log"] = handler.log
        OBS["volume_handler_errors"] = handler.errors[-10:]

    # ---------------------------------------------------------------- S6
    say("S6: collect and scan")
    time.sleep(5)
    refresh_events()
    capture()
    watch.close()
    WATCH_STOP.set()
    collect_and_scan(admin, handler)
    if handler:
        handler.cleanup()
    OBS["uptime_end"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def collect_and_scan(admin, handler):
    # K1 event store through each controller
    ev_by_ctl = {}
    for m in CONTROLLERS:
        pages, items = raw_pages(m, "/v3/events")
        ev_by_ctl[m] = items
        for i, page in enumerate(pages):
            S.scan("K1 event store (GET /v3/events)", f"{m}-page{i}", page)
    ids = {m: [e["id"] for e in items] for m, items in ev_by_ctl.items()}
    leader_ids = ids[LEADER]
    same = all(ids[m][:len(leader_ids)] == leader_ids or leader_ids[:len(ids[m])] == ids[m] for m in CONTROLLERS)
    leader_events = {e["id"]: e for e in ev_by_ctl[LEADER]}
    watched_ids = {w["id"] for w in WATCHED}
    types = collections.Counter(e["type"] for e in ev_by_ctl[LEADER])
    OBS["events"] = {"distinct_ids_leader": len(set(leader_ids)), "per_controller": {m: len(set(v)) for m, v in ids.items()}, "types": dict(types),
                     "watch_events": len(WATCHED), "watch_ids_in_leader_log": len(watched_ids & set(leader_events)), "id_lists_agree": same}
    # K2 watch
    for w in WATCHED:
        S.scan("K2 cluster.watch()", f"event-{w['id']}", json.dumps(w))
    # K3 webhook bodies and headers
    got = bodies()
    for b in got:
        S.scan("K3 webhook receiver (bodies and headers)", f"delivery-{b['n']}", json.dumps({"headers": b["headers"], "body": b["body"]}))
    # K4 handler pods' output
    runs_all = {}
    for job in ("sec301-cap", "sec301-idle", "sec301-vol"):
        try:
            runs_all[job] = admin.jobs.runs.list(job)
        except ContainerAppsError:
            runs_all[job] = []
    logs = {}
    for job, runs in runs_all.items():
        for r in runs:
            for attempt in range(1, max(r.attempt, 1) + 1):
                try:
                    with admin.jobs.runs.logs(r.id, attempt=attempt) as stream:
                        text = "\n".join(line.message for line in stream)
                except ContainerAppsError as err:
                    text = ""
                    OBS.setdefault("log_errors", []).append(f"{job}/{attempt}: {type(err).__name__}")
                logs[(job, r.id, attempt)] = text
                S.scan("K4 handler pods (NCA_EVENT dumps and logs)", f"{job}-{r.id}-a{attempt}", text)
    # K5 daemon logs
    for m in ("m1", "m2", "m3", "m4"):
        r = subprocess.run(["docker", "exec", R.ctr(m), "journalctl", "-u", "nca", "-o", "cat", "--no-pager"], capture_output=True, timeout=300)
        S.scan("K5 daemon logs (journalctl -u nca)", m, r.stdout)
        OBS.setdefault("daemon_log_lines", {})[m] = r.stdout.count(b"\n")
    # K6 deliveries and run records
    for i, page in enumerate(raw_pages(LEADER, "/v3/webhooks/sec301-w/deliveries")[0]):
        S.scan("K6 deliveries and run records", f"webhook-deliveries-page{i}", page)
    for job, runs in runs_all.items():
        for i, page in enumerate(raw_pages(LEADER, "/v3/runs", {"job_id": job})[0]):
            S.scan("K6 deliveries and run records", f"runs-{job}-page{i}", page)
        for r in runs:
            st, raw = api(LEADER).raw(f"/v3/runs/{r.id}")
            S.scan("K6 deliveries and run records", f"run-{r.id}", raw)
    # K7 backups
    OBS["backups"] = {}
    for m in CONTROLLERS:
        stamp = time.strftime("%H%M%S")  # `nca cluster backup --out` refuses a file that exists: one name per start of this check
        rc, out = R.nca(m, "cluster", "backup", "--out", f"/root/sec301-{m}-{stamp}.db")
        expect(f"S6 backup of {m} taken by `nca cluster backup` (exit 0)", rc == 0, rc=rc)
        path = os.path.join(WORK, f"sec301-{m}-{stamp}.db")
        subprocess.run(["docker", "cp", f"{R.ctr(m)}:/root/sec301-{m}-{stamp}.db", path], check=True, capture_output=True)
        os.chmod(path, 0o600)
        data = open(path, "rb").read()
        S.scan("K7 backup file (nca cluster backup)", f"{m}-raw", data)
        info = {"rc": rc, "bytes": len(data)}
        try:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            tables = [r[0] for r in db.execute("select name from sqlite_master where type='table'")]
            info["tables"] = len(tables)
            cells = 0
            for t in tables:
                chunks = []
                for row in db.execute(f'select * from "{t}"'):
                    for c in row:
                        if isinstance(c, (bytes, str)) and len(c) >= 8:
                            chunks.append(c if isinstance(c, bytes) else c.encode())
                            cells += 1
                S.scan("K7 backup file (nca cluster backup)", f"{m}-table-{t}", b"\n".join(chunks))
            info["cells_scanned"] = cells
            ev_tables = {t: db.execute(f'select count(*) from "{t}"').fetchone()[0] for t in tables if "event" in t.lower()}
            info["event_tables"] = ev_tables
        except sqlite3.Error as err:
            info["sqlite_error"] = str(err)[:100]
        OBS["backups"][m] = info
    # ---- analysis of the target events
    target = [e for e in leader_events.values() if e["type"] in DOC or e["type"].startswith("volume.")]
    OBS["target_events"] = [{"id": e["id"], "type": e["type"], "keys": sorted(e["data"]), "extra_keys": sorted(set(e["data"]) - DOC.get(e["type"], set(e["data"]))),
                            "missing_keys": sorted(DOC.get(e["type"], set()) - set(e["data"])), "data": e["data"] if e["type"] in ("capacity.needed", "machine.idle") else None}
                           for e in sorted(target, key=lambda e: e["id"])]
    OBS["target_counts"] = dict(collections.Counter(e["type"] for e in target))
    hooked_ids = {json.loads(b["body"]).get("id") for b in got}
    delivered = {}
    run_by_event = {}
    for job, runs in runs_all.items():
        for r in runs:
            run_by_event.setdefault(r.event_id, []).append((job, r))
    for e in target:
        rr = run_by_event.get(e["id"], [])
        dumped = False
        for job, r in rr:
            for attempt in range(1, max(r.attempt, 1) + 1):
                text = logs.get((job, r.id, attempt), "")
                for line in text.splitlines():
                    if line.startswith("SEC301-EVENT "):
                        try:
                            dumped = dumped or json.loads(line[len("SEC301-EVENT "):]).get("id") == e["id"]
                        except ValueError:
                            pass
        delivered[e["id"]] = {"type": e["type"], "webhook": e["id"] in hooked_ids, "runs": [(j, r.state) for j, r in rr], "ncaevent_dump_in_log": dumped}
    OBS["target_delivery"] = delivered
    cap_rows = capture()
    OBS["capture"] = dict(collections.Counter(r["path"] for r in cap_rows))
    OBS["runs"] = {job: dict(collections.Counter(r.state for r in runs)) for job, runs in runs_all.items()}
    OBS["handler_env_lines"] = sorted({line for t in logs.values() for line in t.splitlines() if line.startswith("SEC301-ENV ")})
    OBS["handler_failed_lines"] = sum(1 for t in logs.values() for line in t.splitlines() if line.startswith("SEC301-FAILED"))
    OBS["webhook_bodies"] = {"count": len(got), "with_signature_header": sum(1 for b in got if any(k.lower() == "x-nca-signature" for k in b["headers"]))}
    # ---- scanner self-test (P5): one planted join token and one planted key per kind
    planted = {}
    for kind, st in list(S.stats.items()):
        probe = scan.Scanner()
        probe.needles = dict(S.needles)
        sample = b'{"id": 1, "type": "x", "data": {}}'
        for label, kindname in (("join:I1" if "join:I1" in VALUES else next(l for l in VALUES if l.startswith("join:")), "join"), ("key:admin", "key")):
            hits = probe.find(sample + b" " + VALUES[label].encode())
            planted[f"{kind}|{kindname}"] = bool(hits)
    OBS["scanner_selftest"] = planted
    # ---- verdict lines
    rep = S.report()
    OBS["scan"] = rep
    OBS["sentinels"] = {"classes": S.counts(), "strings": len(S.needles), "join_tokens_issued": sum(1 for l in VALUES if l.startswith("join:")),
                        "keys": sum(1 for l in VALUES if l.startswith("key:")), "secrets": sum(1 for l in VALUES if l.startswith("secret:"))}
    total_hits = sum(sum(v["hits"].values()) for v in rep.values())
    flagged = [k for k, v in rep.items() if v["flagged_items"]]
    expect("S6 all of K1 to K7 were read and scanned (items > 0 for 7 kinds)", len(rep) == 7 and all(v["items"] > 0 for v in rep.values()), kinds={k: v["items"] for k, v in rep.items()})
    expect(f"S6 events scanned: at least 200 distinct ids in the event store", OBS["events"]["distinct_ids_leader"] >= 200, events=OBS["events"]["distinct_ids_leader"])
    expect("S6 the three controllers' event logs and the watch agree", OBS["events"]["id_lists_agree"] and OBS["events"]["watch_ids_in_leader_log"] >= 0.9 * len(WATCHED), watched=len(WATCHED), in_log=OBS["events"]["watch_ids_in_leader_log"])
    expect("S6 hits (sentinels, derived strings, prefixes) in all artifacts: 0", total_hits == 0, total_hits=total_hits, flagged_kinds=flagged,
           detail=[(k, i, l, n) for k, i, l, n in S.detail[:12]])
    expect("S6 scanner self-test: a planted join token and a planted key are flagged in each kind", planted and all(planted.values()), flagged=sum(planted.values()), of=len(planted))
    expect("S6 every webhook body carries an x-nca-signature header (lower case on the wire)", OBS["webhook_bodies"]["count"] > 0 and OBS["webhook_bodies"]["count"] == OBS["webhook_bodies"]["with_signature_header"], **OBS["webhook_bodies"])
    extra = [t for t in OBS["target_events"] if t["extra_keys"]]
    say(f"informational: {len(extra)} target events with fields beyond the documented list: {sorted({k for t in extra for k in t['extra_keys']})}")
    if CONTROL:
        by_kind = {k: sum(v["hits"].get("join:I1", 0) for v in [rep.get(k, {"hits": {}})]) for k in rep}
        OBS["control_I1_hits_by_kind"] = by_kind
    # target observations
    cnt = OBS["target_counts"]
    if not CONTROL:
        cap = [t for t in OBS["target_events"] if t["type"] == "capacity.needed"]
        expect("P1 capacity.needed with joining above 0: at least 2 (one min, one pending)", sum(1 for t in cap if t["data"]["joining"] > 0) >= 2 and {t["data"]["reason"] for t in cap} >= {"min", "pending"},
               events=[(t["id"], t["data"]["reason"], t["data"]["joining"]) for t in cap])
        expect("P1 machine.idle, volume.create, volume.attach, volume.detach observed", all(cnt.get(t, 0) >= 1 for t in ("machine.idle", "volume.create", "volume.attach", "volume.detach")), counts=cnt)
        bad = [i for i, d in delivered.items() if not (d["webhook"] and d["ncaevent_dump_in_log"] and any(s == "succeeded" for _, s in d["runs"]))]
        expect("P1 every target event: webhook delivery, a succeeded run, and its NCA_EVENT in the run log", not bad and len(delivered) >= 6, events=len(delivered), failing=bad[:10])
        per_type = {}
        for i, d in delivered.items():
            good = d["webhook"] and d["ncaevent_dump_in_log"] and any(s == "succeeded" for _, s in d["runs"])
            per_type.setdefault(d["type"], []).append(bool(good))
        expect("P1 for each of capacity.needed, machine.idle, volume.create, volume.attach, volume.detach: at least one event has a webhook delivery, a succeeded run and its NCA_EVENT in the run log",
               all(any(per_type.get(t, [])) for t in ("capacity.needed", "machine.idle", "volume.create", "volume.attach", "volume.detach")), per_type={t: [sum(v), len(v)] for t, v in per_type.items()})
        new_bad = [i for i, d in delivered.items() if i > S5_FROM and not (d["webhook"] and d["ncaevent_dump_in_log"] and any(s == "succeeded" for _, s in d["runs"]))]
        expect("P1 every target event after the start of this part has a webhook delivery, a succeeded run and its NCA_EVENT in the run log", not new_bad, failing=new_bad[:10], from_event=S5_FROM)
        key_types = {(r["headers"].get("x-type") or r["headers"].get("X-Type")) for r in cap_rows if r["path"] == "/key"}
        expect("P1 at least 3 join tokens issued, I1 used for a join, a run key captured for each of the 3 infrastructure jobs",
               OBS["sentinels"]["join_tokens_issued"] >= 3 and {"capacity.needed", "machine.idle"} <= key_types and any((x or "").startswith("volume.") for x in key_types),
               tokens=OBS["sentinels"]["join_tokens_issued"], capture=OBS["capture"], key_event_types=sorted(x for x in key_types if x), runs=OBS["runs"])
    else:
        hit_kinds = [k for k in ("K1", "K2", "K3", "K4") if any(kk.startswith(k) and by_kind[kk] > 0 for kk in by_kind)]
        expect("CONTROL: the I1 value is flagged in K1, K2, K3 and K4", len(hit_kinds) == 4, kinds_flagged=hit_kinds, by_kind=by_kind)
        mutated = [t for t in OBS["target_events"] if t["type"] == "capacity.needed" and "join_token" in t["extra_keys"]]
        expect("CONTROL: the key-set comparison reports join_token on capacity.needed", bool(mutated), events=[t["id"] for t in mutated])


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        import traceback

        FAILS.append(f"harness: {type(exc).__name__}")
        say("HARNESS ERROR " + type(exc).__name__ + ": " + str(exc)[:300])
        traceback.print_exc(limit=6)
    finally:
        OBS["fails"] = FAILS
        OBS["mode"] = MODE
        OBS["leader"] = globals().get("LEADER")
        OBS["seconds"] = round(time.time() - T0)
        OBS["sdk_commit"] = subprocess.run(["git", "-C", ROOT, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        save("result.json", OBS)
        say(f"{len(FAILS)} failing line(s): {FAILS[:8]}")
    sys.exit(1 if FAILS else 0)
