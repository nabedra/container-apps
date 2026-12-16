#!/usr/bin/env python3
"""FT-005 live run: a voter with a full disk acknowledges nothing unpersisted.

Usage (after `up.sh`): LIVE_PREFIX=nca-bl-ft005 LIVE_SUBNET_PREFIX=172.31.243 python3 run.py OUT_DIR [--control] [--no-extra]

Cluster: m1 (leader), m2, m3 are the three voters. m3's /var/lib/nca is a 64 MiB ext4 filesystem on a loop device.
  fill     the filler (fill.sh) takes every free byte of that filesystem and re-takes what the daemon frees, every 0.2 s
  step 1   all voters up, m3 full: 200 label writes through m1, each its own key and value
  step 2   m2 stopped: 50 label writes through m1; none may be answered with success
  step 3   m2 started, filler removed, m3 restarted: every step-1 key is in each machine's own state.db
  extras   (not in the record, reported apart, skipped with --control or --no-extra)
           V: the leader stopped just as m3 fills, so that a vote request reaches a live full voter
           L: the full voter is the leader (up to 3 tries to make m3 leader by stopping the leader)
A write is POST /v3/machines/{id}:label {"labels": {key: value}} (a replicated entry; the daemon first takes a read barrier,
then proposes). The client timeout is 60 s, six times the server's propose timeout (10 s).
"""
import argparse
import collections
import gzip
import http.client
import io
import json
import os
import pathlib
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import tarfile
import threading
import time
import uuid

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

P = live.PREFIX
CLIENT_TIMEOUT = 60
N1, N2 = 200, 50
IDS = ["0000000000000001", "0000000000000002", "0000000000000003"]
FULL_PATTERN = re.compile(r"database or disk is full|No space left|disk I/O error|SQLITE_FULL|os error 28", re.I)
VOTE_PATTERN = re.compile(r"vote", re.I)

OUT = None
T0 = time.time()
EVENTS = []
LOCK = threading.Lock()


def ev(name, **kw):
    t = time.time()
    with LOCK:
        EVENTS.append({"t": round(t, 3), "name": name, **kw})
    print(f"[{t - T0:7.1f}s] {name} {json.dumps(kw) if kw else ''}", flush=True)


def sh(cmd, timeout=120, input=None):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, input=input)
    return r.returncode, r.stdout, r.stderr


def dx(machine, *cmd, timeout=120, input=None):
    return sh(["docker", "exec", "-i", live.container(machine), *cmd], timeout=timeout, input=input)


def svc(machine, action):
    rc, out, err = dx(machine, "systemctl", action, "nca", timeout=150)
    ev(f"{machine}.nca.{action}", rc=rc)
    return rc


# ---- the API -------------------------------------------------------------------------------------------------------
_ca = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
_ca.write(live.ca_pem())
_ca.close()
CTX = ssl.create_default_context(cafile=_ca.name)
KEY = live.api_key()


def put_label(via, target, key, value):
    body = json.dumps({"labels": {key: value}})
    t0 = time.time()
    status, code, msg = None, None, ""
    try:
        c = http.client.HTTPSConnection(live.ip_of(via), 7400, context=CTX, timeout=CLIENT_TIMEOUT)
        c.request("POST", f"/v3/machines/{target}:label", body,
                  {"Authorization": "Bearer " + KEY, "Idempotency-Key": str(uuid.uuid4()),
                   "Content-Type": "application/json"})
        r = c.getresponse()
        data = r.read()
        c.close()
        status = r.status
        if status == 200:
            code = "success"
        else:
            try:
                e = json.loads(data)["error"]
                code, msg = e.get("code", f"http_{status}"), str(e.get("message", ""))[:200]
            except Exception:  # noqa: BLE001
                code, msg = f"http_{status}", data[:120].decode("latin-1")
    except socket.timeout:
        code = "client_timeout"
    except (OSError, http.client.HTTPException) as e:
        code, msg = "connection_error", f"{type(e).__name__}: {e}"[:200]
    t1 = time.time()
    return {"key": key, "value": value, "target": target, "via": via, "t0": round(t0, 3), "t1": round(t1, 3),
            "dur": round(t1 - t0, 3), "http": status, "code": code, "msg": msg}


def writes(step, n, via):
    res = []
    for i in range(n):
        key = f"ft005-s{step}-{i:03d}"
        value = f"v{step}-{i:03d}-{secrets.token_hex(4)}"
        res.append({"i": i, "step": step, **put_label(via, IDS[i % 3], key, value)})
    return res


