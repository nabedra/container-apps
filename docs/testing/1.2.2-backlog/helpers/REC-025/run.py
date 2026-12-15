#!/usr/bin/env python3
"""REC-025 driver: collects the raw data of the repetitions on a live cluster (`live prepare && live enroll`).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... [REPS=1,2,3,4,5] run.py OUTDIR

It judges nothing; check.py does. Every repetition, on machine 2 (`m2`):

  1. the webhook's backlog is empty (every subscribed event of the daemon's own list was accepted);
     `base` = id of the newest daemon event;
  2. the receiver is killed (connection refused, tested from m2);
  3. `nca stop` + `nca start` cycles make daemon events (stopping, started, ready: 3 per cycle) while the
     receiver is down; then the daemon stays up for `idle_s` seconds, so the delivery retries lengthen;
  4. the daemon's own event list since `base` is read (before the kill) with the webhook's delivery
     attempts and its cursor on disk (sqlite3 on local.db);
  5. a systemd runtime drop-in (Restart=no) is written and the daemon gets `kill -9`. In a repetition
     with `inflight` the receiver is started first in hold mode (it takes the request and does not
     answer) and the kill is sent when the first held request has arrived;
  6. the receiver is brought up (normal mode), the drop-in is removed, `nca start` is issued at T;
  7. 35 s after T the daemon's event list since `base` is read again, with attempts and the cursor.

Command names on 1.2.2: the record's `nca webhook create --scope daemon` is `nca local-webhook create`.
The signing secret is drawn at run time, set with a PUT over the machine's own socket, passed to the
receiver by environment and written nowhere.
"""

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
OUT = Path(sys.argv[1])
HERE = Path(__file__).resolve().parent
CLIENT = f"{PREFIX}-client"
M2 = f"{PREFIX}-m2"
RECV_IP = f"{SUBNET}.30"
RECV_PORT = 9080
RECEIVER = f"http://{RECV_IP}:{RECV_PORT}/m2"
RECV_FILE = "/tmp/hooks/deliveries.jsonl"
SUB = ["daemon.started", "daemon.ready", "daemon.stopping"]
NAME = "rec025-m2"
WINDOW_S = 30
WAIT_AFTER_T_S = 35

# cycles of stop+start (3 events each); seconds the daemon stays up with the receiver down before the kill;
# kill in a send in flight; seconds the daemon stays dead after the kill
REPS = {
    1: dict(cycles=7, idle_s=5, inflight=False, dead_s=5),
    2: dict(cycles=7, idle_s=90, inflight=False, dead_s=5),
    3: dict(cycles=7, idle_s=20, inflight=True, dead_s=5),
    4: dict(cycles=8, idle_s=0, inflight=False, dead_s=30),
    5: dict(cycles=7, idle_s=70, inflight=True, dead_s=5),
}
SELECTED = [int(x) for x in os.environ.get("REPS", "1,2,3,4,5").split(",")]

OUT.mkdir(parents=True, exist_ok=True)


def now_ns() -> int:
    return time.time_ns()


def mark(what: str, **extra) -> int:
    t = now_ns()
    with (OUT / "timeline.jsonl").open("a") as f:
        f.write(json.dumps({"t_ns": t, "mark": what, **extra}) + "\n")
    print(f"[{time.strftime('%H:%M:%S')}] {what} {extra if extra else ''}", flush=True)
    return t


def run(argv: list[str], stdin: str | None = None, timeout: int = 180) -> tuple[int, str, str]:
    p = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


def m2(*cmd: str, stdin: str | None = None, timeout: int = 120) -> tuple[int, str, str]:
    return run(["docker", "exec", "-i", M2, *cmd], stdin=stdin, timeout=timeout)


def client_sh(script: str) -> tuple[int, str, str]:
    return run(["docker", "exec", CLIENT, "sh", "-c", script])


def uptime() -> str:
    return run(["uptime"])[1].strip()


