#!/usr/bin/env python3
"""PYFT-001, live: losing the Raft leader needs no client reconfiguration.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--sdk DIR] [--out DIR] [--rounds N] [--stop-rounds N]
                                                            (cluster up: live prepare + enroll; run.sh does it all)

Run on the WSL host. Three controllers m1, m2, m4 (machine ids 0000000000000001, ...02, ...04) and a worker m3. The
SDK is attached to one FOLLOWER (a fixed https://<ip>:7400 for the whole episode, never changed). The key is read in
memory from the live work directory and never printed. Exit 0 when every expectation holds.

EXPECTATIONS (fixed before the run; sources: the record PYFT-001, docs/api/v2.md sections 5 and 6.2 which docs/api/v3.md
keeps, sdk/python/src/nabedra_container_apps/_transport.py, daemon/src/raft/mod.rs, daemon/src/api/v2/*.rs at 99c364ed)

Terms. "A daemon's own view" is `nca --json cluster status` run on that machine (local socket, local state).
"The SDK's view" is `Cluster.status()` through the attached follower. The SDK uses its defaults: timeout 30 s per
request, 5 attempts, backoff 0.5, 1, 2, 4 s (up to 20 % more), one free resend when a kept-alive connection died
before any answer byte, the same Idempotency-Key on every attempt of a write. Election timeout of the daemon: 1 to 2 s,
propose timeout 10 s (daemon/src/lib.rs). The reading table of the backlog README maps `apps.deploy` to
`cluster.deploy(...)`; the record's `nca stop` is the CLI command `nca stop` (it runs `systemctl stop nca`; `nca start`
is its counterpart); nothing else in the record needs a mapping. `cluster.deploy` is a repeatable write like
`secrets.set` (_transport write="repeatable").

Which reads need the leader. `apps.list` (GET /v3/apps) calls `read_barrier` (api/v2/apps_write.rs `list`): a ReadIndex
confirmed by a quorum through the leader, so it needs a leader. During an election the voter waits for a new leader for
`leader_wait` = max(propose_timeout, 2 x election_timeout_max) = 10 s, then answers 503 `unavailable`, which the SDK
retries (reads retry on 503, 504 and a broken connection). `status()` (GET /v3/cluster/status) takes no barrier: it is
the voter's local state (`cluster_overview` and `raft.status_view`), so it answers at once, and its `leader_id` is
what that voter currently believes (the old leader for up to one election timeout, then null, then the new one).
docs/api/v3.md has no sentence about reads during an election. The only text is v2.md section 6.2 "Reads retry on the
same conditions", and `read_barrier`'s own comment "a read during an election waits for the new leader within its
budget". So the promise tested is the record's: reads keep working = `apps.list` raises nothing; its duration is recorded.

Faults, each on the leader L, with the SDK attached to a follower F, 5 times each, rounds interleaved
(stop, pause, firewall, stop, pause, ...) so that load is spread:
  stop      `nca stop` on L (daemon stops, port 7400 refuses, gossip stops, containers keep running). Restore `nca start`.
  pause     `docker pause` of L's machine container (every process frozen; the kernel still completes TCP handshakes,
            nothing answers, gossip stops). Restore `docker unpause`.
  firewall  iptables inside L's own network namespace, both directions: DROP of tcp dport 7400 and tcp sport 7400 in
            INPUT and in OUTPUT. A drop of INPUT dport 7400 alone would not do: the followers could not reach L, but L
            would still send its heartbeats (outbound tcp to the followers' 7400, answered on the same connection),
            so the followers would keep hearing it and no election would start. With both directions L neither sends
            nor receives raft. 7400/udp (gossip) is not touched: two counting rules (no target) on udp dport 7400 in
            INPUT and OUTPUT count the packets, and the check reads them. Expected: they grow in both directions,
            i.e. gossip stays open and L stays a live member in the gossip view while it is out of Raft. L itself is
            expected to keep believing it leads until the rule is removed (a leader stuck without quorum stays leader,
            info.rs comment), so its own view is recorded and not judged; the SDK's view must show the new leader.
            Restore: the six rules are deleted.
Before each fault: the SDK's `status().leader_id` must equal the leader in the own views of all three daemons, and that
is the machine about to fail. After each fault the machine is restored and all three must be voters, have the same
leader and revision, every machine must serve the same `secrets.get` version through its own read barrier (caught up)
before the next episode starts.

Writes (E-W). 0.3 s after the fault command is issued (T0) two writes start in parallel on the attached Cluster,
`secrets.set` and `cluster.deploy` of a scale-0 App whose env changes each time (so it is a real commit). Each runs the
sequence of the record: call 1 must succeed within 35 s of T0, or raise exactly UnavailableError within 35 s of T0 and
the next call (same arguments, new key) must succeed within 30 s. Any other exception class (TransportError,
UnknownOutcomeError ...) fails. Expected: a TransparentRetry, not an exception: the call succeeds; a failed first
attempt is a 503 `unavailable` or 504 `unknown_outcome` from F, or a closed connection; every attempt of a call carries
the same Idempotency-Key. Expected number of attempts: 1 to 3 (election done within about 5 s, backoff 0.5, 1, 2 s);
UnavailableError only if the election outlasts 5 attempts. Recorded, not judged: class, start offset, duration,
attempts (offset, duration, status, error code, key prefix of 8 hex characters) of every write.

Leader (E-L). The SDK's `status().leader_id` is, when the writes are done (and in any case within 35 s of T0),
neither L nor null, and equals the new leader in the own views of the two surviving machines. Expected time until the
SDK sees it: 2 to 6 s (election timeout 1 to 2 s plus a vote round); stop may be faster because a stopping leader hands
over. Not judged by itself: only the 35 s bound. The load average is recorded at the start, at T0 and at the end of
every episode; a late election is read together with it, no bound is relaxed afterwards.

Reads (E-R). A second thread reads `apps.list` and `status()` alternately on its own Cluster attached to F, from 3 s
before T0 until the episode is settled again; a third thread polls `status()` every 0.5 s to time the leader change.
Pass: 0 exceptions of `apps.list` in the whole window. Expected: `apps.list` calls that start in the first seconds of
the election take up to about 10 to 12 s (a barrier that waits for the new leader), the others under 1 s;
`status()` answers in under 2 s every time.

Ten calls (E-10). After the writes are done and the new leader is visible, 10 sequential calls on the same Cluster
(alternating `secrets.set`, `apps.list`, five each, starting with `secrets.set`) all succeed and each takes under 2 s,
while L is still faulted (two voters left).

Attached controller stops (E-A), 5 times, on a follower F that the SDK is attached to, the leader unchanged: `nca stop`
on F; then the next call (`secrets.set`) raises exactly TransportError within timeout + 5 s = 35 s, and so does the
call after it (`apps.list`); `nca start` on F and wait until its local socket answers; the first call after that on the
same Cluster object succeeds. Expected: each refused call takes 8 to 9 s (5 attempts, 7.5 s of backoff, no waiting
for a timeout). Recorded, not judged: 10 more calls after the restart and their durations.
Extra, once, labelled so (not a sentence of the record): `docker pause` of the attached controller instead. Expected:
TransportError only after about 150 s (5 attempts of 30 s each), so the 35 s bound does NOT hold for a frozen
controller; the record says "stops" and the bound is judged for `nca stop` only.

Negative control: a copy of the SDK where, once any attempt of a call has failed (no answer, 503 or 504), the client
stays disconnected: every later attempt raises TransportError without connecting (mutate.py). It runs the same check
(2 rounds per fault, 1 stop round; decided before the control ran, to make a failed first attempt likely). Expected: where the product's first attempt fails in an episode, the mutant fails
E-W (a TransportError, not UnavailableError, from the retry) and E-10 (ten TransportErrors); in E-A it fails "the first
call after the restart succeeds". If in the product no episode shows a failed first attempt, the control's E-10 failure
cannot show in the leader episodes and the control's failure is then E-A only: that is stated in the evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
parser = argparse.ArgumentParser()
parser.add_argument("--sdk", default=None, help="directory that holds the package nabedra_container_apps (a mutant)")
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-001"))
parser.add_argument("--rounds", type=int, default=5, help="episodes per fault")
parser.add_argument("--stop-rounds", type=int, default=5, help="rounds of the attached-controller-stops part")
parser.add_argument("--faults", default="stop,pause,firewall", help="comma list; `none` is a no-fault baseline")
parser.add_argument("--no-extra", action="store_true", help="skip the frozen-attached-controller probe")
parser.add_argument("--plumbing", action="store_true", help="harness test only: firewall rules on a follower, no leader fault")
ARGS = parser.parse_args()
if ARGS.sdk:
    os.environ["NCA_SDK_SRC"] = str(Path(ARGS.sdk).resolve())
os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
sys.dont_write_bytecode = True

import live  # noqa: E402  (shared/live.py: uses LIVE_PREFIX and LIVE_SUBNET_PREFIX)
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors
import nabedra_container_apps._transport as tr  # noqa: E402

OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
ROWS_FILE = open(OUT / "rows.jsonl", "w", encoding="utf-8")
FAILURES: list[str] = []
LOCK = threading.Lock()
CTRL = ["m1", "m2", "m4"]
MID = {"m1": "0000000000000001", "m2": "0000000000000002", "m4": "0000000000000004"}
OF_ID = {v: k for k, v in MID.items()}
REGISTRY = f"{live.SUBNET}.29:5000"
IMAGE = f"{REGISTRY}/live/busybox:stable"
SEC = "pyft001-sec"
APP = "pyft001-app"
REQUEST_TIMEOUT = 30.0  # the SDK default `Cluster(timeout="30s")`
STOP_BOUND = REQUEST_TIMEOUT + 5
WRITE_FIRST_BOUND = 35.0
WRITE_NEXT_BOUND = 30.0
TEN_BOUND = 2.0


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def emit(kind, **fields):
    with LOCK:
        ROWS_FILE.write(json.dumps(dict(kind=kind, **fields), default=str, sort_keys=True) + "\n")
        ROWS_FILE.flush()


def check(name, cond, detail=""):
    say("CHECK", name=name, ok=bool(cond), detail=detail)
    if not cond:
        with LOCK:
            FAILURES.append(f"{name}: {detail}")
    return bool(cond)


def uptime() -> str:
    return os.popen("uptime").read().strip()


def load1() -> float:
    return os.getloadavg()[0]


# -- the SDK's own send, observed: one record per attempt ---------------------------------------------------------
LOCAL = threading.local()
CIDS = itertools.count(1)
ATTEMPTS: dict[int, list[dict]] = {}
_ORIGINAL_ATTEMPT = tr.Transport._attempt


def _observed_attempt(self, method, target, payload, key, if_match, deadline, stream, redact):
    cid = getattr(LOCAL, "cid", None)
    t0 = time.monotonic()
    record = dict(t0=t0, method=method, path=target.split("?")[0], key=(key[:8] if key else None))
    try:
        answer = _ORIGINAL_ATTEMPT(self, method, target, payload, key, if_match, deadline, stream, redact)
    except BaseException as error:  # noqa: BLE001
        record.update(dur=time.monotonic() - t0, outcome=type(error).__name__,
                      detail=str(getattr(error, "detail", error))[:110], sent=getattr(error, "sent", None))
        if cid is not None:
            ATTEMPTS[cid].append(record)
        raise
    record.update(dur=time.monotonic() - t0, outcome="answer", status=answer.status)
    if answer.status >= 300:
        try:
            body = json.loads(answer.body)["error"]
            record.update(code=body.get("code"), detail=str(body.get("message"))[:110])
        except Exception:  # noqa: BLE001
            pass
    if cid is not None:
        ATTEMPTS[cid].append(record)
    return answer


tr.Transport._attempt = _observed_attempt


def run_call(label, fn, **extra):
    """One SDK call; every attempt it makes is recorded. Returns (row, value)."""
    cid = next(CIDS)
    ATTEMPTS[cid] = []
    LOCAL.cid = cid
    t0 = time.monotonic()
    exc, value = None, None
    try:
        value = fn()
    except Exception as e:  # noqa: BLE001
        exc = e
    t1 = time.monotonic()
    LOCAL.cid = None
    attempts = ATTEMPTS.pop(cid)
    keys = sorted({a["key"] for a in attempts if a["key"]})
    row = dict(label=label, t0=t0, t1=t1, dur=t1 - t0, ok=exc is None, exc=type(exc).__name__ if exc else None,
               exc_exact=exc, msg=(getattr(exc, "message", None) or str(exc))[:140] if exc else None,
               status=getattr(exc, "status", None) if exc else None, code=getattr(exc, "code", None) if exc else None,
               attempts=attempts, n_attempts=len(attempts), keys=keys, load=round(load1(), 2), **extra)
    return row, value


def public(row, t_zero):
    """The row as written to the evidence: times relative to ``t_zero``."""
    r = {k: v for k, v in row.items() if k not in ("exc_exact", "t0", "t1", "attempts")}
    r["start"] = round(row["t0"] - t_zero, 3)
    r["end"] = round(row["t1"] - t_zero, 3)
    r["dur"] = round(row["dur"], 3)
    r["attempts"] = [
        {**{k: v for k, v in a.items() if k not in ("t0", "dur")}, "at": round(a["t0"] - row["t0"], 3), "dur": round(a["dur"], 3)}
        for a in row["attempts"]
    ]
    return r


def cluster(machine, timeout=None):
    kw = {} if timeout is None else {"timeout": timeout}
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key(), **kw)


# -- the daemons' own views ----------------------------------------------------------------------------------------
def view(m):
    try:
        return live.cli(m, "cluster", "status", timeout=20)
    except Exception:  # noqa: BLE001  (daemon down, container paused)
        return None


def views(ms=CTRL):
    out: dict = {}
    threads = [threading.Thread(target=lambda m=m: out.__setitem__(m, view(m))) for m in ms]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {m: out[m] for m in ms}


def brief(vs):
    return {m: (None if v is None else dict(leader=OF_ID.get(v.get("leader_id"), v.get("leader_id")),
                                            voters=len(v.get("voter_ids", [])), quorum=v.get("quorum_available"),
                                            revision=v.get("revision"))) for m, v in vs.items()}


def settled(c) -> tuple[bool, str]:
    vs = views()
    if any(v is None for v in vs.values()):
        return False, f"no view from {[m for m, v in vs.items() if v is None]}"
    leaders = {v["leader_id"] for v in vs.values()}
    if len(leaders) != 1 or None in leaders:
        return False, f"leaders {brief(vs)}"
    if any(len(v["voter_ids"]) != 3 or not v["quorum_available"] for v in vs.values()):
        return False, f"voters or quorum {brief(vs)}"
    if len({v["revision"] for v in vs.values()}) != 1:
        return False, f"revisions {brief(vs)}"
    st = c.status()
    if st.leader_id not in leaders or len(st.voter_ids) != 3 or not st.quorum_available:
        return False, f"sdk view leader {st.leader_id}"
    machines = live.cli("m1", "machines")["items"]
    roles = sorted(str(m["raft_role"]) for m in machines if m["role"] == "controller")
    if roles != ["follower", "follower", "leader"] or any(m["state"] != "active" for m in machines):
        return False, f"machines {roles} {[m['state'] for m in machines]}"
    return True, "ok"


def caught_up() -> tuple[bool, dict]:
    """Every controller serves the same secret version through its own read barrier."""
    seen = {}
    for m in CTRL:
        c = cluster(m)
        try:
            seen[m] = c.secrets.get(SEC).version
        except Exception as e:  # noqa: BLE001
            seen[m] = f"{type(e).__name__}"
        finally:
            c.close()
    return len({str(v) for v in seen.values()}) == 1 and all(isinstance(v, int) for v in seen.values()), seen


def settle(c, timeout=240.0) -> float:
    """Wait until all three are voters, agree on the leader and the revision, and are caught up. Seconds taken."""
    t0 = time.monotonic()
    last = ""
    good = 0
    while time.monotonic() - t0 < timeout:
        try:
            ok, last = settled(c)
            if ok:
                ok, seen = caught_up()
                last = f"versions {seen}"
        except Exception as e:  # noqa: BLE001
            ok, last = False, f"{type(e).__name__}: {e}"
        good = good + 1 if ok else 0
        if good >= 2:
            return time.monotonic() - t0
        time.sleep(2)
    raise TimeoutError(f"not settled after {timeout} s: {last}")


# -- the threads of an episode -------------------------------------------------------------------------------------
POLLERS: list = []


class Poller(threading.Thread):
    """Reads in a loop on a Cluster of its own attached to ``machine``. ``mode`` reads: apps.list and status alternately,
    or status only (the monitor that times the leader change)."""

    def __init__(self, machine, mode, pause):
        super().__init__(daemon=True)
        self.machine, self.mode, self.pause = machine, mode, pause
        self.stop_event = threading.Event()
        self.rows: list[dict] = []
        POLLERS.append(self)

    def run(self):
        c = cluster(self.machine)
        calls = [("status", lambda: c.status())]
        if self.mode == "reader":
            calls = [("apps.list", lambda: len(list(c.apps.list()))), ("status", lambda: c.status())]
        while not self.stop_event.is_set():
            for label, fn in calls:
                if self.stop_event.is_set():
                    break
                row, value = run_call(f"{self.mode}:{label}", fn)
                row["leader_id"] = getattr(value, "leader_id", None) if row["ok"] and label == "status" else None
                row["items"] = value if row["ok"] and label == "apps.list" else None
                self.rows.append(row)
            self.stop_event.wait(self.pause)
        c.close()

    def finish(self):
        self.stop_event.set()
        self.join(timeout=200)


def write_sequence(name, make, t_zero, delay):
    """The record's sequence. ``make(n)`` is the n-th call."""
    time.sleep(delay)
    rows = []
    row1, _ = run_call(f"{name}#1", make(1), seq=1)
    rows.append(row1)
    if row1["ok"]:
        ok = row1["t1"] - t_zero <= WRITE_FIRST_BOUND
        verdict = "success at call 1" + ("" if ok else f" but after {row1['t1'] - t_zero:.1f} s")
    elif type(row1["exc_exact"]) is errors.UnavailableError:
        row2, _ = run_call(f"{name}#2", make(2), seq=2)
        rows.append(row2)
        ok = (row1["t1"] - t_zero <= WRITE_FIRST_BOUND) and row2["ok"] and (row2["t1"] - row1["t1"] <= WRITE_NEXT_BOUND)
        verdict = f"UnavailableError at call 1, call 2 {'succeeded' if row2['ok'] else 'raised ' + str(row2['exc'])}"
    else:
        ok = False
        verdict = f"call 1 raised {row1['exc']} (not UnavailableError)"
    return dict(name=name, ok=ok, verdict=verdict, rows=rows)