# ---- what the machines have on disk ----------------------------------------------------------------------------------
VIEW = (HERE / "view.sh").read_text()


def jidx(text):
    try:
        return json.loads(text)["index"]
    except Exception:  # noqa: BLE001
        return None


def view(machine):
    rc, out, err = dx(machine, "sh", "-s", input=VIEW, timeout=60)
    lines = out.splitlines()
    d = {"m": machine, "t": round(time.time(), 3), "src": None, "last": None, "committed": None, "vote": None,
         "applied": None, "restarts": None, "state": None}
    if len(lines) < 6:
        return d
    d["src"] = lines[0]
    try:
        d["last"] = int(lines[1])
    except ValueError:
        pass
    d["committed"] = jidx(lines[2])
    try:
        v = json.loads(lines[3])
        d["vote"] = f"T{v['leader_id']['term']}-N{v['leader_id']['node_id']}{'C' if v.get('committed') else ''}"
    except Exception:  # noqa: BLE001
        pass
    d["applied"] = jidx(lines[4])
    for line in lines[5:]:
        if line.startswith("NRestarts="):
            d["restarts"] = int(line.split("=")[1])
        if line.startswith("ActiveState="):
            d["state"] = line.split("=")[1]
    return d


POLLS = []
POLL_STOP = threading.Event()


def poller(machines):
    while not POLL_STOP.is_set():
        for m in machines:
            try:
                POLLS.append(view(m))
            except Exception as e:  # noqa: BLE001
                POLLS.append({"m": m, "t": round(time.time(), 3), "error": str(e)[:80]})
        POLL_STOP.wait(0.5)


def status(machine):
    rc, out, err = dx(machine, "nca", "--json", "cluster", "status", timeout=30)
    try:
        return json.loads(out)
    except ValueError:
        return {"error": (out or err)[:200]}


def leader_of(machine):
    s = status(machine)
    return s.get("leader_id"), s.get("quorum_available")


def df_free(machine="m3"):
    rc, out, err = dx(machine, "df", "-B1", "--output=avail", "/var/lib/nca")
    try:
        return int(out.split()[-1])
    except (ValueError, IndexError):
        return None


def labels_of(machine):
    rc, out, err = dx(machine, "sqlite3", "-readonly", "-json", "/var/lib/nca/state.db",
                      "select id, json_extract(info,'$.labels') as labels from machine", timeout=60)
    try:
        return {r["id"]: json.loads(r["labels"] or "{}") for r in json.loads(out)}
    except Exception:  # noqa: BLE001
        return None


