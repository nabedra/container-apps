#!/usr/bin/env python3
"""COR-018 on a live cluster: leave removes a machine for good. Expectations: EXPECTATIONS.txt (fixed before the run).

Usage: run.py OUT_DIR product|control            (env SEEDS="1-50" or "7" or "1,2,9"; default 1-50)
Needs the cluster of up.sh (m1..m3 controllers and voters, m4 and m5 installed and idle, pod CIDR of 4 blocks),
LIVE_PREFIX / LIVE_SUBNET_PREFIX / LIVE_WORK in the environment and PYTHONPATH with the SDK of this clone. The admin key
is read from LIVE_WORK/api_key and used as a bearer header and as the SDK key; it is never printed or stored.
Join tokens go through a pipe only.

One seed = one full leave of machine 4 (container m4), see EXPECTATIONS.txt. After the seeds: the final stage (m5 joins
into the freed block, then a fifth join of m4 is tried with all four blocks held).
"""
import http.client
import json
import os
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster  # noqa: E402
from nabedra_container_apps._transport import API_VERSION  # noqa: E402
from nabedra_container_apps.errors import NotFoundError  # noqa: E402

OUT = Path(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
OUT.mkdir(parents=True, exist_ok=True)
T0 = time.time()
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
CTL = ["m1", "m2", "m3"]
HOST = "m4"
CMD = ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"]
WINDOW = 120.0          # seconds from the start of the leave command (the record)
CMD_CUT = 180           # the command is cut here; the judged bound is WINDOW
LOGF = open(OUT / "run.log", "a")
CHECKS = []


def parse_seeds(text):
    out = []
    for part in text.split(","):
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        elif part.strip():
            out.append(int(part))
    return out


SEEDS = parse_seeds(os.environ.get("SEEDS", "1-50"))


def mid(n):
    return f"{int(n[1:]):016d}"


def short(machine_id):
    """Machine IDs are 16 hexadecimal digits; the short form is the number in decimal."""
    return str(int(machine_id, 16))


def load():
    return open("/proc/loadavg").read().split()[0]


def uptime_text():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def quiet_gate(limit_s=1800, step_s=30, below=8.0):
    """QUIET rule: before the counted leave wait until the 1-minute load average is below `below`, checking every
    `step_s` seconds for up to `limit_s`; then go on anyway (and say so). Returns a dict for the raw data."""
    t0 = time.time()
    while True:
        cur = float(load())
        if cur < below:
            return {"waited_s": round(time.time() - t0, 1), "load": cur, "gave_up": False}
        if time.time() - t0 >= limit_s:
            return {"waited_s": round(time.time() - t0, 1), "load": cur, "gave_up": True}
        time.sleep(step_s)


def say(text):
    line = f"[{time.time() - T0:8.1f}s load {load()}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(seed, name, ok, **data):
    rec = {"seed": seed, "check": name, "ok": bool(ok), **data}
    CHECKS.append(rec)
    say("CHECK " + json.dumps(rec, sort_keys=True, default=str)[:900])
    return bool(ok)


def secretless(text):
    """Remove anything that looks like a token or a key from a text before it is logged."""
    return re.sub(r"nca_[A-Za-z0-9_\-\.]{12,}|[A-Za-z0-9_\-]{40,}", "<redacted>", text or "")


def dx(machine, *cmd, timeout=120, inp=None):
    return subprocess.run(["docker", "exec", "-i", live.container(machine), *cmd], capture_output=True, text=True,
                          timeout=timeout, input=inp)


def jparse(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


class Api:
    """Admin API of one machine over TLS, one kept-alive connection."""
    _ctx = None

    def __init__(self, machine, timeout=8.0):
        self.machine, self.timeout, self.conn = machine, timeout, None
        if Api._ctx is None:
            Api._ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()

    def call(self, method, path):
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                   "X-NCA-API-Version": str(API_VERSION), "X-Request-Id": f"req_{uuid.uuid4().hex}"}
        t0 = time.time()
        try:
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(live.ip_of(self.machine), live.ADMIN_PORT, context=Api._ctx,
                                                        timeout=self.timeout)
            self.conn.request(method, path, headers=headers)
            r = self.conn.getresponse()
            text = r.read().decode("utf-8", "replace")
            return r.status, text, t0, time.time(), None
        except Exception as exc:  # noqa: BLE001
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.conn = None
            return None, "", t0, time.time(), repr(exc)[:200]

    def get(self, path):
        s, t, _, _, e = self.call("GET", path)
        return (jparse(t) if s == 200 else None), s


def machines_api(api):
    d, s = api.get("/v3/machines")
    return d.get("items") if isinstance(d, dict) else None


def status_api(api):
    d, s = api.get("/v3/cluster/status")
    return d if isinstance(d, dict) else None


# ---------------------------------------------------------------- the cluster
CLUSTERS = {m: Cluster(f"https://{live.ip_of(m)}:7400", api_key=live.api_key()) for m in CTL}
APIS = {m: Api(m) for m in CTL}


def machine_by_host(items, host):
    for m in items:
        if m["address"].split(":")[0] == live.ip_of(host):
            return m
    return None


def voters_of(m):
    d = status_api(APIS[m])
    return (sorted(short(v) for v in d["voter_ids"]), short(d["leader_id"]) if d.get("leader_id") else None) if d else (None, None)


def containers_on(host):
    """Every container of the machine's own Docker: id, name, image, label keys, running."""
    r = dx(host, "sh", "-c", 'ids=$(docker ps -aq); [ -z "$ids" ] || docker inspect $ids')
    if r.returncode:
        return None
    data = jparse(r.stdout) or []
    return [{"id": c["Id"], "name": c["Name"].lstrip("/"), "image": c["Config"]["Image"],
             "labels": sorted((c["Config"].get("Labels") or {}).keys()), "running": c["State"]["Running"],
             "volumes": len(c.get("Mounts") or [])} for c in data]


def is_nca(c):
    return c["name"].startswith("nca") or any(k.startswith("nca.") for k in c["labels"])


def is_pod(c):
    return "/live/busybox" in c["image"]


def vm_state():
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}} {{.State.StartedAt}} {{.RestartCount}}",
                        live.container(HOST)], capture_output=True, text=True)
    return r.stdout.strip()


