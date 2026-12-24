#!/usr/bin/env python3
"""COO-014 on a live cluster: a leaving voter is replaced by a standby. Expectations: EXPECTATIONS.txt (fixed before the run).

Usage:
  check.py seeds OUT SEED [SEED ...]     seeds on the cluster of 7 machines made by up.sh (FLEET_SIZE=7); seed 0 is the rehearsal
  check.py live OUT                      one leave on the cluster of 5 machines made by up.sh (FLEET_SIZE=5)
  check.py control OUT SEED [SEED ...]   the same as `seeds`, for a fleet whose daemons are the control binary (no restore after a seed)

Needs LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK in the environment. The admin key is read from LIVE_WORK/api_key and used only as a
bearer header; it is never printed or stored. Join tokens go through a pipe only.
One seed = one `nca machine leave` on a voter (the leader in 25 seeds, a follower in 25), timed from the start of the command to the
first poll cycle in which the standby is a voter, the leaver says `left` and `cluster status` lists 3 voters without the leaver.
"""
import http.client
import json
import os
import random
import re
import ssl
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

MODE = sys.argv[1]
OUT = Path(sys.argv[2])
OUT.mkdir(parents=True, exist_ok=True)
T0 = time.time()
LOGF = open(OUT / "run.log", "a")
CHECKS = []
BOUND = 30.0            # seconds from the start of the command (the record)
CMD_CUT = 180           # the command is cut here; the judged bound is BOUND
LEADER_SEEDS = sorted(random.Random(20261221).sample(range(1, 51), 25))
FLEET = int(os.environ.get("FLEET_SIZE", "7"))


def load():
    return open("/proc/loadavg").read().split()[0]


def loadline():
    return open("/proc/loadavg").read().strip()


def uptime_text():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(text):
    line = f"[{time.time() - T0:8.1f}s load {load()}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(seed, name, ok, **data):
    rec = {"seed": seed, "check": name, "ok": bool(ok), **data}
    CHECKS.append(rec)
    say(("OK   " if ok else "FAIL ") + json.dumps(rec, sort_keys=True, default=str)[:700])
    return bool(ok)


def secretless(text):
    return re.sub(r"nca_[A-Za-z0-9_\-\.]{12,}|[A-Za-z0-9_\-]{40,}", "<redacted>", text or "")


def jparse(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def dx(machine, *cmd, timeout=120, inp=None):
    return subprocess.run(["docker", "exec", "-i", live.container(machine), *cmd], capture_output=True, text=True,
                          timeout=timeout, input=inp)


def quiet_gate(limit_s=1800, step_s=30, below=8.0):
    """QUIET.md: before the counted part wait until the 1-minute load average is below 8, checking every 30 s for up to 30 min."""
    if os.environ.get("NO_GATE"):  # only for a rehearsal of the harness (seed 0), never for a counted seed
        return {"waited_s": 0, "load": float(load()), "gave_up": False, "skipped": True}
    t0 = time.time()
    while True:
        cur = float(load())
        if cur < below:
            return {"waited_s": round(time.time() - t0, 1), "load": cur, "gave_up": False}
        if time.time() - t0 >= limit_s:
            return {"waited_s": round(time.time() - t0, 1), "load": cur, "gave_up": True}
        time.sleep(step_s)


class Api:
    """Admin API of one machine over TLS (cluster CA as the only trust anchor), one connection per call."""
    _ctx = None

    def __init__(self, machine, timeout=6.0):
        self.machine, self.timeout = machine, timeout
        if Api._ctx is None:
            Api._ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()

    def get(self, path):
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json", "X-NCA-API-Version": "3",
                   "X-Request-Id": f"req_{uuid.uuid4().hex}"}
        conn = None
        try:
            conn = http.client.HTTPSConnection(live.ip_of(self.machine), live.ADMIN_PORT, context=Api._ctx, timeout=self.timeout)
            conn.request("GET", path, headers=headers)
            r = conn.getresponse()
            text = r.read().decode("utf-8", "replace")
            return r.status, (jparse(text) if text[:1] in "{[" else text)
        except Exception:  # noqa: BLE001
            return None, None
        finally:
            if conn is not None:
                conn.close()