# ---------------------------------------------------------------- the daemon's own list and state

def daemon_events(cursor: int) -> list[dict]:
    """Every daemon event with id > cursor, as the daemon's own list (`nca events --daemon`) gives it."""
    rc, out, err = m2("nca", "events", "--daemon", "--json", "--cursor", str(cursor), "--limit", "1000")
    if rc != 0:
        raise RuntimeError(f"nca events --daemon failed: {err.strip()[:200]}")
    page = json.loads(out)
    if page.get("next_page_token"):
        raise RuntimeError("more than one page of daemon events")
    return [{"id": e["id"], "type": e["type"], "timestamp": e["timestamp"], "data": e["data"]} for e in page["items"]]


def head_id() -> int:
    return max((e["id"] for e in daemon_events(0)), default=0)


def sub_events(events: list[dict]) -> list[dict]:
    return [e for e in events if e["type"] in SUB]


def stored_cursor() -> dict:
    rc, out, err = m2("sqlite3", "-readonly", "/var/lib/nca/local.db",
                      f"select cursor from daemon_webhook where name='{NAME}'; select max(seq) from local_event;")
    parts = out.split()
    return {"rc": rc, "cursor": int(parts[0]) if len(parts) > 0 else None,
            "newest_event": int(parts[1]) if len(parts) > 1 else None, "err": err.strip()[:200]}


def attempts() -> list[dict]:
    rc, out, _ = m2("nca", "local-webhook", "deliveries", NAME, "--json")
    if rc != 0:
        return []
    body = json.loads(out)
    return body["items"] if isinstance(body, dict) else body


def wait_socket(limit: int = 120) -> float:
    t0 = time.time()
    while time.time() - t0 < limit:
        if m2("nca", "events", "--daemon", "--json", "--limit", "1")[0] == 0:
            return time.time() - t0
        time.sleep(0.25)
    raise RuntimeError(f"the daemon did not answer on its socket in {limit} s")


def unit() -> str:
    return m2("systemctl", "show", "nca", "-p", "MainPID", "-p", "ActiveState", "-p", "SubState", "-p", "Result",
              "-p", "ExecMainCode", "-p", "ExecMainStatus", "-p", "Restart")[1].replace("\n", " ").strip()


# ---------------------------------------------------------------- the receiver

def receiver_rows() -> list[dict]:
    rc, out, _ = client_sh(f"cat {RECV_FILE} 2>/dev/null || true")
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def start_receiver(mode: str) -> None:
    client_sh(f"rm -f {RECV_FILE}.ready {RECV_FILE}.pid")
    run(["docker", "exec", "-d", "-e", "WH_SECRET", CLIENT, "python3", "/tmp/receiver.py", str(RECV_PORT), RECV_FILE, mode])
    for _ in range(60):
        if client_sh(f"test -e {RECV_FILE}.ready")[0] == 0:
            return
        time.sleep(0.25)
    raise RuntimeError("receiver did not start")


def stop_receiver() -> None:
    client_sh(f"[ -e {RECV_FILE}.pid ] && kill -9 $(cat {RECV_FILE}.pid); rm -f {RECV_FILE}.ready {RECV_FILE}.pid; true")


def receiver_reachable_from_m2() -> bool:
    rc, _, _ = m2("timeout", "3", "bash", "-c", f"echo > /dev/tcp/{RECV_IP}/{RECV_PORT}")
    return rc == 0


# ---------------------------------------------------------------- the repetitions

def held_count() -> int:
    o = client_sh(f"grep -c held_start {RECV_FILE} || true")[1].strip()
    return int(o) if o.isdigit() else 0


def accepted_ids(rows: list[dict]) -> set[int]:
    ids = set()
    for r in rows:
        if r.get("kind") == "post" and r.get("answered") == 200:
            import base64
            for ev in json.loads(base64.b64decode(r["body_b64"])):
                ids.add(ev["id"])
    return ids


