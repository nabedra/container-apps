#!/usr/bin/env python3
"""EDGE-005 live check: leaving the only voter is refused. Expectations: EXPECTATIONS.txt (fixed before the counted run).
Usage: run.py OUT_DIR product|control

Needs the one-machine cluster of up.sh (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK in the environment), the `nca` binary
copy that up.sh left in LIVE_WORK, and PYTHONPATH with the SDK of this clone (for App.to_dict). The API key is read from
LIVE_WORK/api_key and used only as a bearer header and through a CLI context in LIVE_WORK/home; it is never printed.
product: seeds 0..20. control: seed 0 only (the cluster does not survive the first accepted removal).
"""
import hashlib
import http.client
import json
import os
import random
import re
import sqlite3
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

from nabedra_container_apps import App  # noqa: E402
from nabedra_container_apps._transport import API_VERSION  # noqa: E402

OUT = Path(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
OUT.mkdir(parents=True, exist_ok=True)
T0 = time.time()
WORK = Path(live.WORK)
NCA = str(WORK / "nca")
CLI_ENV = {**os.environ, "HOME": str(WORK / "home")}
M1 = "m1"
ID = f"{1:016d}"
ADMIN = f"https://{live.ip_of(M1)}:7400"
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
CTR = live.container(M1)
SEEDS = [0] if MODE == "control" else list(range(0, 21))
RES = {"mode": MODE, "seeds": {}, "checks": [], "notes": {}}
LOGF = open(OUT / "run.log", "w")
VOLATILE = {"last_seen", "cpu_usage", "memory_usage"}


def say(text):
    line = f"[{time.time() - T0:7.1f}s load {load()}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def load():
    return open("/proc/loadavg").read().split()[0]


def check(seed, name, ok, **data):
    rec = {"seed": seed, "check": name, "ok": bool(ok), **data}
    RES["checks"].append(rec)
    say("CHECK " + json.dumps(rec, sort_keys=True, default=str)[:900])


def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if k not in VOLATILE}
    if isinstance(o, list):
        return [strip(v) for v in o]
    return o


def dx(*cmd, timeout=60, inp=None):
    return subprocess.run(["docker", "exec", "-i", CTR, *cmd], capture_output=True, text=True, timeout=timeout, input=inp)


def run_cli(args, timeout=60, inp=None, on_machine=False):
    """The command line, plain output. on_machine: inside the machine (Unix socket); else on the host (remote context)."""
    t0 = time.time()
    cmd = ["docker", "exec", "-i", CTR, "nca", *args] if on_machine else [NCA, *args]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=inp if inp is not None else "",
                           env=CLI_ENV)
        rc, out, err, to = r.returncode, r.stdout, r.stderr, False
    except subprocess.TimeoutExpired as e:
        rc, out, err, to = None, (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""), \
            (e.stderr or b"").decode() if isinstance(e.stderr, bytes) else (e.stderr or ""), True
        if on_machine:
            dx("pkill", "-f", "nca machine leave", timeout=20)
    return {"t0": round(t0, 3), "t1": round(time.time(), 3), "rc": rc, "timed_out": to, "stdout": out[:600],
            "stderr": err[:600], "args": args, "where": "socket" if on_machine else "remote"}


class Api:
    ctx = None

    def __init__(self):
        if Api.ctx is None:
            Api.ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()

    def call(self, method, path, body=None, timeout=30):
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                   "X-NCA-API-Version": str(API_VERSION), "X-Request-Id": f"req_{uuid.uuid4().hex}"}
        data = None
        if method != "GET":
            headers["Idempotency-Key"] = uuid.uuid4().hex
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"
        t0 = time.time()
        conn = http.client.HTTPSConnection(live.ip_of(M1), live.ADMIN_PORT, context=Api.ctx, timeout=timeout)
        try:
            conn.request(method, path, body=data, headers=headers)
            r = conn.getresponse()
            text = r.read().decode("utf-8", "replace")
            return {"status": r.status, "text": text, "t0": round(t0, 3), "t1": round(time.time(), 3), "error": None}
        except Exception as exc:  # noqa: BLE001
            return {"status": None, "text": "", "t0": round(t0, 3), "t1": round(time.time(), 3), "error": repr(exc)[:200]}
        finally:
            conn.close()

    def get(self, path):
        r = self.call("GET", path)
        try:
            return json.loads(r["text"]) if r["status"] == 200 else None
        except ValueError:
            return None