def applied_of(machine):
    rc, out, err = dx(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db", "select log_idx from applied", timeout=30)
    try:
        return int(out.strip())
    except ValueError:
        return None


def journal(machine, since, name):
    rc, out, err = dx(machine, "journalctl", "-u", "nca", "--since", f"@{int(since)}", "-o", "short-iso-precise",
                      "--no-pager", timeout=120)
    (OUT / f"{name}.log.gz").write_bytes(gzip.compress(out.encode()))
    return out.splitlines()


def snapshot(machine, tag):
    """Copies the Raft database files out of the machine (to the host) and reads them there."""
    d = OUT / "snap" / f"{tag}-{machine}"
    d.mkdir(parents=True, exist_ok=True)
    dx(machine, "sh", "-c", "rm -rf /tmp/ft005-out; mkdir -p /tmp/ft005-out; cp -p /var/lib/nca/raft.db* /tmp/ft005-out/")
    p = subprocess.run(["docker", "exec", live.container(machine), "tar", "-C", "/tmp/ft005-out", "-cf", "-", "."],
                       capture_output=True, timeout=60)
    with tarfile.open(fileobj=io.BytesIO(p.stdout)) as tf:
        tf.extractall(d)
    import sqlite3
    r = {}
    try:
        c = sqlite3.connect(str(d / "raft.db"))
        r["last_index"] = c.execute("select ifnull(max(idx),0) from log").fetchone()[0]
        r["entries"] = c.execute("select count(*) from log").fetchone()[0]
        for k, v in c.execute("select key, value from meta"):
            r[k] = v.decode() if isinstance(v, bytes) else v
        c.close()
    except Exception as e:  # noqa: BLE001
        r["error"] = str(e)
    return r


# ---- the filler ---------------------------------------------------------------------------------------------------------
def start_fill():
    dx("m3", "sh", "-c", "cat > /tmp/ft005-fill.sh", input=(HERE / "fill.sh").read_text())
    sh(["docker", "exec", "-d", live.container("m3"), "sh", "/tmp/ft005-fill.sh"])
    t = time.time()
    ev("fill.started")
    while time.time() - t < 40:
        if df_free() == 0:
            ev("fill.zero", seconds=round(time.time() - t, 1))
            return True
        time.sleep(0.3)
    ev("fill.NOT_ZERO", free=df_free())
    return False


def stop_fill():
    dx("m3", "sh", "-c", "touch /tmp/ft005-stop")
    time.sleep(1.5)
    rc, out, err = dx("m3", "cat", "/tmp/ft005-free.tsv", timeout=60)
    dx("m3", "rm", "-f", "/var/lib/nca/ft005.fill")
    ev("fill.removed", free=df_free())
    return out


def free_stats(tsv):
    rows = [l.split() for l in tsv.splitlines() if len(l.split()) == 3]
    pre = [int(r[1]) for r in rows]
    post = [int(r[2]) for r in rows]
    freed = [(float(r[0]), int(r[1])) for r in rows if int(r[1]) > 0]
    return {"samples": len(rows), "first": float(rows[0][0]) if rows else None, "last": float(rows[-1][0]) if rows else None,
            "max_avail_before_refill": max(pre) if pre else None, "max_avail_after_refill": max(post) if post else None,
            "times_space_was_free": len(freed), "bytes_refilled": sum(b for _, b in freed),
            "first_free_events": freed[:5]}


def wait_converged(timeout=240):
    t = time.time()
    last = None
    while time.time() - t < timeout:
        a = {m: applied_of(m) for m in ("m1", "m2", "m3")}
        last = a
        if None not in a.values() and len(set(a.values())) == 1:
            lead, q = leader_of("m1")
            if lead and q:
                return a, round(time.time() - t, 1)
        time.sleep(2)
    return last, None


def tally(rs):
    return dict(collections.Counter(r["code"] for r in rs))


# ---- the run ------------------------------------------------------------------------------------------------------
def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--control", action="store_true")
    ap.add_argument("--no-extra", action="store_true")
    a = ap.parse_args()
    OUT = pathlib.Path(a.out)
    OUT.mkdir(parents=True, exist_ok=True)
    S = {"control": a.control}

    S["uptime_start"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    ev("start", control=a.control)
    rc, out, _ = dx("m1", "sha256sum", "/usr/local/bin/nca")
    S["binary_sha256"] = out.split()[0] if out else None
    S["m3_fs"] = dx("m3", "sh", "-c", "df -B1 /var/lib/nca | tail -1; du -sb /var/lib/nca")[1].strip()
    lead, q = leader_of("m1")
    S["leader_before_fill"] = lead
    if lead != IDS[0]:
        ev("ABORT.leader_is_not_m1", leader=lead)
        (OUT / "summary.json").write_text(json.dumps(S, indent=1))
        return 2

    # m3: debug log, no journald rate limit. The drop-in is read at the restart that follows.
    dx("m3", "sh", "-c", "mkdir -p /etc/systemd/system/nca.service.d; printf '[Service]\\nEnvironment=NCA_LOG=debug\\n"
       "LogRateLimitIntervalSec=0\\n' > /etc/systemd/system/nca.service.d/ft005.conf; systemctl daemon-reload")
    svc("m3", "restart")
    time.sleep(8)
    for _ in range(30):
        l3, q3 = leader_of("m3")
        if l3 == IDS[0]:
            break
        time.sleep(1)
    S["m3_sees_leader_after_restart"] = l3

    # the first view of all three before the fill
    S["before_fill"] = {m: view(m) for m in ("m1", "m2", "m3")}
    S["snap_before_fill_m3"] = snapshot("m3", "0-before-fill")
    pt = threading.Thread(target=poller, args=(("m1", "m3"),), daemon=True)
    pt.start()

    # The control (a build whose m3 drops the log entry it fails to write and says "appended") runs the step-2 conditions
    # straight away: m2 is stopped BEFORE the fill and step 1 is left out. With that build m3 stops itself at the first
    # apply of an entry it never stored (the missing row), so after step 1 there would be no live m3 left to be counted on.
    if a.control:
        svc("m2", "stop")
        time.sleep(2)
    # ---- fill
    t_fill = time.time()
    if not start_fill():
        S["fill_failed"] = True
    S["leader_after_fill"] = leader_of("m1")
    # ---- step 1
    r1 = []
    if not a.control:
        S["leader_step1_start"] = leader_of("m1")[0]
        ev("step1.start", leader=S["leader_step1_start"], uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
        r1 = writes(1, N1, "m1")
        ev("step1.end", tally=tally(r1))
        S["step1"] = {"tally": tally(r1), "slowest_s": max(r["dur"] for r in r1)}
        S["snap_end_step1_m3"] = snapshot("m3", "1-end-step1")
        S["snap_end_step1_m1"] = snapshot("m1", "1-end-step1")
        S["free_end_step1"] = df_free()
        S["leader_step1_end"] = leader_of("m1")[0]

    # ---- step 2
    if not a.control:
        svc("m2", "stop")
        time.sleep(2)
    S["leader_step2_start"], S["quorum_step2_start"] = leader_of("m1")
    ev("step2.start", leader=S["leader_step2_start"], quorum=S["quorum_step2_start"])
    r2 = writes(2, N2, "m1")
    ev("step2.end", tally=tally(r2))
    S["step2"] = {"tally": tally(r2), "slowest_s": max(r["dur"] for r in r2),
                  "other_codes": sorted({r["code"] for r in r2} - {"unavailable", "unknown_outcome"})}
    S["snap_end_step2_m3"] = snapshot("m3", "2-end-step2")
    S["snap_end_step2_m1"] = snapshot("m1", "2-end-step2")
    S["free_end_step2"] = df_free()
    S["leader_step2_end"] = leader_of("m1")
    t_step2_end = time.time()
    POLL_STOP.set()
    pt.join(timeout=30)

    # journal of m3 for the two steps (still full)
    jl = journal("m3", t_fill - 5, "m3-journal-steps-1-2")
    S["journal_m3_steps_1_2"] = {
        "lines": len(jl),
        "full_errors": sum(1 for l in jl if FULL_PATTERN.search(l)),
        "raft_core_stopped": sum(1 for l in jl if "the raft core stopped; this node stops" in l),
        "daemon_starts": sum(1 for l in jl if "nca daemon starting" in l),
        "vote_lines": [l[:300] for l in jl if VOTE_PATTERN.search(l) and "get_initial_state" not in l][:40],
        "first_full_error": next((l[:400] for l in jl if FULL_PATTERN.search(l)), None),
        "first_append_error": next((l[:500] for l in jl if "io_completed: IOFlushed error" in l), None),
    }

    # ---- step 3
    svc("m2", "start")
    tsv = stop_fill()
    (OUT / "free-bytes.tsv.gz").write_bytes(gzip.compress(tsv.encode()))
    S["free_stats"] = free_stats(tsv)
    dx("m3", "systemctl", "reset-failed", "nca")
    svc("m3", "restart")
    S["converged"] = wait_converged()
    S["leader_step3"] = leader_of("m1")
    S["states"] = {m: labels_of(m) for m in ("m1", "m2", "m3")}
    S["views_after_step3"] = {m: view(m) for m in ("m1", "m2", "m3")}
    ok1 = {}
    for m, st in S["states"].items():
        ok1[m] = {"present": 0, "missing": [], "wrong": []}
        for r in r1:
            lab = (st or {}).get(r["target"], {})
            if r["key"] not in lab:
                ok1[m]["missing"].append(r["key"])
            elif lab[r["key"]] != r["value"]:
                ok1[m]["wrong"].append(r["key"])
            else:
                ok1[m]["present"] += 1
    S["step1_in_state_db"] = ok1
    same = [S["states"][m] for m in ("m1", "m2", "m3")]
    S["state_dbs_equal_labels"] = all(s == same[0] for s in same)
    ex = collections.defaultdict(list)
    for r in r2:
        present = {m: ((S["states"][m] or {}).get(r["target"], {}).get(r["key"]) == r["value"]) for m in ("m1", "m2", "m3")}
        ex[r["code"]].append({"key": r["key"], "present_on": [m for m, p in present.items() if p]})
    S["step2_existence"] = {c: {"n": len(v), "present_on_all_three": sum(1 for x in v if len(x["present_on"]) == 3),
                                "present_on_none": sum(1 for x in v if not x["present_on"]),
                                "partial": [x for x in v if 0 < len(x["present_on"]) < 3]} for c, v in ex.items()}

    # the polls: leader's committed index against what m3 holds
    (OUT / "polls.jsonl").write_text("\n".join(json.dumps(p) for p in POLLS))
    S["polls"] = analyse_polls(r1, r2, t_fill, t_step2_end)
    (OUT / "writes.jsonl").write_text("\n".join(json.dumps(r) for r in r1 + r2))
    S["uptime_end_core"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    (OUT / "summary.json").write_text(json.dumps(S, indent=1, default=str))
    ev("core.done")

    if not (a.control or a.no_extra):
        try:
            S["extra_vote"] = extra_vote()
        except Exception as e:  # noqa: BLE001
            S["extra_vote"] = {"error": repr(e)}
        (OUT / "summary.json").write_text(json.dumps(S, indent=1, default=str))
        try:
            S["extra_full_leader"] = extra_full_leader()
        except Exception as e:  # noqa: BLE001
            S["extra_full_leader"] = {"error": repr(e)}
    S["uptime_end"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    (OUT / "summary.json").write_text(json.dumps(S, indent=1, default=str))
    (OUT / "events.jsonl").write_text("\n".join(json.dumps(e) for e in EVENTS))
    ev("done")
    return 0


def analyse_polls(r1, r2, t_fill, t_end2):
    """For each poll of m1 (the leader) and m3 (the full voter), in order."""
    out = {"n": len(POLLS)}
    step2_from = min(r["t0"] for r in r2)
    m1 = [p for p in POLLS if p["m"] == "m1" and p.get("last") is not None]
    m3 = [p for p in POLLS if p["m"] == "m3" and p.get("last") is not None]
    out["m3_last_index"] = {"min": min((p["last"] for p in m3), default=None), "max": max((p["last"] for p in m3), default=None)}
    out["m1_last_index"] = {"min": min((p["last"] for p in m1), default=None), "max": max((p["last"] for p in m1), default=None)}
    out["m3_never_ahead_of_m1"] = all(p3["last"] <= max(q["last"] for q in m1 if q["t"] >= p3["t"] - 3 and q["t"] <= p3["t"] + 3)
                                      for p3 in m3 if any(abs(q["t"] - p3["t"]) <= 3 for q in m1))
    # in step 2 the leader's commit needs m3: committed(m1, t) <= last(m3, t' >= t)
    viol = []
    s2 = [p for p in m1 if step2_from <= p["t"] <= t_end2]
    for p in s2:
        later = [q["last"] for q in m3 if q["t"] >= p["t"]]
        c = max(p["committed"] or 0, p["applied"] or 0)
        if later and c > max(later):
            viol.append({"t": p["t"], "m1_committed": c, "m3_last_later_max": max(later)})
    out["step2_polls_of_m1"] = len(s2)
    out["step2_m1_committed_range"] = [min((max(p["committed"] or 0, p["applied"] or 0) for p in s2), default=None),
                                       max((max(p["committed"] or 0, p["applied"] or 0) for p in s2), default=None)]
    out["step2_violations_commit_above_m3_last"] = viol
    # m3's own internal order: applied <= committed <= last
    bad = [p for p in m3 if p.get("committed") is not None and p["committed"] > p["last"]]
    bad += [p for p in m3 if p.get("applied") is not None and p.get("committed") is not None and p["applied"] > p["committed"]]
    out["m3_commit_above_last_or_applied_above_commit"] = bad[:5]
    out["m3_vote_values"] = sorted({p["vote"] for p in m3 if p.get("vote")})
    out["m3_restarts"] = {"first": next((p["restarts"] for p in m3 if p.get("restarts") is not None), None),
                          "last": next((p["restarts"] for p in reversed(m3) if p.get("restarts") is not None), None)}
    out["m3_states_seen"] = dict(collections.Counter(p.get("state") for p in m3))
    out["m3_read_sources"] = dict(collections.Counter(p.get("src") for p in m3))
    return out


def extra_vote():
    """V: the leader is stopped, and m3 fills at once; the other voter has to ask m3 for its vote."""
    R = {}
    lead, q = leader_of("m1")
    R["leader_before"] = lead
    if lead not in IDS[:2]:
        R["skipped"] = "leader is not m1 or m2"
        return R
    lm = "m" + str(int(lead))
    other = "m2" if lm == "m1" else "m1"
    R["stopped"], R["asks_m3"] = lm, other
    R["m3_before"] = view("m3")
    R["other_before"] = view(other)
    t = time.time()
    ev("V.start", stopped=lm)
    svc(lm, "stop")
    start_fill()
    time.sleep(1)
    seen = []
    for _ in range(25):
        l, q2 = leader_of(other)
        seen.append({"t": round(time.time() - t, 1), "leader": l, "quorum": q2})
        time.sleep(2)
    R["leader_seen_by_other"] = seen
    R["m3_after"] = view("m3")
    R["other_after"] = view(other)
    R["m3_snapshot"] = snapshot("m3", "V-end")
    jl = journal("m3", t - 3, "m3-journal-V")
    R["m3_journal"] = {"lines": len(jl), "full_errors": sum(1 for l in jl if FULL_PATTERN.search(l)),
                       "daemon_starts": sum(1 for l in jl if "nca daemon starting" in l),
                       "vote_lines": [l[:300] for l in jl if VOTE_PATTERN.search(l) and "get_initial_state" not in l][:40]}
    jo = journal(other, t - 3, f"{other}-journal-V")
    R["other_journal_vote_lines"] = [l[:240] for l in jo if VOTE_PATTERN.search(l)][:15]
    # recover
    tsv = stop_fill()
    svc(lm, "start")
    dx("m3", "systemctl", "reset-failed", "nca")
    svc("m3", "restart")
    R["recovered"] = wait_converged()
    ev("V.end")
    return R


def extra_full_leader():
    """L: m3 as the leader of the cluster, then full."""
    R = {"tries": []}
    for n in range(3):
        lead, q = leader_of("m1" if n % 2 == 0 else "m2")
        lm = None if lead is None else "m" + str(int(lead))
        R["tries"].append({"n": n, "leader": lead})
        if lead == IDS[2]:
            break
        if lm in ("m1", "m2"):
            other = "m2" if lm == "m1" else "m1"
            svc(lm, "stop")
            new = None
            for _ in range(15):
                time.sleep(1.5)
                new = leader_of("m3")[0]
                if new == IDS[2] or new == ("0000000000000002" if lm == "m1" else "0000000000000001"):
                    break
            R["tries"][-1]["after_stopping_" + lm] = new
            svc(lm, "start")
            wait_converged(150)
            if new == IDS[2]:
                break
    lead, q = leader_of("m1")
    R["leader_at_fill"] = lead
    if lead != IDS[2]:
        R["not_observed"] = "m3 did not become leader in 3 tries"
        return R
    R["m3_before"] = view("m3")
    t = time.time()
    ev("L.start")
    start_fill()
    rs = []
    for i in range(20):
        key = f"ft005-sl-{i:03d}"
        value = f"vl-{i:03d}-{secrets.token_hex(4)}"
        rs.append({"i": i, "step": "L", **put_label("m2", IDS[i % 3], key, value)})
    R["tally"] = tally(rs)
    R["answers"] = [{k: r[k] for k in ("i", "code", "dur", "msg")} for r in rs]
    R["leader_after"] = [leader_of("m1"), leader_of("m2")]
    R["m3_snapshot"] = snapshot("m3", "L-end")
    jl = journal("m3", t - 3, "m3-journal-L")
    R["m3_journal"] = {"lines": len(jl), "full_errors": sum(1 for l in jl if FULL_PATTERN.search(l)),
                       "first_append_error": next((l[:500] for l in jl if "io_completed: IOFlushed error" in l), None)}
    tsv = stop_fill()
    dx("m3", "systemctl", "reset-failed", "nca")
    svc("m3", "restart")
    R["recovered"] = wait_converged()
    st = {m: labels_of(m) for m in ("m1", "m2", "m3")}
    R["success_present_on_each"] = {
        m: sum(1 for r in rs if r["code"] == "success" and (st[m] or {}).get(r["target"], {}).get(r["key"]) == r["value"])
        for m in st}
    R["by_code_present_on_all"] = {c: sum(1 for r in rs if r["code"] == c and all(
        (st[m] or {}).get(r["target"], {}).get(r["key"]) == r["value"] for m in st)) for c in {r["code"] for r in rs}}
    (OUT / "writes-L.jsonl").write_text("\n".join(json.dumps(r) for r in rs))
    ev("L.end")
    return R


if __name__ == "__main__":
    sys.exit(main())