def backlog_clear(since: int, limit: int = 120) -> list[int]:
    t0 = time.time()
    missing: list[int] = []
    while time.time() - t0 < limit:
        want = {e["id"] for e in sub_events(daemon_events(since))}
        missing = sorted(want - accepted_ids(receiver_rows()))
        if not missing:
            return []
        time.sleep(1)
    return missing


CYCLE_PREV: list[float] = []


def cycle(i: int, base: int) -> dict:
    # systemd refuses a sixth start within 10 s (StartLimitBurst): one start every 3 s or slower stays under it
    if CYCLE_PREV:
        time.sleep(max(0.0, 3.5 - (time.time() - CYCLE_PREV[0])))
    t0 = now_ns()
    rc_stop = m2("nca", "stop")[0]
    t1 = now_ns()
    time.sleep(1)
    rc_start = m2("nca", "start")[0]
    CYCLE_PREV[:] = [time.time()]
    t2 = now_ns()
    wait_socket()
    deadline = time.time() + 60
    n = 0
    while time.time() < deadline:
        evs = daemon_events(base)
        if evs and evs[-1]["type"] == "daemon.ready" and len(evs) >= 3 * i:
            n = len(evs)
            break
        time.sleep(0.25)
    return {"cycle": i, "rc_stop": rc_stop, "rc_start": rc_start, "stop_ms": (t1 - t0) // 1_000_000,
            "start_issued_ns": t2, "events_since_base": n}


def rep(n: int, cfg: dict, since: int) -> dict:
    r: dict = {"rep": n, "config": cfg, "uptime_start": uptime()}
    mark("rep.begin", rep=n, **cfg)
    missing = backlog_clear(since)
    r["backlog_missing_at_start"] = missing
    base = head_id()
    r["base"] = base
    r["stored_cursor_at_base"] = stored_cursor()

    stop_receiver()
    r["receiver_down_ns"] = mark("receiver.down", rep=n)
    r["receiver_reachable_from_m2_after_kill"] = receiver_reachable_from_m2()

    r["cycles"] = [cycle(i, base) for i in range(1, cfg["cycles"] + 1)]
    mark("cycles.done", rep=n)
    time.sleep(cfg["idle_s"])

    before = daemon_events(base)
    r["events_before_kill"] = before
    r["attempts_before_kill"] = attempts()
    r["stored_cursor_before_kill"] = stored_cursor()
    r["receiver_reachable_from_m2_before_kill"] = receiver_reachable_from_m2()
    r["unit_before_kill"] = unit()
    pid = m2("systemctl", "show", "nca", "-p", "MainPID", "--value")[1].strip()
    r["pid"] = pid

    out = m2("sh", "-c", "mkdir -p /run/systemd/system/nca.service.d && printf '[Service]\\nRestart=no\\n' > "
             "/run/systemd/system/nca.service.d/rec025-hold.conf && systemctl daemon-reload && "
             "systemctl show nca -p Restart -p MainPID -p DropInPaths")[1]
    r["dropin_show"] = out.strip()
    if "Restart=no" not in out:
        raise RuntimeError(f"drop-in not in effect: {out}")

    if cfg["inflight"]:
        held_before = held_count()
        start_receiver("hold")
        r["hold_receiver_up_ns"] = mark("receiver.hold_up", rep=n)
        t0 = time.time()
        held = False
        while time.time() - t0 < 600:
            if held_count() > held_before:
                held = True
                break
            time.sleep(0.15)
        r["held_seen"] = held
        r["held_wait_s"] = round(time.time() - t0, 2)
    kb = now_ns()
    rc_kill = m2("sh", "-c", f"kill -9 {pid}")[0]
    ka = now_ns()
    r["kill"] = {"before_ns": kb, "after_ns": ka, "rc": rc_kill}
    mark("daemon.killed", rep=n, pid=pid, rc=rc_kill)
    for _ in range(40):
        if m2("systemctl", "show", "nca", "-p", "MainPID", "--value")[1].strip() == "0":
            break
        time.sleep(0.25)
    r["unit_after_kill"] = unit()
    r["procs_after_kill"] = m2("sh", "-c", "for p in /proc/[0-9]*; do read -r c < $p/comm 2>/dev/null; [ \"$c\" = nca ] && echo ${p#/proc/}; done; true")[1].strip()
    time.sleep(cfg["dead_s"])
    r["stored_cursor_while_dead"] = stored_cursor()

    stop_receiver()
    start_receiver("normal")
    r["receiver_up_ns"] = mark("receiver.up", rep=n)
    r["receiver_reachable_from_m2_at_up"] = receiver_reachable_from_m2()
    m2("sh", "-c", "rm -f /run/systemd/system/nca.service.d/rec025-hold.conf; "
       "rmdir /run/systemd/system/nca.service.d 2>/dev/null; systemctl daemon-reload")
    T = now_ns()
    rc_start = m2("nca", "start")[0]
    mark("daemon.start", rep=n, rc=rc_start)
    r["T_ns"] = T
    r["start_rc"] = rc_start
    up = wait_socket()
    r["socket_up_after_T_s"] = round((now_ns() - T) / 1e9, 2)
    while now_ns() < T + WAIT_AFTER_T_S * 1_000_000_000:
        time.sleep(0.5)

    r["events_after"] = daemon_events(base)
    r["attempts_after"] = attempts()
    r["stored_cursor_after"] = stored_cursor()
    r["unit_after"] = unit()
    r["uptime_end"] = uptime()
    (OUT / f"rep-{n}.json").write_text(json.dumps(r, indent=1))
    mark("rep.end", rep=n)
    return r