def raw_socket_leave():
    """POST /v3/local/leave over the machine's Unix socket (the raw twin of `nca machine leave`)."""
    t0 = time.time()
    r = dx("curl", "-s", "--max-time", "30", "-w", "\n%{http_code}", "--unix-socket", "/run/nca/nca.sock", "-X", "POST",
           "-H", "Content-Type: application/json", "-H", f"X-NCA-API-Version: {API_VERSION}", "-d", "{}",
           "http://localhost/v3/local/leave", timeout=60)
    body, _, code = r.stdout.rpartition("\n")
    return {"status": int(code) if code.strip().isdigit() else None, "text": body, "t0": round(t0, 3), "t1": round(time.time(), 3),
            "error": None if r.returncode == 0 else f"curl exit {r.returncode}"}


# ------------------------------------------------------------------ observation
def events_all(api):
    items, token = [], None
    for _ in range(200):
        d = api.get("/v3/events?limit=500" + (f"&page_token={token}" if token else ""))
        if d is None:
            return None
        items += d.get("items", [])
        token = d.get("next_page_token")
        if not token:
            break
    return items


def journal_machine_lines():
    r = dx("sh", "-c", "journalctl -u nca --no-pager | grep -cE 'audit action=\"machine\\.(left|removed)\"'", timeout=60)
    return int(r.stdout.strip() or 0)


def containers():
    r = dx("docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}}|{{.Label \"nca.alloc\"}}|{{.Names}}")
    rows = [l.split("|") for l in r.stdout.splitlines() if l.strip()]
    pods = {}
    for cid, alloc, _ in rows:
        if alloc:
            i = dx("docker", "inspect", "-f", "{{.State.Running}}|{{.State.StartedAt}}|{{.RestartCount}}", cid).stdout.strip()
            pods[alloc] = {"id": cid, "inspect": i}
    return {"pods": pods, "all_ids": sorted(c[0] for c in rows)}


def backup_tables(tag):
    path = WORK / "bk" / f"{tag}.db"
    (WORK / "bk").mkdir(mode=0o700, exist_ok=True)
    r = subprocess.run([NCA, "cluster", "backup", "-o", str(path)], capture_output=True, text=True, timeout=120, env=CLI_ENV)
    if r.returncode != 0:
        return {"error": f"backup exit {r.returncode}: {r.stderr.strip()[:200]}"}
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    out = {}
    for (name,) in c.execute("select name from sqlite_master where type='table' order by name"):
        h, n = hashlib.sha256(), 0
        for row in c.execute(f'select * from "{name}"'):
            h.update(repr(row).encode())
            n += 1
        out[name] = [n, h.hexdigest()]
    c.close()
    path.unlink()
    return out


def snapshot(api, app, tag):
    t0 = time.time()
    s = {"tag": tag, "t0": round(t0, 3)}
    s["machine"] = strip(api.get(f"/v3/machines/{ID}"))
    s["status"] = api.get("/v3/cluster/status")
    s["pods"] = strip(api.get(f"/v3/apps/{app}/pods"))
    s["collections"] = {p: strip(api.get(f"/v3/{p}")) for p in
                        ["machines", "cluster/resources", "apps", "jobs", "secrets", "tokens", "volumes", "certificates", "webhooks"]}
    ev = events_all(api)
    s["event_count"] = None if ev is None else len(ev)
    s["event_last_id"] = None if not ev else ev[-1]["id"]
    s["machine_left_events"] = None if ev is None else sum(1 for e in ev if e["type"] == "machine.left")
    s["event_types"] = None if ev is None else {t: sum(1 for e in ev if e["type"] == t) for t in sorted({e["type"] for e in ev})}
    s["journal_machine_lines"] = journal_machine_lines()
    s["containers"] = containers()
    s["tables"] = backup_tables(tag)
    s["t1"] = round(time.time(), 3)
    return s