def block_of(host, timeout=60):
    """The block of a joined machine: the subnet of the Docker network `nca` in its own Docker."""
    end = time.time() + timeout
    while time.time() < end:
        r = dx(host, "docker", "network", "inspect", "nca", "-f", "{{range .IPAM.Config}}{{.Subnet}}{{end}}")
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip()
        time.sleep(1)
    return None


def join_host(host, via, role, timeout=180):
    """Fresh worker/controller token from `via`, `nca join` on `host`. Returns (ok, seconds, machine_item, info)."""
    t0 = time.time()
    inv = dx(via, "nca", "--json", "machine", "invite", "--role", role)
    token = (jparse(inv.stdout) or {}).get("value") if inv.returncode == 0 else None
    if not token:
        return False, time.time() - t0, None, {"error": "invite failed", "stderr": secretless(inv.stderr)[:200]}
    try:
        r = dx(host, "nca", "--json", "join", "--peer", f"{live.ip_of(via)}:7400", "--token-stdin",
               "--advertise", f"{live.ip_of(host)}:7400", inp=token + "\n", timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, time.time() - t0, None, {"error": f"join did not return in {timeout} s"}
    finally:
        token = None
    info = {"rc": r.returncode, "stderr": secretless(r.stderr)[:300]}
    if r.returncode:
        return False, time.time() - t0, None, info
    item = None
    end = time.time() + 120
    while time.time() < end:
        items = machines_api(APIS[via]) or []
        item = machine_by_host(items, host)
        if item and item["state"] == "active":
            return True, time.time() - t0, item, info
        time.sleep(1)
    return False, time.time() - t0, item, {**info, "error": "not active within 120 s of the join"}


def purge_and_install(host):
    t0 = time.time()
    u = dx(host, "nca", "uninstall", "--purge", timeout=180)
    i = dx(host, "nca", "install", timeout=180)
    for _ in range(60):
        if dx(host, "test", "-S", "/run/nca/nca.sock").returncode == 0:
            break
        time.sleep(1)
    else:
        return u.returncode, i.returncode, False, time.time() - t0
    return u.returncode, i.returncode, True, time.time() - t0


# ---------------------------------------------------------------- the seed
def plan_for(s):
    r = random.Random(s)
    pin = [r.randint(1, 3) for _ in range(r.randint(1, 3))]
    if sum(pin) < 2:
        pin[0] = 2
    free = [r.randint(1, 4) for _ in range(r.randint(0, 2))]
    return {"seed": s, "role": r.choice(["worker", "controller"]), "invite_via": r.choice(CTL),
            "deploy_via": r.choice(CTL), "pinned_scales": pin, "free_scales": free,
            "label_order": r.sample(CTL, 3), "pause_s": round(r.uniform(0, 2), 2), "read_order": r.sample(CTL, 3)}


def app_specs(plan):
    s = plan["seed"]
    apps, scales = [], {}
    for k, n in enumerate(plan["pinned_scales"]):
        name = f"c18s{s:02d}p{k}"
        apps.append(App(name, image=IMAGE, port=None, command=CMD, scale=n, stop_timeout="20s", reserved_cpu=0.05,
                        reserved_memory="32Mi", requires={"c18s": str(s)}))
        scales[name] = n
    for k, n in enumerate(plan["free_scales"]):
        name = f"c18s{s:02d}f{k}"
        apps.append(App(name, image=IMAGE, port=None, command=CMD, scale=n, stop_timeout="20s", reserved_cpu=0.05,
                        reserved_memory="32Mi"))
        scales[name] = n
    return apps, scales


def pods_of(ep, app):
    d, s = APIS[ep].get(f"/v3/apps/{app}/pods")
    return d.get("items") if isinstance(d, dict) else None


def ready_count(pods, machine_ids=None):
    return sum(1 for p in pods if p.get("state") == "ready" and p.get("ready")
               and (machine_ids is None or p.get("machine_id") in machine_ids))


def wait_all_ready(scales, timeout=300):
    end = time.time() + timeout
    while time.time() < end:
        ok = True
        for app, n in scales.items():
            pods = pods_of("m1", app)
            if pods is None or ready_count(pods) != n:
                ok = False
                break
        if ok:
            return True
        time.sleep(1)
    return False


class Sampler(threading.Thread):
    """Cluster status and machine list of one controller, about every 0.3 s."""

    def __init__(self, ep, leaver, baseline, stop):
        super().__init__(daemon=True)
        self.ep, self.leaver, self.baseline, self.stop_ev = ep, leaver, baseline, stop
        self.api = Api(ep, timeout=6.0)
        self.samples = []

    def run(self):
        while not self.stop_ev.is_set():
            t0 = time.time()
            d, s = self.api.get("/v3/cluster/status")
            items = machines_api(self.api)
            rec = {"t": round(t0, 3), "ep": self.ep}
            if d is not None:
                rec["v"] = sorted(short(v) for v in d["voter_ids"])
            if items is not None:
                rec["leaver"] = next((m["state"] for m in items if m["id"] == self.leaver), None)
                rec["n"] = len(items)
            self.samples.append(rec)
            self.stop_ev.wait(max(0.0, 0.3 - (time.time() - t0)))


def cli_lists_leaver(ep, leaver):
    r = dx(ep, "nca", "--json", "machines", timeout=60)
    d = jparse(r.stdout)
    if r.returncode or not isinstance(d, dict):
        return None
    return any(m["id"] == leaver for m in d["items"])


def evaluate(plan, scales, leaver, baseline, sampler_flag, pre_vm, cli_too=True):
    """One poll cycle: sub-results a..f of S4."""
    res = {}
    # a. absent from the list on each remaining machine (API of its own endpoint, then `nca machines` there)
    a_api, a_cli = {}, {}
    for ep in plan["read_order"]:
        items = machines_api(APIS[ep])
        a_api[ep] = None if items is None else all(m["id"] != leaver for m in items)
    res["a_api"] = all(v is True for v in a_api.values())
    if cli_too and res["a_api"]:
        for ep in plan["read_order"]:
            lst = cli_lists_leaver(ep, leaver)
            a_cli[ep] = None if lst is None else (not lst)
        res["a_cli"] = all(v is True for v in a_cli.values())
    else:
        res["a_cli"] = False
    res["a"] = res["a_api"] and res["a_cli"]
    # b. get raises NotFoundError (SDK) and the raw answer is 404
    b = {}
    for ep in plan["read_order"]:
        try:
            CLUSTERS[ep].machines.get(leaver)
            sdk = "returned"
        except NotFoundError:
            sdk = "NotFoundError"
        except Exception as exc:  # noqa: BLE001
            sdk = type(exc).__name__
        s, _, _, _, _ = APIS[ep].call("GET", f"/v3/machines/{leaver}")
        b[ep] = {"sdk": sdk, "http": s}
    res["b"] = all(v["sdk"] == "NotFoundError" and v["http"] == 404 for v in b.values())
    res["b_detail"] = b
    # c. every app has its declared scale ready, all on machines 1..3
    ctl_ids = {mid(m) for m in CTL}
    c_ok, c_detail = True, {}
    for ep in plan["read_order"]:
        for app, n in scales.items():
            pods = pods_of(ep, app)
            if pods is None:
                c_ok = False
                continue
            good = ready_count(pods, ctl_ids) == n
            on_leaver = sum(1 for p in pods if p.get("machine_id") == leaver)
            if not good or on_leaver:
                c_ok = False
                c_detail[f"{ep}/{app}"] = {"ready_on_1_3": ready_count(pods, ctl_ids), "pods": len(pods), "on_leaver": on_leaver, "want": n}
    res["c"] = c_ok
    res["c_detail"] = c_detail
    # d. voter set: every sample so far equals the baseline
    res["d"] = sampler_flag["bad"] == 0 and sampler_flag["n"] > 0
    # e. nca containers on machine 4
    cs = containers_on(HOST)
    res["e"] = cs is not None and sum(1 for c in cs if is_nca(c)) == 0
    res["e_detail"] = None if cs is None else {"nca": sum(1 for c in cs if is_nca(c)), "total": len(cs)}
    # f. the VM container still runs
    vm = vm_state()
    ex = dx(HOST, "true").returncode == 0
    same = pre_vm.split()[1:] == vm.split()[1:] and vm.startswith("true")
    res["f"] = bool(ex and same)
    res["f_detail"] = {"state": vm.split()[0] if vm else None, "same_start_and_restarts": same, "exec_ok": ex}
    res["all"] = all(res[k] for k in "abcdef")
    return res


def events_thread(proc, sink, stop):
    for line in proc.stdout:
        t = time.time()
        sink.append((t, line))


def run_seed(seed, plan, prev):
    """prev: {"block", "leaver_id"} of the previous seed (the machine that left) or None."""
    rec = {"seed": seed, "plan": plan, "load_start": load(), "uptime_start": open("/proc/loadavg").read().strip()}
    say(f"=== seed {seed}: {json.dumps(plan, sort_keys=True)}")
    ctl_ids = {mid(m) for m in CTL}
    # join of machine 4 (the later join of the previous seed's leave, S6)
    ok, secs, item, info = join_host(HOST, plan["invite_via"], plan["role"])
    rec["join"] = {"joined": ok, "seconds": round(secs, 1), **info}
    if not ok or not item:
        check(seed, "join of machine 4 (setup)", False, **rec["join"])
        return rec, None
    leaver = item["id"]
    block = block_of(HOST)
    rec["leaver"] = {"id": leaver, "role": item["role"], "raft_role": item.get("raft_role"), "block": block}
    if prev:
        check(seed, "S6 the join after the previous leave gets the freed block (new ID, active, same block)",
              block == prev["block"] and int(leaver, 16) > int(prev["leaver_id"], 16) and item["state"] == "active",
              block=block, freed=prev["block"], new_id=short(leaver), old_id=short(prev["leaver_id"]))
    else:
        say(f"first join: machine {short(leaver)} block {block}")
    # label machine 4, deploy
    CLUSTERS["m1"].machines.label(leaver, {"c18s": str(seed)})
    time.sleep(1.0)
    apps, scales = app_specs(plan)
    try:
        CLUSTERS[plan["deploy_via"]].deploy(*apps).wait_ready(timeout="300s")
    except Exception as exc:  # noqa: BLE001
        check(seed, "deploy of the seed's apps (setup)", False, error=repr(exc)[:300])
        return rec, leaver
    if not wait_all_ready(scales):
        check(seed, "all pods ready before the command (setup)", False)
        return rec, leaver
    # QUIET rule (briefs/QUIET.md): the counted part starts at a 1-minute load below 8, or after 30 minutes of waiting
    rec["gate"] = quiet_gate()
    say(f"quiet gate: {json.dumps(rec['gate'])}")
    # labels on machines 1..3 so the pinned pods can move, in seeded order
    for m in plan["label_order"]:
        CLUSTERS["m1"].machines.label(mid(m), {"c18s": str(seed)})
    time.sleep(plan["pause_s"] + 1.0)
    # ---- S1, S2: the precondition, immediately before the command
    volt, leader = {}, {}
    for ep in plan["read_order"]:
        volt[ep], leader[ep] = voters_of(ep)
    baseline = volt["m1"]
    items = machines_api(APIS["m1"]) or []
    mitem = next((m for m in items if m["id"] == leaver), None)
    s1 = (mitem is not None and mitem["state"] == "active" and baseline == sorted(short(mid(m)) for m in CTL)
          and all(volt[ep] == baseline for ep in volt) and leaver not in [mid("m1"), mid("m2"), mid("m3")]
          and short(leaver) not in baseline
          and (mitem.get("raft_role") in (None, "learner")))
    check(seed, "S1 machine 4 is active and not a voter; the voter set is the same on m1, m2, m3",
          s1, voters=baseline, per_endpoint=volt, leader=f"m{leader['m1']}", role=mitem and mitem["role"],
          raft_role=mitem and mitem.get("raft_role"), machine_id=short(leaver), machines=len(items))
    ready_on = 0
    on_leaver_pods = {}
    for app in scales:
        pods = pods_of("m1", app) or []
        k = ready_count(pods, {leaver})
        on_leaver_pods[app] = k
        ready_on += k
    before = containers_on(HOST) or []
    pod_ctrs = [c for c in before if is_pod(c) and c["running"]]
    s2 = ready_on >= 2 and len(pod_ctrs) >= 2 and all(c["volumes"] == 0 for c in pod_ctrs)
    check(seed, "S2 machine 4 hosts at least 2 ready stateless pods (API) and as many pod containers (docker ps)",
          s2, ready_pods_on_m4=ready_on, per_app=on_leaver_pods, pod_containers=len(pod_ctrs),
          nca_containers_before=sum(1 for c in before if is_nca(c)), containers_before=len(before))
    # ---- observers
    pre_vm = vm_state()
    stop = threading.Event()
    samplers = [Sampler(ep, leaver, baseline, stop) for ep in CTL]
    ev = subprocess.Popen(["docker", "exec", "-i", live.container(HOST), "timeout", "400", "docker", "events",
                           "--format", "{{json .}}", "--filter", "type=container"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    ev_lines = []
    threading.Thread(target=events_thread, args=(ev, ev_lines, stop), daemon=True).start()
    for sp in samplers:
        sp.start()
    time.sleep(1.5)
    # ---- the command
    load_cmd = open("/proc/loadavg").read().strip()
    uptime_cmd = uptime_text()
    t_cmd = time.time()
    proc = subprocess.Popen(["docker", "exec", "-i", live.container(HOST), "timeout", str(CMD_CUT), "nca", "machine", "leave"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    first_true = {}
    flag = {"bad": 0, "n": 0}
    t_all = None
    cycles = 0
    last = {}
    t_exit = None
    while True:
        now = time.time()
        # fold the samplers into the voter flag
        bad = n = 0
        for sp in samplers:
            for smp in list(sp.samples):
                if smp["t"] >= t_cmd - 1.0 and "v" in smp:
                    n += 1
                    if smp["v"] != baseline:
                        bad += 1
        flag["bad"], flag["n"] = bad, n
        if t_exit is None and proc.poll() is not None:
            t_exit = time.time()
        last = evaluate(plan, scales, leaver, baseline, flag, pre_vm)
        cycles += 1
        t_eval = time.time() - t_cmd
        for k in "abcdef":
            if last[k] and k not in first_true:
                first_true[k] = round(t_eval, 2)
        if last["all"] and t_all is None:
            t_all = round(t_eval, 2)
        if (t_all is not None and t_exit is not None) or time.time() - t_cmd > CMD_CUT + 5:
            break
        if t_all is not None and time.time() - t_cmd > WINDOW + 60:
            break
        time.sleep(0.5)
    try:
        out, err = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    rc = proc.returncode
    t_end_cmd = (t_exit or time.time()) - t_cmd
    # one more full evaluation after everything ended (the state holds)
    time.sleep(1.0)
    final = evaluate(plan, scales, leaver, baseline, flag, pre_vm)
    stop.set()
    time.sleep(0.5)
    try:
        ev.kill()
    except Exception:  # noqa: BLE001
        pass
    load_end = open("/proc/loadavg").read().strip()
    uptime_end = uptime_text()
    # ---- sampler summary (voter set)
    allsm = [s for sp in samplers for s in sp.samples if s["t"] >= t_cmd - 1.0]
    vs = [s for s in allsm if "v" in s]
    vbad = [s for s in vs if s["v"] != baseline]
    errs = len(allsm) - len(vs)
    per_ep = {ep: sum(1 for s in vs if s["ep"] == ep) for ep in CTL}
    # leaver state in the lists over time (first sample without it, per endpoint)
    absent_first = {}
    for ep in CTL:
        for s in sorted((x for x in allsm if x["ep"] == ep and "n" in x), key=lambda x: x["t"]):
            if s.get("leaver") is None and s["t"] >= t_cmd:
                absent_first[ep] = round(s["t"] - t_cmd, 2)
                break
    states_seen = sorted({s.get("leaver") for s in allsm if s["t"] >= t_cmd and s.get("leaver")})
    rec["samples"] = allsm
    rec["leave"] = {"rc": rc, "seconds": round(t_end_cmd, 2), "t_all_s": t_all, "first_true_s": first_true,
                    "cycles": cycles, "load_at_command": load_cmd, "load_end": load_end, "uptime_at_command": uptime_cmd,
                    "uptime_at_end": uptime_end,
                    "stdout": secretless(out)[:400], "stderr": secretless(err)[:300], "states_seen": states_seen,
                    "absent_first_per_endpoint_s": absent_first, "leader": f"m{leader['m1']}"}
    # ---- S3..S5 judged
    check(seed, "S3 the command exits 0", rc == 0, rc=rc, seconds=round(t_end_cmd, 2), load=load_cmd,
          stdout=secretless(out)[:200], stderr=secretless(err)[:200])
    for k, label in (("a", "absent from the list on each of m1, m2, m3 (API and `nca machines`)"),
                     ("b", "machines.get raises NotFoundError and the raw answer is 404 on each of m1, m2, m3"),
                     ("c", "every app has its full pod count ready, all on machines 1 to 3"),
                     ("d", "the voter set is unchanged in every sample"),
                     ("e", "docker ps -a on machine 4 lists 0 nca containers"),
                     ("f", "the machine container still runs (same start, 0 restarts, exec works)")):
        check(seed, f"S4{k} within {WINDOW:.0f} s: {label}", first_true.get(k) is not None and first_true[k] <= WINDOW,
              first_true_s=first_true.get(k), final=final[k], detail=last.get(f"{k}_detail"))
    check(seed, f"S4 all of a..f hold at the same poll cycle within {WINDOW:.0f} s", t_all is not None and t_all <= WINDOW,
          t_all_s=t_all, cycles=cycles, load_at_command=load_cmd, load_end=load_end)
    check(seed, "S4d samples: voter set equal to the baseline in every sample on all 3 controllers",
          len(vbad) == 0 and all(v > 0 for v in per_ep.values()), baseline=baseline, samples=len(vs),
          deviating=len(vbad), failed_requests=errs, per_endpoint=per_ep, leaver_states_seen=states_seen)
    # S5 from docker events
    evs = []
    for t, line in ev_lines:
        d = jparse(line)
        if d:
            evs.append((d.get("timeNano", 0) / 1e9, d))
    kills = {}
    dies = {}
    sig9 = 0
    for t, d in evs:
        cid = d.get("id") or d.get("Actor", {}).get("ID")
        attrs = d.get("Actor", {}).get("Attributes", {})
        if d.get("Action") == "kill":
            if attrs.get("signal") == "15":
                kills.setdefault(cid, t)
            elif attrs.get("signal") == "9":
                sig9 += 1
        elif d.get("Action") == "die":
            dies.setdefault(cid, (t, attrs.get("exitCode")))
    want = {c["id"] for c in pod_ctrs}
    per = {}
    for cid in want:
        if cid in kills and cid in dies:
            per[cid[:12]] = {"kill_to_die_s": round(dies[cid][0] - kills[cid], 3), "exit": dies[cid][1]}
        else:
            per[cid[:12]] = {"kill_seen": cid in kills, "die_seen": cid in dies}
    worst = max((v.get("kill_to_die_s", 999) for v in per.values()), default=None)
    s5 = (len(want) > 0 and all("kill_to_die_s" in v and v["kill_to_die_s"] <= 2.0 and str(v["exit"]) == "0" for v in per.values())
          and sig9 == 0)
    check(seed, "S5 every pod container of machine 4 got SIGTERM and died within 2 s with exit code 0; no SIGKILL",
          s5, pods=len(want), worst_kill_to_die_s=worst, sigkill_events=sig9, per_container=per)
    rec["events"] = {"pods": len(want), "worst_s": worst, "sigkill": sig9}
    # S7: the final list, and the host is made ready for the next join
    lists = {}
    for ep in CTL:
        items = machines_api(APIS[ep]) or []
        lists[ep] = sorted(short(m["id"]) for m in items)
    s7 = all(v == ["1", "2", "3"] for v in lists.values())
    ur, ir, up, secs_pi = purge_and_install(HOST)
    s7 = s7 and ur == 0
    cleanup = None
    if MODE == "product" and any(leaver in [m["id"] for m in (machines_api(APIS[ep]) or [])] for ep in CTL):
        # Recovery only (after the checks above were judged): a leave that failed leaves its machine in the list with
        # no daemon behind it; it would hold the block of every later seed. Its removal is not part of any check.
        r = dx("m1", "nca", "machine", "remove", leaver, "--force")
        time.sleep(3)
        cleanup = {"forced_removal_rc": r.returncode, "of": short(leaver)}
        say(f"recovery: forced removal of machine {short(leaver)}: rc {r.returncode}")
    rec["cleanup"] = cleanup
    check(seed, "S7 after the window the list of each controller holds exactly machines 1, 2, 3; `nca uninstall --purge` on machine 4 exits 0",
          s7, lists=lists, uninstall_rc=ur, install_rc=ir, socket=up, seconds=round(secs_pi, 1))
    # remove the seed's apps
    for a in scales:
        try:
            CLUSTERS["m1"].apps.remove(a)
        except Exception as exc:  # noqa: BLE001
            say(f"remove {a}: {exc!r}"[:200])
    end = time.time() + 90
    while time.time() < end:
        if all((pods_of("m1", a) in ([], None)) for a in scales):
            break
        time.sleep(1)
    rec["load_end"] = load()
    rec["uptime_end"] = open("/proc/loadavg").read().strip()
    return rec, leaver, block


def main():
    say(f"COR-018 mode {MODE} seeds {SEEDS[0]}..{SEEDS[-1]} ({len(SEEDS)}) prefix {live.PREFIX} binary {os.environ.get('NCA_BIN', '?')}")
    results = open(OUT / "results.jsonl", "a")
    samples_f = open(OUT / "samples.jsonl", "a")
    prev = None
    for seed in SEEDS:
        plan = plan_for(seed)
        out = run_seed(seed, plan, prev)
        rec = out[0]
        samples = rec.pop("samples", [])
        results.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        results.flush()
        for s in samples:
            samples_f.write(json.dumps({"seed": seed, **s}, separators=(",", ":")) + "\n")
        samples_f.flush()
        if len(out) < 3 or out[2] is None:
            say(f"seed {seed} stopped in setup; the run goes no further")
            break
        prev = {"block": out[2], "leaver_id": out[1]}
        if rec.get("leave", {}).get("rc") != 0 and MODE == "control":
            say("control: the leave did not end; stopping the seeds here")
            break
    # ---- final stage (FINAL=0 skips it: used only for a harness smoke seed)
    if prev and os.environ.get("FINAL", "1") == "1":
        say("final stage: m5 joins")
        ok, secs, item, info = join_host("m5", "m1", "worker")
        block5 = block_of("m5") if ok else None
        check(0, "F1 a fifth machine (host m5) joined afterwards is active and receives machine 4's freed block",
              ok and block5 == prev["block"], joined=ok, block=block5, freed=prev["block"], seconds=round(secs, 1), **info)
        # F2 (extra): the CIDR holds 4 blocks: a fifth join is refused
        items = machines_api(APIS["m1"]) or []
        n_before = len(items)
        ok2, secs2, item2, info2 = join_host(HOST, "m1", "worker", timeout=60)
        time.sleep(5)
        items2 = machines_api(APIS["m1"]) or []
        check(0, "F2 (extra) with 4 machines holding the 4 blocks a further join is refused and the list stays at 4",
              (not ok2) and len(items2) == n_before, machines_before=n_before, machines_after=len(items2),
              refused=not ok2, blocks=sorted(filter(None, [block_of("m5", 5)])), **info2)
    results.close()
    samples_f.close()
    (OUT / "checks.json").write_text(json.dumps(CHECKS, indent=1, sort_keys=True, default=str))
    failed = [c for c in CHECKS if not c["ok"]]
    by = {}
    for c in CHECKS:
        key = c["check"].split(" ")[0] if c["check"].startswith(("S", "F")) else c["check"][:30]
        d = by.setdefault(key, [0, 0])
        d[0] += 1
        d[1] += 1 if c["ok"] else 0
    say("SUMMARY " + json.dumps({k: f"{v[1]}/{v[0]}" for k, v in sorted(by.items())}))
    say(f"failed checks: {len(failed)}: " + ", ".join(f"seed {c['seed']} {c['check'][:30]}" for c in failed[:40]))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