def machines_of(api):
    s, d = api.get("/v3/machines?limit=1000")
    return d.get("items") if s == 200 and isinstance(d, dict) else None


def status_of(api):
    s, d = api.get("/v3/cluster/status")
    return d if s == 200 and isinstance(d, dict) else None


def short(i):
    return str(int(i, 16))


def name_of(m):
    """`172.31.235.13:7400` -> `m3`."""
    return "m" + m["address"].split(":")[0].split(".")[-1][1:]


def roles(items):
    voters = sorted(m["id"] for m in items if m.get("raft_role") in ("leader", "follower"))
    learners = sorted(m["id"] for m in items if m.get("raft_role") == "learner")
    members = sorted(m["id"] for m in items if not m.get("raft_role"))
    return voters, learners, members


def any_api(candidates):
    for name in candidates:
        api = Api(name)
        if status_of(api) is not None:
            return api, name
    return None, None


def steady(n, limit=300, hold=5.0):
    """n machines `active` and reachable; 3 voters, min(2, n-3) standbys, the rest members; a quorum with a voter as leader;
    held for `hold` seconds. Returns (seconds, items, status) or (None, None, None)."""
    t0 = time.time()
    since = None
    want_l = min(2, n - 3)
    names = [f"m{i}" for i in range(1, FLEET + 1)]
    while time.time() - t0 < limit:
        api, _ = any_api(names)
        ok = False
        items = cs = None
        if api is not None:
            items, cs = machines_of(api), status_of(api)
            if items is not None and cs is not None:
                v, l, mem = roles(items)
                ok = (len(items) == n and all(m["state"] == "active" and m.get("reachable", True) for m in items)
                      and len(v) == 3 and len(l) == want_l and len(mem) == n - 3 - want_l
                      and cs.get("quorum_available") is True and cs.get("leader_id") in v and sorted(cs["voter_ids"]) == v)
        if ok:
            since = since or time.time()
            if time.time() - since >= hold:
                return time.time() - t0, items, cs
        else:
            since = None
        time.sleep(0.5)
    return None, None, None


def journal(since, names):
    """voter management and machine audit lines of every machine container since `since` (wall seconds)."""
    out = []
    for n in names:
        r = dx(n, "sh", "-c", f"journalctl -u nca --no-pager -o short-unix --since @{int(since) - 1} 2>/dev/null | grep -E 'voter management|audit action=\"machine\\.|hands leadership'", timeout=60)
        for line in r.stdout.splitlines():
            parts = line.split(" ", 1)
            try:
                ts = float(parts[0])
            except ValueError:
                continue
            if ts < since - 0.5:
                continue
            out.append({"machine": n, "t": ts, "line": secretless(line.split("]: ", 1)[-1])[:260]})
    return sorted(out, key=lambda x: x["t"])


def make_idle_and_join(host, peer):
    """The host that left: uninstall --purge, install, then join as a controller through `peer`. Returns seconds."""
    t0 = time.time()
    u = dx(host, "nca", "uninstall", "--purge", timeout=180)
    dx(host, "rm", "-rf", "/root/.config/nca")  # `nca init`/`join` save a CLI context; `uninstall --purge` leaves it
    i = dx(host, "nca", "install", timeout=180)
    for _ in range(60):
        if dx(host, "test", "-S", "/run/nca/nca.sock").returncode == 0:
            break
        time.sleep(1)
    inv = dx(peer, "nca", "--json", "machine", "invite", "--role", "controller", timeout=60)
    token = (jparse(inv.stdout) or {}).get("value") if inv.returncode == 0 else None
    if not token:
        raise RuntimeError(f"invite on {peer} rc={inv.returncode}")
    r = dx(host, "nca", "--json", "join", "--peer", f"{live.ip_of(peer)}:7400", "--token-stdin", "--advertise",
           f"{live.ip_of(host)}:7400", inp=token + "\n", timeout=180)
    token = None
    if r.returncode:
        raise RuntimeError(f"join of {host} rc={r.returncode}: {secretless(r.stderr)[:200]}")
    return {"uninstall_rc": u.returncode, "install_rc": i.returncode, "join_rc": r.returncode, "seconds": round(time.time() - t0, 1)}