def diff_snapshots(a, b):
    out = []
    for k in ["machine", "status", "pods", "collections", "event_count", "event_last_id", "machine_left_events", "event_types",
              "journal_machine_lines"]:
        if a.get(k) != b.get(k):
            out.append(k)
    if a["containers"]["pods"] != b["containers"]["pods"]:
        out.append("pod_containers")
    if a["containers"]["all_ids"] != b["containers"]["all_ids"]:
        out.append("all_container_ids")
    ta, tb = a["tables"], b["tables"]
    if ta != tb:
        out.append("tables:" + ",".join(sorted(k for k in set(ta) | set(tb) if ta.get(k) != tb.get(k))[:12]))
    return out


# ------------------------------------------------------------------ docker events of the machine
EVENTS = []
STOP = threading.Event()


def docker_events_pump():
    p = subprocess.Popen(["docker", "exec", CTR, "docker", "events", "--format", "{{json .}}"], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, bufsize=1)
    with open(OUT / "docker-events.jsonl", "w") as f:
        for line in p.stdout:
            now = time.time()
            try:
                e = json.loads(line)
            except ValueError:
                continue
            rec = {"recv": round(now, 3), "time_ns": e.get("timeNano"), "type": e.get("Type"), "action": e.get("Action"),
                   "name": (e.get("Actor") or {}).get("Attributes", {}).get("name")}
            EVENTS.append(rec)
            f.write(json.dumps(rec) + "\n")
            f.flush()
            if STOP.is_set():
                break
    p.kill()


LIFE = {"create", "start", "die", "stop", "kill", "destroy", "restart", "oom", "pause", "unpause"}


def container_events_between(t0, t1):
    lo, hi = int(t0 * 1e9), int(t1 * 1e9)
    return [e for e in EVENTS if e["type"] == "container" and e["action"] in LIFE and e["time_ns"] and lo <= e["time_ns"] <= hi]


# ------------------------------------------------------------------ one seed
def wait_for(desc, fn, secs, every=1.0):
    end = time.time() + secs
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
        time.sleep(every)
    return None


def message_ok(text):
    return "only voter" in (text or "").lower()