def main() -> None:
    mark("uptime", text=uptime())
    secret = secrets.token_hex(16)
    os.environ["WH_SECRET"] = secret
    run(["docker", "exec", CLIENT, "sh", "-c", "rm -rf /tmp/hooks /tmp/receiver.py; mkdir -p /tmp/hooks"])
    run(["docker", "cp", str(HERE / "receiver.py"), f"{CLIENT}:/tmp/receiver.py"])
    start_receiver("normal")
    mark("receiver_up", url=RECEIVER)

    # the daemon webhook of machine 2
    rc, out, err = m2("nca", "local-webhook", "create", "--name", NAME, "--url", RECEIVER, "--events", ",".join(SUB), "--json")
    mark("create", rc=rc)
    body = json.dumps({"name": NAME, "url": RECEIVER, "events": SUB, "secret": {"secret": secret}, "scope": "daemon"})
    rc, out, err = m2("curl", "-sS", "--unix-socket", "/run/nca/nca.sock", "-X", "PUT", "-H", "content-type: application/json",
                      "--data-binary", "@-", f"http://localhost/v3/local/webhooks/{NAME}", stdin=body)
    mark("put-secret", rc=rc, answer=out[:200].replace(secret, "(secret)"))
    (OUT / "list-after-create.json").write_text(m2("nca", "local-webhook", "list", "--json")[1])
    since = head_id()
    mark("webhook_start", head=since)
    (OUT / "meta.json").write_text(json.dumps({"since": since, "name": NAME, "subscription": SUB, "window_s": WINDOW_S,
                                                "reps": {str(k): REPS[k] for k in SELECTED}}, indent=1))

    for n in SELECTED:
        rep(n, REPS[n], since)
        (OUT / "receiver.jsonl").write_text("".join(json.dumps(x) + "\n" for x in receiver_rows()))

    (OUT / "events-final.json").write_text(json.dumps(daemon_events(0), indent=1))
    (OUT / "receiver.jsonl").write_text("".join(json.dumps(x) + "\n" for x in receiver_rows()))
    mark("done", uptime=uptime())


main()