def left_status(host):
    """`nca --json status` on the machine: (is_left, parsed or None). Left is read from `local.left` (see EXPECTATIONS.txt)."""
    try:
        r = dx(host, "nca", "--json", "status", timeout=20)
    except subprocess.TimeoutExpired:
        return False, None
    d = jparse(r.stdout)
    if not isinstance(d, dict):
        d2 = jparse(r.stderr)
        d = d2 if isinstance(d2, dict) else None
    if d is None:
        return False, None
    loc = d.get("local") if isinstance(d.get("local"), dict) else {}
    return bool(loc.get("left")), d


def cli_voters(host):
    r = dx(host, "nca", "--json", "cluster", "status", timeout=30)
    d = jparse(r.stdout)
    return sorted(d["voter_ids"]) if r.returncode == 0 and isinstance(d, dict) and "voter_ids" in d else None, r.returncode


def run_seed(seed, kind, n, restore=True):
    rnd = random.Random(f"COO-014/{seed}")
    rec = {"seed": seed, "kind": kind, "machines": n, "load_start": loadline(), "uptime_start": uptime_text()}
    say(f"=== seed {seed} ({kind} leaves, {n} machines)")
    rec["gate"] = quiet_gate()
    say(f"quiet gate: {json.dumps(rec['gate'])}")
    secs, items, cs = steady(n)
    if items is None:
        check(seed, "setup: cluster steady (n machines, 3 voters, standbys, members) for 5 s", False)
        rec["error"] = "not steady"
        return rec, False
    rec["steady_s"] = round(secs, 1)
    names = {m["id"]: name_of(m) for m in items}
    voters, learners, members = roles(items)
    leader = cs["leader_id"]
    followers = [v for v in voters if v != leader]
    leaver = leader if kind == "leader" else rnd.choice(followers)
    host = names[leaver]
    remaining = [names[v] for v in voters if v != leaver]
    rec.update(leaver=short(leaver), leaver_host=host, leader=short(leader), voters0=[short(v) for v in voters],
               standbys0=[short(v) for v in learners], members0=[short(v) for v in members],
               names={short(k): v for k, v in names.items()}, observers=remaining)
    # ---- preconditions (read once more, just before the command)
    api_a, api_b = Api(remaining[0]), Api(remaining[1])
    cs_now = status_of(api_a) or {}
    its = machines_of(api_a) or []
    pods_s, pods_d = api_a.get(f"/v3/machines/{leaver}/pods")
    apps_s, apps_d = api_a.get("/v3/apps?limit=1000")
    stand_active = [m for m in its if m["id"] in learners and m["state"] == "active"]
    p_ok = {
        "P1 3 voters, standbys, members as the seed says": roles(its) == (voters, learners, members),
        "P2 a quorum exists: quorum_available true, a voter is leader": cs_now.get("quorum_available") is True and cs_now.get("leader_id") in voters,
        "P3 at least one standby is Active (a learner for 5 s or more)": len(stand_active) >= 1 and len(learners) == min(2, n - 3),
        "P4 the leaver holds no allocation: no pod on it, no app in the cluster": pods_s == 200 and pods_d.get("items") == [] and apps_s == 200 and apps_d.get("items") == [],
        "P5 no fault active: none injected, every machine active and reachable": all(m["state"] == "active" and m.get("reachable", True) for m in its),
        "P6 the leaver is the leader (leader seeds) / a voter that is not the leader (follower seeds)":
            (cs_now.get("leader_id") == leaver) if kind == "leader" else (leaver in voters and cs_now.get("leader_id") != leaver),
    }
    for k, v in p_ok.items():
        check(seed, k, v, leaver=short(leaver), host=host, leader=short(cs_now.get("leader_id") or "0"),
              voters=[short(x) for x in voters], standbys=[short(x) for x in learners], members=[short(x) for x in members])
    rec["pre_ok"] = all(p_ok.values())
    r = dx(remaining[0], "nca", "--json", "events", "--types", "machine.*", timeout=60)
    d = jparse(r.stdout)
    ev_cursor = max([e["cursor"] for e in d.get("items", [])], default=0) if isinstance(d, dict) else 0
    time.sleep(1.0)
    # ---- the command
    V0 = set(voters)
    L0 = set(learners)
    load_cmd, uptime_cmd = loadline(), uptime_text()
    t_cmd = time.time()
    proc = subprocess.Popen(["docker", "exec", "-i", live.container(host), "timeout", str(CMD_CUT), "nca", "machine", "leave"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    first = {}
    cli_conf = None
    cli_note = []
    cli_machines = None
    samples = []
    vsets = []
    last_set = {}
    states_seen = {}
    t_exit = None
    cycles = 0
    left_doc = None
    while True:
        tc = time.time()
        sa, sb = status_of(api_a), status_of(api_b)
        t_vo = time.time() - t_cmd          # the voter reads are complete
        is_left, doc = left_status(host)
        t_ll = time.time() - t_cmd          # the leaver's own status read is complete
        mi = machines_of(api_a)
        t_ml = time.time() - t_cmd          # the machine list read is complete
        rstate = None if mi is None else next((m.get("state") or m.get("status") for m in mi if m["id"] == leaver), "absent")
        if rstate is not None:
            states_seen.setdefault(rstate, round(t_ml, 2))
        if is_left and left_doc is None:
            left_doc = doc
        t_rel = tc - t_cmd
        va = sorted(sa["voter_ids"]) if sa else None
        vb = sorted(sb["voter_ids"]) if sb else None
        for tag, v in (("a", va), ("b", vb)):
            if v is not None and last_set.get(tag) != tuple(v):
                last_set[tag] = tuple(v)
                vsets.append((round(t_rel, 2), (tag, tuple(v))))

        def three_without(v):
            return v is not None and len(v) == 3 and leaver not in v
        c_voters = three_without(va) and three_without(vb) and bool(sa and sa.get("quorum_available")) and bool(sb and sb.get("quorum_available"))
        def promoted(v):
            if v is None:
                return False
            new = set(v) - V0
            return len(new) == 1 and new <= L0 and (V0 - {leaver}) <= set(v)
        c_prom = promoted(va) and promoted(vb) and va == vb
        # judged: the machine record's status (`state`) is `left` (docs/api/v2.md `Machine.status`: leave in progress; a removed machine is 404)
        # each time is the end of the read that showed it (not the start of the poll cycle)
        for k, ok, tk in (("voters", c_voters, t_vo), ("promoted", c_prom, t_vo), ("left", rstate == "left", t_ml),
                          ("record_absent", rstate == "absent", t_ml), ("local_left", bool(is_left), t_ll)):
            if ok and k not in first:
                first[k] = round(tk, 2)
        if proc.poll() is not None and t_exit is None:
            t_exit = time.time()
        samples.append({"t": round(t_rel, 3), "va": [short(x) for x in va] if va else None, "vb": [short(x) for x in vb] if vb else None,
                        "leader_a": short(sa["leader_id"]) if sa and sa.get("leader_id") else None, "left": bool(is_left), "rec": rstate})
        cycles += 1
        if rstate == "left" and cli_machines is None:
            # extra, not judged: the CLI's own view of the leaver's state (`nca machines`) on a remaining voter
            r_m = dx(remaining[0], "nca", "--json", "machines", timeout=30)
            d_m = jparse(r_m.stdout)
            st_cli = next((m.get("state") for m in d_m.get("items", []) if m["id"] == leaver), "absent") if isinstance(d_m, dict) else None
            cli_machines = {"t": round(time.time() - t_cmd, 2), "state_in_nca_machines": st_cli}
        if c_voters and c_prom and cli_conf is None and len(cli_note) < 20:
            # confirm with the CLI the record names (`nca cluster status`) on both remaining voters
            ca, rca = cli_voters(remaining[0])
            cb, rcb = cli_voters(remaining[1])
            conf = ca is not None and cb is not None and ca == cb and leaver not in ca and len(ca) == 3 and set(ca) - V0 <= L0 and len(set(ca) - V0) == 1
            cli_note.append({"t": round(time.time() - t_cmd, 2), "rc": [rca, rcb], "agrees": conf, "voters": [short(x) for x in (ca or [])]})
            if conf:
                cli_conf = round(time.time() - t_cmd, 2)
        if cli_conf is not None and t_exit is not None and "local_left" in first:
            break
        if t_exit is not None and "local_left" in first and time.time() - t_cmd > BOUND + 20:
            break  # the goal did not come (control or failure): the command ended and the bound is long past
        if time.time() - t_cmd > CMD_CUT + 5:
            break
        time.sleep(max(0.0, 0.1 - (time.time() - tc)))
    try:
        out, err = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, err = proc.communicate()
    rc = proc.returncode
    t_end_cmd = round((t_exit or time.time()) - t_cmd, 2)
    # settle: the state holds
    time.sleep(3.0)
    fa, fb = status_of(api_a), status_of(api_b)
    fv = (sorted(fa["voter_ids"]) if fa else None, sorted(fb["voter_ids"]) if fb else None)
    final_ok = fv[0] is not None and fv[0] == fv[1] and len(fv[0]) == 3 and leaver not in fv[0]
    uptime_end, load_end = uptime_text(), loadline()
    # machine record, events, journal
    ms, md = api_a.get(f"/v3/machines/{leaver}")
    r = dx(remaining[0], "nca", "--json", "events", "--types", "machine.*", "--cursor", str(ev_cursor), timeout=60)
    d = jparse(r.stdout)
    evs = [{"type": e["type"], "machine": short(e["data"].get("machine_id", "0")) if e.get("data") else None}
           for e in (d.get("items", []) if isinstance(d, dict) else [])]
    jl = journal(t_cmd - 1, [f"m{i}" for i in range(1, FLEET + 1)])
    prom = [x for x in jl if "voter management" in x["line"] and "Promote" in x["line"] and "ok=true" in x["line"]]
    goal_parts = [first.get("voters"), first.get("promoted"), first.get("left"), cli_conf]
    t_goal = None if any(x is None for x in goal_parts) else max(goal_parts)
    rec["leave"] = {"rc": rc, "seconds": t_end_cmd, "first_true_s": first, "t_goal_s": t_goal, "cli_confirm_s": cli_conf,
                    "cli_machines": cli_machines, "cycles": cycles,
                    "load_at_command": load_cmd, "uptime_at_command": uptime_cmd, "uptime_at_end": uptime_end, "load_end": load_end,
                    "stdout": secretless(out)[-300:], "stderr": secretless(err)[-300:], "cli_confirm": cli_note,
                    "final_voters": [[short(x) for x in v] if v else None for v in fv],
                    "machine_record_http": ms, "machine_record_state": (md or {}).get("state") if isinstance(md, dict) else None,
                    "events": evs, "promote_lines": prom, "left_doc_keys": sorted((left_doc or {}).keys()),
                    "machine_record_states_first_seen_s": states_seen, "voter_sets_seen": [[t, tag, [short(x) for x in v]] for t, (tag, v) in vsets]}
    new_voter = sorted(set(fv[0]) - V0) if fv[0] else None
    rec["new_voter"] = [short(x) for x in new_voter] if new_voter else None
    check(seed, "G1 `nca machine leave` exits 0", rc == 0, rc=rc, seconds=t_end_cmd, load=load_cmd, stdout=secretless(out)[-160:], stderr=secretless(err)[-160:])
    check(seed, f"G2 within {BOUND:.0f} s a standby has been promoted: the voter set is V0 - leaver + one standby of L0, on both remaining voters",
          first.get("promoted") is not None and first["promoted"] <= BOUND, first_true_s=first.get("promoted"), new_voter=rec["new_voter"], load=load_cmd)
    check(seed, f"G3 within {BOUND:.0f} s the leaving machine's status is `left` (machine record, read through a remaining voter)",
          first.get("left") is not None and first["left"] <= BOUND, first_true_s=first.get("left"), states_first_seen_s=states_seen,
          cli_nca_machines=cli_machines, load=load_cmd)
    check(seed, f"G4 within {BOUND:.0f} s `cluster status` lists 3 voters, none of them the leaver, with a quorum, on both remaining voters",
          first.get("voters") is not None and first["voters"] <= BOUND, first_true_s=first.get("voters"), load=load_cmd)
    check(seed, f"G5 the whole goal within {BOUND:.0f} s: G2, G3, G4 and `nca cluster status` (CLI) on both remaining voters lists the same 3 voters (time = the last of the four)",
          t_goal is not None and t_goal <= BOUND, t_goal_s=t_goal, cli_confirm_s=cli_conf, cli=cli_note[-2:], cycles=cycles,
          load_at_command=load_cmd, load_end=load_end)
    check(seed, "X2 (extra, reported) the leaver's own `nca status` shows the left record (`local.left`)", "local_left" in first,
          first_true_s=first.get("local_left"), within_30s=first.get("local_left") is not None and first["local_left"] <= BOUND,
          record_absent_s=first.get("record_absent"), command_seconds=t_end_cmd, load_at_command=load_cmd)
    check(seed, "G6 the state holds 3 s after the command ended: both remaining voters list the same 3 voters, none the leaver",
          final_ok, final=[[short(x) for x in v] if v else None for v in fv])
    n_left = sum(1 for e in evs if e["type"] == "machine.left" and e["machine"] == short(leaver))
    check(seed, "X1 (extra) exactly one machine.left event of the leaver and one Promote ok in the journals",
          n_left == 1 and len(prom) == 1, machine_left_events=n_left, promote_ok_lines=len(prom), machine_record_http=ms)
    rec["pass_seed"] = all(c["ok"] for c in CHECKS if c["seed"] == seed and c["check"][:2] in ("P1", "P2", "P3", "P4", "P5", "P6", "G1", "G2", "G3", "G4", "G5", "G6"))
    rec["samples"] = samples
    # ---- restore: the host that left joins again as a new controller
    if restore:
        try:
            rec["restore"] = make_idle_and_join(host, remaining[0])
        except Exception as exc:  # noqa: BLE001
            rec["restore"] = {"error": repr(exc)[:300]}
            check(seed, "restore: the host that left joined again", False, error=repr(exc)[:300])
            return rec, False
    rec["load_end"] = load()
    rec["uptime_end"] = uptime_text()
    return rec, True


def main():
    say(f"COO-014 mode {MODE} prefix {live.PREFIX} binary {os.environ.get('NCA_BIN', '?')} fleet {FLEET} leader seeds {LEADER_SEEDS}")
    results = open(OUT / "results.jsonl", "a")
    samples_f = open(OUT / "samples.jsonl", "a")
    if MODE == "live":
        kind = random.Random("COO-014/live").choice(["leader", "follower"])
        plan = [(0, kind)]
    else:
        plan = [(int(s), ("leader" if int(s) in LEADER_SEEDS else "follower") if int(s) != 0 else os.environ.get("KIND") or random.Random("COO-014/0").choice(["leader", "follower"]))
                for s in sys.argv[3:]]
    for seed, kind in plan:
        rec, ok = run_seed(seed, kind, FLEET, restore=(MODE != "control" and MODE != "live"))
        samples = rec.pop("samples", [])
        results.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
        results.flush()
        for s in samples:
            samples_f.write(json.dumps({"seed": seed, **s}, separators=(",", ":")) + "\n")
        samples_f.flush()
        if not ok:
            say(f"seed {seed} stopped in setup or restore; the run goes no further")
            break
    results.close()
    samples_f.close()
    (OUT / "checks.json").write_text(json.dumps(CHECKS, indent=1, sort_keys=True, default=str))
    failed = [c for c in CHECKS if not c["ok"]]
    by = {}
    for c in CHECKS:
        d = by.setdefault(c["check"].split(" ")[0], [0, 0])
        d[0] += 1
        d[1] += 1 if c["ok"] else 0
    say("SUMMARY " + json.dumps({k: f"{v[1]}/{v[0]}" for k, v in sorted(by.items())}))
    say(f"failed checks: {len(failed)}: " + ", ".join(f"seed {c['seed']} {c['check'][:30]}" for c in failed[:40]))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