def run_seed(api, seed):
    rng = random.Random(seed)
    rec = {"seed": seed, "load_start": load(), "t_start": round(time.time(), 3), "uptime_start": open("/proc/loadavg").read().strip()}
    order = ["L", "R", "F"] if seed == 0 else rng.sample(["L", "R", "F"], 3)
    scale = 1 if seed == 0 else rng.choice([1, 2, 3])
    pauses = {c: (0.0 if seed == 0 else round(rng.uniform(0, 0.8), 3)) for c in order}
    twin_first = {c: (False if seed == 0 else rng.random() < 0.5) for c in order}
    write_first = "secret" if seed == 0 or rng.random() < 0.5 else "label"
    app = f"e5s{seed:02d}"
    rec.update(order=order, scale=scale, pauses=pauses, twin_first=twin_first, write_first=write_first, app=app)
    RES["seeds"][str(seed)] = rec
    say(f"seed {seed}: order {order} scale {scale} pauses {pauses} twin_first {twin_first} write_first {write_first}")

    cmd = ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"]
    body = {"resources": [{"kind": "app", "spec": App(app, image=IMAGE, port=None, command=cmd, scale=scale, stop_timeout="20s",
                                                       reserved_cpu=0.02, reserved_memory="16Mi").to_dict()}],
            "refresh_images": False, "dry_run": False, "adopt": []}
    d = api.call("POST", "/v3/deploy", body)
    check(seed, "deploy answers 200", d["status"] == 200, status=d["status"], body=d["text"][:200] if d["status"] != 200 else None)

    def ready():
        p = api.get(f"/v3/apps/{app}/pods")
        return p and len(p["items"]) == scale and all(x["state"] == "ready" and x["ready"] for x in p["items"])

    ok_ready = wait_for("pods ready", ready, 120)
    m0 = api.get(f"/v3/machines/{ID}") or {}
    st0 = api.get("/v3/cluster/status") or {}
    ms = api.get("/v3/machines") or {"items": []}
    steady = None
    if ok_ready:
        a_ = events_all(api)
        time.sleep(2)
        b_ = events_all(api)
        steady = a_ is not None and b_ is not None and len(a_) == len(b_)
    check(seed, "E1 before: 1 machine active controller leader voter, pods ready, events steady",
          bool(ok_ready) and len(ms["items"]) == 1 and m0.get("state") == "active" and m0.get("role") == "controller"
          and st0.get("voter_ids") == [ID] and st0.get("leader_id") == ID and bool(steady),
          machines=len(ms["items"]), state=m0.get("state"), voters=st0.get("voter_ids"), pods_ready=bool(ok_ready), steady=steady)
    before = snapshot(api, app, f"s{seed}-before")
    rec["before_summary"] = {"event_count": before["event_count"], "pods": list(before["containers"]["pods"]),
                             "tables": len(before["tables"])}

    # the three commands, each with its raw twin
    results = {}
    t_cmds0 = time.time()
    for c in order:
        time.sleep(pauses[c])

        def line():
            if c == "L":
                return run_cli(["machine", "leave"], timeout=60 if MODE == "control" else 90, on_machine=True)
            if c == "R":
                return run_cli(["machine", "remove", ID], timeout=60)
            return run_cli(["machine", "remove", ID, "--force"], timeout=60)

        def twin():
            if c == "L":
                return raw_socket_leave()
            return api.call("DELETE", f"/v3/machines/{ID}" + ("?force=true" if c == "F" else ""))

        if twin_first[c]:
            tw = twin()
            ln = line()
        else:
            ln = line()
            tw = twin()
        results[c] = {"line": ln, "twin": tw, "twin_first": twin_first[c]}
        try:
            code = json.loads(tw["text"]).get("error", {}).get("code")
            msg = json.loads(tw["text"]).get("error", {}).get("message", "")
        except (ValueError, AttributeError):
            code, msg = None, ""
        name = {"L": "leave (socket)", "R": "remove (remote)", "F": "remove --force (remote)"}[c]
        check(seed, f"E2 {name}: command line exits non-zero with 'error: conflict:' and 'only voter'",
              ln["rc"] not in (0, None) and not ln["timed_out"] and ln["stderr"].lstrip().startswith("error: conflict:")
              and message_ok(ln["stderr"]), rc=ln["rc"], timed_out=ln["timed_out"], stderr=ln["stderr"][:300],
              seconds=round(ln["t1"] - ln["t0"], 3))
        check(seed, f"E3 {name}: raw twin 409 conflict with 'only voter'",
              tw["status"] == 409 and code == "conflict" and message_ok(msg), status=tw["status"], code=code, message=msg[:300],
              seconds=round(tw["t1"] - tw["t0"], 3))
    t_cmds1 = time.time()
    rec["commands"] = results
    after = snapshot(api, app, f"s{seed}-after")
    t_writes = time.time()
    ev = container_events_between(before["t1"], after["t0"])
    diff = diff_snapshots(before, after)
    check(seed, "E4 machine, status, pods, collections, events, pod containers, state tables equal before and after",
          not diff and after["machine"] is not None and after["machine"].get("state") == "active"
          and (after["status"] or {}).get("voter_ids") == [ID], differing=diff, state=(after["machine"] or {}).get("state"),
          voters=(after["status"] or {}).get("voter_ids"), events_before=before["event_count"], events_after=after["event_count"],
          pods=sorted(after["containers"]["pods"]), tables=len(after["tables"]))
    check(seed, "E5 no machine.left event, no machine.left/removed audit line", (after["machine_left_events"] == 0)
          and after["journal_machine_lines"] == before["journal_machine_lines"], machine_left_events=after["machine_left_events"],
          journal_before=before["journal_machine_lines"], journal_after=after["journal_machine_lines"])
    check(seed, "E6 no container lifecycle event in Docker between the snapshots", not ev, events=ev[:10], window_s=round(after["t0"] - before["t1"], 3))

    # E7 writes right after
    wres = {}
    secret = f"e5-seed-{seed:02d}"
    value = uuid.uuid4().hex

    def w_secret():
        r = run_cli(["secret", "set", secret, "--value-stdin"], inp=value, timeout=60)
        listed = api.get("/v3/secrets") or {}
        names = [s.get("name") for s in listed.get("items", [])]
        return {"cli": {k: r[k] for k in ("rc", "timed_out", "stderr")}, "listed": secret in names}

    def w_label():
        r = run_cli(["machine", "label", ID, f"e5seed={seed}"], timeout=60)
        m = api.get(f"/v3/machines/{ID}") or {}
        return {"cli": {k: r[k] for k in ("rc", "timed_out", "stderr")}, "label": (m.get("labels") or {}).get("e5seed")}

    seq = ["secret", "label"] if write_first == "secret" else ["label", "secret"]
    for w in seq:
        wres[w] = w_secret() if w == "secret" else w_label()
    rec["writes"] = wres
    check(seed, "E7 two writes right after succeed and read back",
          wres["secret"]["cli"]["rc"] == 0 and wres["secret"]["listed"] and wres["label"]["cli"]["rc"] == 0
          and wres["label"]["label"] == str(seed), first_write_after_last_refusal_s=round(t_writes - t_cmds1, 3),
          writes=wres, order=seq)

    # clean up for the next seed (writes too)
    run_cli(["app", "remove", app], timeout=120)
    wait_for("pod containers gone", lambda: not any(l.startswith(app + "/") for l in
                                                    dx("docker", "ps", "-a", "--format", "{{.Label \"nca.alloc\"}}").stdout.split()), 90)
    run_cli(["secret", "remove", secret], timeout=60)
    run_cli(["machine", "label", ID, "e5seed-"], timeout=60)
    rec.update(load_end=load(), t_end=round(time.time(), 3), seconds=round(time.time() - rec["t_start"], 1))
    say(f"seed {seed} done in {rec['seconds']} s")