def secrets_call(ep):
    def make(n):
        c = CURRENT["cluster"]
        return lambda: c.secrets.set(SEC, f"pyft001-{ep}-w{n}")
    return make


def deploy_call(ep):
    def make(n):
        c = CURRENT["cluster"]
        app = nca.App(APP, image=IMAGE, command=["sh", "-c", "sleep 3600"], port=None, scale=0,
                      env={"EPISODE": ep, "CALL": str(n)}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
        return lambda: c.deploy(app)
    return make


CURRENT: dict = {}


# -- faults ---------------------------------------------------------------------------------------------------------
FW_DROPS = [("INPUT", "--dport"), ("INPUT", "--sport"), ("OUTPUT", "--dport"), ("OUTPUT", "--sport")]
FW_COUNT = [("INPUT", "pyft001-udp-in"), ("OUTPUT", "pyft001-udp-out")]


def fw_rules(add: bool) -> str:
    op = "-I {chain} 1" if add else "-D {chain}"
    lines = []
    for chain, comment in FW_COUNT:
        lines.append("iptables " + op.format(chain=chain) + f" -p udp --dport 7400 -m comment --comment {comment}")
    for chain, side in FW_DROPS:
        lines.append("iptables " + op.format(chain=chain) + f" -p tcp {side} 7400 -j DROP")
    return "; ".join(lines)


def fw_counters(m) -> dict:
    out = {}
    for chain in ("INPUT", "OUTPUT"):
        text = live.mx(m, "iptables", "-L", chain, "-n", "-v", "-x", check=False)
        for line in text.splitlines():
            cols = line.split()
            if len(cols) > 3 and cols[0].isdigit():
                if "pyft001-udp-in" in line:
                    out["udp_in_pkts"] = int(cols[0])
                elif "pyft001-udp-out" in line:
                    out["udp_out_pkts"] = int(cols[0])
                elif "DROP" in line and ("dpt:7400" in line or "spt:7400" in line):
                    key = f"drop_{chain.lower()}_{'dpt' if 'dpt:7400' in line else 'spt'}"
                    out[key] = int(cols[0])
    return out


def tcp_probe(frm, to_ip) -> str:
    """Can machine ``frm`` open tcp 7400 on ``to_ip`` within 3 s?"""
    r = subprocess.run(["docker", "exec", live.container(frm), "timeout", "3", "bash", "-c",
                        f"exec 3<>/dev/tcp/{to_ip}/7400"], capture_output=True, text=True, timeout=30)
    return "open" if r.returncode == 0 else f"blocked (exit {r.returncode})"


def wait_local(m, timeout=120):
    live.wait_until(f"{m} local socket answers", lambda: view(m) is not None, timeout, 1)


def apply_fault(fault, m):
    t = time.monotonic()
    if fault == "stop":
        live.mx(m, "nca", "stop", timeout=180)
    elif fault == "pause":
        subprocess.run(["docker", "pause", live.container(m)], check=True, capture_output=True, timeout=60)
    elif fault == "firewall":
        live.mx(m, "sh", "-c", fw_rules(True))
    elif fault == "none":
        pass
    return time.monotonic() - t


def restore_fault(fault, m):
    t = time.monotonic()
    if fault == "stop":
        live.mx(m, "nca", "start", timeout=180)
        wait_local(m)
    elif fault == "pause":
        subprocess.run(["docker", "unpause", live.container(m)], check=True, capture_output=True, timeout=60)
        wait_local(m)
    elif fault == "firewall":
        live.mx(m, "sh", "-c", fw_rules(False), check=False)
    return time.monotonic() - t


# -- one episode ----------------------------------------------------------------------------------------------------
def episode(fault, rnd, index):
    ep = f"{fault}-{rnd}"
    info: dict = dict(ep=ep, fault=fault, round=rnd, uptime_start=uptime(), load_start=round(load1(), 2))
    say("EPISODE-START", **info)
    probe = cluster("m1")
    try:
        info["settle_before_s"] = round(settle(probe), 1)
    finally:
        probe.close()
    # precondition: the SDK's leader, the three own views and the machine about to fail agree
    vs = views()
    leaders = {v["leader_id"] for v in vs.values() if v}
    leader_m = OF_ID.get(next(iter(leaders))) if len(leaders) == 1 else None
    followers = [m for m in CTRL if m != leader_m]
    attached = followers[index % len(followers)] if leader_m else None
    c = cluster(attached)
    CURRENT["cluster"] = c
    st = c.status()
    pre_ok = bool(leader_m) and st.leader_id == MID[leader_m] and all(v and v["leader_id"] == MID[leader_m] for v in vs.values())
    info.update(leader=leader_m, attached=attached, precondition=dict(sdk=OF_ID.get(st.leader_id), views=brief(vs), ok=pre_ok))
    check(f"{ep}: precondition (SDK leader_id equals the daemons' own views, a follower is attached)", pre_ok, json.dumps(info["precondition"], default=str))
    if not pre_ok:
        c.close()
        return info
    reader = Poller(attached, "reader", 0.3)
    monitor = Poller(attached, "monitor", 0.5)
    reader.start()
    monitor.start()
    time.sleep(3.0)
    fault_info: dict = {}
    fw_before: dict = {}
    if fault == "firewall":
        # the counters of the rules do not exist yet: read them after the rules are in, then again at the end
        pass
    holder: dict = {}
    t_zero = time.monotonic()
    wall_zero = time.time()
    info["uptime_t0"] = uptime()
    info["load_t0"] = round(load1(), 2)

    def do_fault():
        holder["cmd_s"] = apply_fault(fault, leader_m)

    ft = threading.Thread(target=do_fault)
    ft.start()
    results: dict = {}
    wt = [threading.Thread(target=lambda n=n, mk=mk: results.__setitem__(n, write_sequence(n, mk, t_zero, 0.3)))
          for n, mk in (("secrets.set", secrets_call(ep)), ("cluster.deploy", deploy_call(ep)))]
    for t in wt:
        t.start()
    for t in wt:
        t.join()
    ft.join()
    info["fault_command_s"] = round(holder.get("cmd_s", -1), 2)
    t_writes_done = time.monotonic() - t_zero
    # wait (bounded by T0 + 35 s) for the SDK to show a leader that is neither L nor null
    new_leader, t_change = None, None
    while time.monotonic() - t_zero <= WRITE_FIRST_BOUND:
        for r in monitor.rows:
            if r["ok"] and r["t0"] >= t_zero and r["leader_id"] not in (None, MID[leader_m]):
                new_leader, t_change = r["leader_id"], r["t0"] - t_zero
                break
        if new_leader:
            break
        time.sleep(0.25)
    # the 10 calls, with the fault still in place
    ten = []
    for i in range(10):
        if i % 2 == 0:
            row, _ = run_call(f"ten#{i + 1}:secrets.set", lambda i=i: c.secrets.set(SEC, f"pyft001-{ep}-t{i}"), step=i + 1)
        else:
            row, _ = run_call(f"ten#{i + 1}:apps.list", lambda: len(list(c.apps.list())), step=i + 1)
        ten.append(row)
    _, st_after = run_call("status after the 10 calls", lambda: c.status())
    survivors = [m for m in CTRL if m != leader_m]
    vs_after = views(CTRL)
    surv_leaders = {OF_ID.get(vs_after[m]["leader_id"], vs_after[m]["leader_id"]) if vs_after[m] else None for m in survivors}
    info["views_during"] = brief(vs_after)
    if fault == "firewall":
        fault_info["counters_during"] = fw_counters(leader_m)
        fault_info["tcp_probe_from_survivor"] = {s: tcp_probe(s, live.ip_of(leader_m)) for s in survivors}
        time.sleep(1.0)
        c2 = fw_counters(leader_m)
        fault_info["counters_1s_later"] = c2
        fault_info["old_leader_own_view"] = brief({leader_m: vs_after[leader_m]})[leader_m]
    t_fault_end = time.monotonic() - t_zero
    # restore
    info["restore_s"] = round(restore_fault(fault, leader_m), 2)
    if fault == "firewall":
        info["rules_left_after_restore"] = live.mx(leader_m, "iptables", "-S").count("7400")
        check(f"{ep}: the firewall rules are gone after the restore", info["rules_left_after_restore"] == 0, str(info["rules_left_after_restore"]))
    sp = cluster(attached)  # a client of its own: the episode's client may be the thing under test (the control's)
    try:
        info["settle_after_s"] = round(settle(sp), 1)
    finally:
        sp.close()
    info["uptime_end"] = uptime()
    info["load_end"] = round(load1(), 2)
    time.sleep(1.0)
    reader.finish()
    monitor.finish()
    # -- judge
    all_rows = []
    for res in results.values():
        all_rows += res["rows"]
    w_ok = {n: res["ok"] for n, res in results.items()}
    for n, res in results.items():
        check(f"{ep}: {n} succeeded, or UnavailableError then success (35 s / 30 s)", res["ok"], res["verdict"])
        for row in res["rows"]:
            check(f"{ep}: {row['label']} sent at least one request (harness guard)", row["n_attempts"] >= 1 and len(row["keys"]) == 1, f"attempts {row['n_attempts']}, keys {len(row['keys'])}")
            if row["n_attempts"] > 1 and row["keys"]:
                check(f"{ep}: {row['label']} one Idempotency-Key on all {row['n_attempts']} attempts", len(row["keys"]) == 1, str(row["keys"]))
    check(f"{ep}: leader_id differs and names the new leader", bool(new_leader) and st_after is not None and st_after.leader_id == new_leader
          and st_after.leader_id != MID[leader_m] and surv_leaders == {OF_ID.get(new_leader)},
          f"old {leader_m}, sdk now {OF_ID.get(getattr(st_after, 'leader_id', None))}, first seen at {t_change}, survivors' own views {sorted(map(str, surv_leaders))}")
    reads = [r for r in reader.rows if r["t0"] >= t_zero - 3.5]
    lists = [r for r in reads if r["label"] == "reader:apps.list"]
    stats = [r for r in reads if r["label"] == "reader:status"]
    check(f"{ep}: apps.list worked throughout ({len(lists)} calls)", all(r["ok"] for r in lists),
          str([(r["exc"], round(r["t0"] - t_zero, 1)) for r in lists if not r["ok"]]))
    check(f"{ep}: the 10 calls after the leader change all succeed", all(r["ok"] for r in ten), str([r["exc"] for r in ten if not r["ok"]]))
    check(f"{ep}: the 10 calls each take under {TEN_BOUND} s", all(r["dur"] < TEN_BOUND for r in ten),
          f"max {max(r['dur'] for r in ten):.2f} s, durations {[round(r['dur'], 2) for r in ten]}")
    info.update(fault_info)
    info.update(
        new_leader=OF_ID.get(new_leader), leader_change_s=None if t_change is None else round(t_change, 2),
        writes_done_s=round(t_writes_done, 2), fault_end_s=round(t_fault_end, 1),
        writes={n: dict(ok=r["ok"], verdict=r["verdict"], calls=[dict(label=x["label"], ok=x["ok"], exc=x["exc"], start=round(x["t0"] - t_zero, 2),
                                                                      dur=round(x["dur"], 2), attempts=x["n_attempts"], keys=x["keys"])
                                                                 for x in r["rows"]]) for n, r in results.items()},
        reads=dict(apps_list=len(lists), apps_list_errors=sum(not r["ok"] for r in lists),
                   apps_list_max_s=round(max((r["dur"] for r in lists), default=0), 2),
                   apps_list_slow_gt2=sum(r["dur"] > 2 for r in lists),
                   status=len(stats), status_errors=sum(not r["ok"] for r in stats),
                   status_max_s=round(max((r["dur"] for r in stats), default=0), 2)),
        ten=dict(max_s=round(max(r["dur"] for r in ten), 2), errors=sum(not r["ok"] for r in ten)),
        leader_timeline=[(round(r["t0"] - t_zero, 2), OF_ID.get(r["leader_id"], r["leader_id"])) for r in
                         _changes(monitor.rows)],
    )
    for label, rows in (("write", all_rows), ("ten", ten), ("reader", reader.rows), ("monitor", monitor.rows)):
        for r in rows:
            pr = public(r, t_zero)
            if pr.get("leader_id"):
                pr["leader_id"] = OF_ID.get(pr["leader_id"], pr["leader_id"])
            emit("call", ep=ep, group=label, **pr)
    emit("episode", **info)
    say("EPISODE-END", ep=ep, leader=leader_m, new=OF_ID.get(new_leader), change_s=info["leader_change_s"], writes=w_ok,
        reads=info["reads"], ten=info["ten"], load=(info["load_t0"], info["load_end"]))
    c.close()
    return info


def _changes(rows):
    out, last = [], object()
    for r in rows:
        if r["ok"] and r["leader_id"] != last:
            out.append(r)
            last = r["leader_id"]
    return out


# -- the attached controller stops ----------------------------------------------------------------------------------
def stop_round(rnd, extra_pause=False):
    ep = ("pausedF" if extra_pause else "stopF") + f"-{rnd}"
    info: dict = dict(ep=ep, uptime_start=uptime(), load_start=round(load1(), 2))
    probe = cluster("m1")
    try:
        info["settle_before_s"] = round(settle(probe), 1)
    finally:
        probe.close()
    vs = views()
    leader_m = OF_ID[next(iter({v["leader_id"] for v in vs.values()}))]
    followers = [m for m in CTRL if m != leader_m]
    f = followers[rnd % 2]
    c = cluster(f)
    CURRENT["cluster"] = c
    warm, _ = run_call(f"{ep}:warm secrets.set", lambda: c.secrets.set(SEC, f"pyft001-{ep}-warm"))
    info.update(leader=leader_m, attached=f, warm_ok=warm["ok"])
    check(f"{ep}: attached to follower {f} (leader {leader_m}), warm call succeeds", warm["ok"])
    t_zero = time.monotonic()
    if extra_pause:
        subprocess.run(["docker", "pause", live.container(f)], check=True, capture_output=True, timeout=60)
    else:
        live.mx(f, "nca", "stop", timeout=180)
    info["fault_command_s"] = round(time.monotonic() - t_zero, 2)
    r_write, _ = run_call(f"{ep}:secrets.set while stopped", lambda: c.secrets.set(SEC, f"pyft001-{ep}-down"))
    rows = [r_write]
    if not extra_pause:
        r_read, _ = run_call(f"{ep}:apps.list while stopped", lambda: len(list(c.apps.list())))
        rows.append(r_read)
    judged = not extra_pause
    for r in rows:
        exact = type(r["exc_exact"]) is errors.TransportError
        if judged:
            check(f"{ep}: {r['label']} raises exactly TransportError within {STOP_BOUND:.0f} s", exact and r["dur"] <= STOP_BOUND,
                  f"raised {r['exc']} after {r['dur']:.1f} s, {r['n_attempts']} attempts: {[a.get('detail') for a in r['attempts'][:2]]}")
        else:
            say("EXTRA", label=r["label"], raised=r["exc"], seconds=round(r["dur"], 1), attempts=r["n_attempts"],
                within_bound=bool(exact and r["dur"] <= STOP_BOUND))
    if extra_pause:
        subprocess.run(["docker", "unpause", live.container(f)], check=True, capture_output=True, timeout=60)
        wait_local(f)
    else:
        live.mx(f, "nca", "start", timeout=180)
        wait_local(f)
    first, _ = run_call(f"{ep}:first call after restart", lambda: c.secrets.set(SEC, f"pyft001-{ep}-back"))
    rows.append(first)
    if judged:
        check(f"{ep}: the first call after the restart succeeds", first["ok"], f"{first['exc']} after {first['dur']:.1f} s, {first['n_attempts']} attempts")
    else:
        say("EXTRA", label=first["label"], ok=first["ok"], seconds=round(first["dur"], 1))
    ten = []
    for i in range(10):
        if i % 2 == 0:
            row, _ = run_call(f"{ep}:after#{i + 1}:secrets.set", lambda i=i: c.secrets.set(SEC, f"pyft001-{ep}-a{i}"))
        else:
            row, _ = run_call(f"{ep}:after#{i + 1}:apps.list", lambda: len(list(c.apps.list())))
        ten.append(row)
    rows += ten
    say("AFTER-RESTART-10", ep=ep, ok=sum(r["ok"] for r in ten), max_s=round(max(r["dur"] for r in ten), 2), classes=sorted({str(r["exc"]) for r in ten}))
    info["after_restart_10"] = dict(ok=sum(r["ok"] for r in ten), max_s=round(max(r["dur"] for r in ten), 2))
    for r in rows:
        emit("call", ep=ep, group="attached-stop", **public(r, t_zero))
    _, st = run_call(f"{ep}:status at the end", lambda: c.status())
    info["leader_after"] = OF_ID.get(getattr(st, "leader_id", None))
    c.close()
    info["settle_after_s"] = close_after_settle()
    info["uptime_end"] = uptime()
    info["load_end"] = round(load1(), 2)
    info["calls"] = [dict(label=r["label"], ok=r["ok"], exc=r["exc"], dur=round(r["dur"], 2), attempts=r["n_attempts"]) for r in rows[:3]]
    emit("episode", **info)
    say("STOP-ROUND-END", **info)
    return info


def plumbing():
    """Harness test: firewall rules on a follower, counters, probe, removal. No leader is touched."""
    c = cluster("m1")
    settle(c)
    vs = views()
    leader_m = OF_ID[next(iter({v["leader_id"] for v in vs.values()}))]
    f = [m for m in CTRL if m != leader_m][0]
    other = [m for m in CTRL if m not in (f,)][0]
    say("PLUMBING", follower=f, probe_before=tcp_probe(other, live.ip_of(f)))
    live.mx(f, "sh", "-c", fw_rules(True))
    time.sleep(3)
    say("PLUMBING", probe_during=tcp_probe(other, live.ip_of(f)), counters=fw_counters(f))
    live.mx(f, "sh", "-c", fw_rules(False))
    say("PLUMBING", probe_after=tcp_probe(other, live.ip_of(f)), rules_left=live.mx(f, "iptables", "-S", "INPUT").count("7400"))
    c.secrets.set(SEC, "pyft001-plumbing")
    row, _ = run_call("plumbing deploy", lambda: c.deploy(nca.App(APP, image=IMAGE, command=["sh", "-c", "sleep 3600"], port=None, scale=0,
                                                                 env={"EPISODE": "plumbing"}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")))
    say("PLUMBING", deploy_ok=row["ok"], exc=row["exc"], msg=row["msg"], dur=round(row["dur"], 2))
    settle(c)
    c.close()


def rescue():
    """After an exception inside an episode: stop the reader threads and undo every fault on every controller."""
    for p in POLLERS:
        p.stop_event.set()
    for m in CTRL:
        subprocess.run(["docker", "unpause", live.container(m)], capture_output=True, timeout=60)
        subprocess.run(["docker", "exec", live.container(m), "sh", "-c", "nca start; " + fw_rules(False)], capture_output=True, timeout=200)


def close_after_settle(machine="m1"):
    probe = cluster(machine)
    try:
        return round(settle(probe), 1)
    finally:
        probe.close()


def main():
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    say("START", sdk=nca.__version__, tree_sha256=h.hexdigest(), python=sys.version.split()[0], uptime=uptime(),
        prefix=live.PREFIX, subnet=live.SUBNET, rounds=ARGS.rounds, stop_rounds=ARGS.stop_rounds, faults=ARGS.faults)
    binary = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    say("BINARY", sha256=binary, version=live.mx("m1", "nca", "--version").strip())
    c = cluster("m1")
    live.wait_until("cluster up", lambda: settled(c)[0], 180, 3)
    c.secrets.set(SEC, "pyft001-start")
    settle(c)
    c.close()
    if ARGS.plumbing:
        plumbing()
        return 0
    faults = [f for f in ARGS.faults.split(",") if f]
    infos = []
    index = 0
    for rnd in range(1, ARGS.rounds + 1):
        for fault in faults:
            try:
                infos.append(episode(fault, rnd, index))
            except Exception as e:  # noqa: BLE001
                check(f"{fault}-{rnd}: the episode ran", False, f"{type(e).__name__}: {e}")
                rescue()
            index += 1
    for rnd in range(1, ARGS.stop_rounds + 1):
        try:
            infos.append(stop_round(rnd))
        except Exception as e:  # noqa: BLE001
            check(f"stopF-{rnd}: the round ran", False, f"{type(e).__name__}: {e}")
            rescue()
    if not ARGS.no_extra and ARGS.stop_rounds:
        try:
            infos.append(stop_round(1, extra_pause=True))
        except Exception as e:  # noqa: BLE001
            say("EXTRA-FAILED", error=f"{type(e).__name__}: {e}")
    json.dump(infos, open(OUT / "summary.json", "w"), indent=1, default=str)
    say("END", uptime=uptime(), failures=len(FAILURES))
    for line in FAILURES:
        print("FAIL", line)
    print("PASS: 0 failures" if not FAILURES else f"FAILED: {len(FAILURES)} failures")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