def main():
    say(f"EDGE-005 {MODE}; uptime {open('/proc/loadavg').read().strip()}")
    RES["notes"]["uptime_start"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    api = Api()
    th = threading.Thread(target=docker_events_pump, daemon=True)
    th.start()
    time.sleep(1.5)
    for seed in SEEDS:
        try:
            run_seed(api, seed)
        except Exception as exc:  # noqa: BLE001
            check(seed, "harness exception", False, error=repr(exc)[:300])
        (OUT / "seeds.json").write_text(json.dumps(RES["seeds"], indent=1, default=str))
    if MODE == "control":
        # What the cluster answers after the removal (added after the first control run, which did not keep the answers):
        # the same reads and one more write at 0 s and again 20 s later, and the daemon's own `nca status` on the socket.
        post = {}
        for label, wait in (("t+0s", 0), ("t+20s", 20)):
            time.sleep(wait)
            row = {}
            for p in ["/v3/cluster/status", "/v3/machines", "/v3/secrets"]:
                r = api.call("GET", p)
                row["GET " + p] = {"status": r["status"], "error": r["error"], "body": r["text"][:300]}
            w = run_cli(["secret", "set", f"e5-post-{label[2:-1]}", "--value-stdin"], inp=uuid.uuid4().hex, timeout=60)
            row["secret set"] = {"rc": w["rc"], "timed_out": w["timed_out"], "stderr": w["stderr"][:300]}
            s = dx("nca", "status", timeout=60)
            row["nca status (socket)"] = {"rc": s.returncode, "stdout": s.stdout[:500], "stderr": s.stderr[:300]}
            post[label] = row
            say(f"POST {label} " + json.dumps(row, default=str)[:700])
        RES["notes"]["after_removal"] = post
    # whole run
    ev = events_all(api)
    m = api.get(f"/v3/machines/{ID}")
    st = api.get("/v3/cluster/status")
    check("all", "final: machine active, only voter, 0 machine.left events in the whole log", m is not None and m.get("state") == "active"
          and (st or {}).get("voter_ids") == [ID] and ev is not None and not any(e["type"] == "machine.left" for e in ev),
          state=(m or {}).get("state"), voters=(st or {}).get("voter_ids"), events=None if ev is None else len(ev),
          machine_left=None if ev is None else sum(1 for e in ev if e["type"] == "machine.left"))
    RES["notes"]["uptime_end"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    time.sleep(1)
    STOP.set()
    RES["notes"]["container_events_total"] = sum(1 for e in EVENTS if e["type"] == "container" and e["action"] in LIFE)
    RES["summary"] = {"checks": len(RES["checks"]), "failed": [c for c in RES["checks"] if not c["ok"]][:60],
                      "failed_count": sum(1 for c in RES["checks"] if not c["ok"])}
    (OUT / "result.json").write_text(json.dumps(RES, indent=1, default=str))
    say(f"DONE checks={len(RES['checks'])} failed={RES['summary']['failed_count']}")
    return 0 if RES["summary"]["failed_count"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
