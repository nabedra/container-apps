#!/usr/bin/env python3
"""IDM-003, the seeded part: repeated machine state commands on a live cluster of 5 controllers (3 voters, 2 standbys).
Expectations: EXPECTATIONS.txt (J1..J8), fixed before the first counted run. Usage:
    run.py OUT_DIR product|control [FIRST_SEED LAST_SEED]
Needs the cluster of up.sh (N=5), LIVE_PREFIX / LIVE_SUBNET_PREFIX in the environment and PYTHONPATH with the SDK of this
clone (the App declaration) and this folder. Per seed three cases (LABEL, DRAIN, LEAVE), each with three CLI calls.
"""
import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from lib import APP_ID, Api, Call, dx, jparse, live, load  # noqa: E402

OUT = Path(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
LEAVE_FIRST = os.environ.get("IDM003_LEAVE_FIRST") == "1"
AIM = os.environ.get("IDM003_AIM") == "1"
# Round of 2026-12-23: in the even seeds the third leave is sent at the daemon's restart into the left state, by a script that
# runs on the leaving machine. `down+S`: S seconds after the daemon's socket stopped listening. `stop`: at the daemon's log
# line that it left, just before the socket closes.
AIMS = ["down+0", "down+0.7", "down+1.5", "stop"]
AIM_SCRIPT = r"""#!/bin/bash
# aim.sh now|down+S|stop : waits for the trigger, then runs `nca machine leave` once, between two clock readings.
sock=/run/nca/nca.sock
listening() { ss -xlH | grep -qF "$sock "; }
case $1 in
    now) ;;
    down+*) end=$((SECONDS + 280)); while listening && [ $SECONDS -lt $end ]; do sleep 0.02; done; sleep "${1#down+}" ;;
    stop) grep -m1 -qF "releasing its host resources" < <(timeout 280 journalctl -u nca -f -n 0 --no-pager -o cat) ;;
esac
echo "@start $(date +%s.%N)"
nca machine leave
rc=$?
echo "@end $(date +%s.%N)"
exit $rc
"""
WATCH_SCRIPT = r"""#!/bin/bash
# watch.sh OUT : writes the wall time of every change of "the daemon's socket is listening" until OUT.stop exists.
prev=up
: >"$1"
end=$((SECONDS + 600))
while [ ! -e "$1.stop" ] && [ $SECONDS -lt $end ]; do
    if ss -xlH | grep -qF "/run/nca/nca.sock "; then s=up; else s=down; fi
    if [ "$s" != "$prev" ]; then echo "$(date +%s.%N) $s" >>"$1"; prev=$s; fi
    sleep 0.03
done
"""


def aim_of(seed):
    return AIMS[(seed // 2 - 1) % len(AIMS)] if AIM and seed % 2 == 0 else None


def put(machine, path, text):
    r = dx(machine, "sh", "-c", f"cat > {path}", inp=text)
    if r.returncode:
        raise RuntimeError(f"cannot write {path} on {machine}")


def restart_window(machine, path):
    """Stops the watcher and reads its log: (t_down, t_up, lines)."""
    dx(machine, "touch", path + ".stop")
    lines = dx(machine, "cat", path).stdout.split("\n")
    rows = [l.split() for l in lines if l.strip()]
    down = next((float(t) for t, s in rows if s == "down"), None)
    up = next((float(t) for t, s in rows if s == "up" and down is not None and float(t) > down), None)
    return down, up, [l for l in lines if l.strip()]
FIRST = int(sys.argv[3]) if len(sys.argv) > 3 else 1
LAST = int(sys.argv[4]) if len(sys.argv) > 4 else 30
OUT.mkdir(parents=True, exist_ok=True)
T0 = time.time()
LOGF = open(OUT / "run.log", "a")
RESULTS = OUT / "seeds.jsonl"
NPODS = 4


def say(text):
    line = f"[{time.time() - T0:7.1f}s load {load()}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def sid(n):
    return f"{int(n):016d}"


def short(i):
    """Machine ID (16 hex digits) -> `m<number>`; the number is the machine ID, not the container it runs in."""
    return "m" + str(int(i, 16))


# --------------------------------------------------------------------------------------------- the observer series
def norm_pods(items):
    return sorted([p["id"], p["machine_id"], p["state"], bool(p.get("ready"))] for p in items)


class Series:
    """Samples every about 0.3 s through one voter: voters (cluster status), standbys and the target's record (machines),
    the pods of idm3 and the pods of the target."""

    def __init__(self, observer, target):
        self.api, self.target, self.samples, self.observer, self.n = Api(observer, timeout=6.0), target, [], observer, 0
        self.stop = threading.Event()
        self.th = threading.Thread(target=self.loop, daemon=True)
        self.th.start()

    def loop(self):
        while not self.stop.is_set():
            t = time.time()
            s = {"t": t, "T": self.target}
            cs, st, _, e1 = self.api.get("/v3/cluster/status")
            items = lib.machines_of(self.api)
            pods = lib.pods_of_app(self.api)
            tp, st2, _, _ = self.api.get(f"/v3/machines/{self.target}/pods")
            if self.n % 4 == 0:  # the CLI as the record words it: `nca machine get ID --json`, apart from last_seen
                r = dx(self.observer, "nca", "--json", "machine", "get", self.target, timeout=30)
                g = jparse(r.stdout) if r.returncode == 0 else None
                if isinstance(g, dict):
                    g.pop("last_seen", None)
                s["cli_get"] = g if isinstance(g, dict) else {"rc": r.returncode, "err": (r.stderr or "").strip()[:160]}
            self.n += 1
            s["t2"] = time.time()
            if cs is None or items is None or pods is None:
                s["err"] = [st, e1]
            else:
                v, l = lib.lists(items)
                rec = next((dict(m) for m in items if m["id"] == self.target), None)
                if rec:
                    rec.pop("last_seen", None)
                s.update(voters=sorted(cs["voter_ids"]), standbys=l, machines=sorted([m["id"], m["state"], m.get("raft_role")] for m in items),
                         target=rec, tpods=norm_pods(tp["items"]) if isinstance(tp, dict) else None, pods=norm_pods(pods),
                         leader=cs.get("leader_id"))
            self.samples.append(s)
            self.stop.wait(max(0.0, 0.3 - (time.time() - t)))

    def end(self):
        self.stop.set()
        self.th.join(timeout=10)
        return [s for s in self.samples if "err" not in s]


def key(s, loose=False):
    """What must stay as it was. loose (a leave): the target's `resources` and its own pods are left out, because they follow
    the evacuation that the first call itself started and end with the removal of the machine."""
    t = s["target"]
    if loose and t:
        t = {k: v for k, v in t.items() if k != "resources"}
    pods = [p for p in s["pods"] if p[1] != s["T"]] if loose else s["pods"]
    return json.dumps([s["voters"], s["standbys"], t, None if loose else s["tpods"], pods], sort_keys=True)


def changepoints(samples):
    out, last = [], None
    for s in samples:
        k = key(s)
        if k != last:
            out.append({"t": round(s["t"], 3), "voters": [short(v) for v in s["voters"]], "standbys": [short(v) for v in s["standbys"]],
                        "target": None if s["target"] is None else {"state": s["target"]["state"], "raft_role": s["target"]["raft_role"],
                                                                  "labels": s["target"]["labels"], "alloc_cpu": s["target"]["resources"]["allocated"]["cpu"]},
                        "tpods": None if s["tpods"] is None else [p[0] for p in s["tpods"]],
                        "pods": [[p[0], short(p[1]), p[2]] for p in s["pods"]]})
            last = k
    return out


# --------------------------------------------------------------------------------------------- journal and events
def journal(since, names):
    """voter management and machine audit lines of every machine container since `since` (wall seconds)."""
    out = []
    for n in names:
        r = dx(n, "sh", "-c", f"journalctl -u nca --no-pager -o short-unix --since @{int(since) - 1} 2>/dev/null | grep -E 'voter management|audit action=\"machine\\.'", timeout=60)
        for line in r.stdout.splitlines():
            parts = line.split(" ", 1)
            try:
                ts = float(parts[0])
            except ValueError:
                continue
            if ts < since - 0.5:
                continue
            out.append({"machine": n, "t": ts, "line": line.split("]: ", 1)[-1][:260]})
    return sorted(out, key=lambda x: x["t"])


def events_since(api_machine, cursor, t_ms):
    r = dx(api_machine, "nca", "--json", "events", "--types", "machine.*", "--cursor", str(cursor), timeout=60)
    d = jparse(r.stdout)
    items = d.get("items", []) if isinstance(d, dict) else []
    last = max([e["cursor"] for e in items], default=cursor)
    return [{"cursor": e["cursor"], "type": e["type"], "machine": e["data"].get("machine_id"), "timestamp": e["timestamp"]}
            for e in items if e["timestamp"] >= t_ms], last


# --------------------------------------------------------------------------------------------- the judgments
def judge_case(kind, T, was_voter, v0, l0, series, calls, ev, jl, t0, p0_pods_on_t, notes):
    """Returns a list of (check, ok, detail)."""
    out = []

    def add(name, ok, **d):
        out.append({"check": name, "ok": bool(ok), **d})

    add("J1 all 3 calls exit 0", all(c.rc == 0 for c in calls), rcs=[c.rc for c in calls])
    # J2
    seen_v = {tuple(s["voters"]) for s in series}
    seen_l = {tuple(s["standbys"]) for s in series}
    final = series[-1]
    S = None
    allowed_v = {tuple(v0)}
    allowed_l = {tuple(l0)}
    if kind in ("drain", "leave") and was_voter:
        extra = sorted(set(final["voters"]) - set(v0))
        S = extra[0] if len(extra) == 1 else None
        if S:
            allowed_v |= {tuple(sorted(v0 + [S])), tuple(sorted(set(v0 + [S]) - {T}))}
            allowed_l |= {tuple(sorted(set(l0) - {S}))}
        exp_final_v, exp_final_l = (sorted(set(v0 + [S]) - {T}) if S else None), (sorted(set(l0) - {S}) if S else None)
    elif kind == "drain":
        allowed_l |= {tuple(sorted(set(l0) - {T}))}
        exp_final_v, exp_final_l = list(v0), sorted(set(l0) - {T})
    else:
        exp_final_v, exp_final_l = list(v0), list(l0)
    add("J2 voter lists only V0, V0+S, V0-T+S; standby lists only L0, L0-S (or L0-T)",
        seen_v <= allowed_v and seen_l <= allowed_l and exp_final_v is not None,
        seen_voters=sorted([short(x) for x in v] for v in seen_v), seen_standbys=sorted([short(x) for x in l] for l in seen_l),
        promoted=S and short(S))
    add("J2 final lists: voters and standbys as expected",
        exp_final_v is not None and final["voters"] == exp_final_v and final["standbys"] == exp_final_l,
        final_voters=[short(x) for x in final["voters"]], final_standbys=[short(x) for x in final["standbys"]],
        expected_voters=exp_final_v and [short(x) for x in exp_final_v], expected_standbys=exp_final_l and [short(x) for x in exp_final_l])
    add("J2 three voters at the end", len(final["voters"]) == 3, n=len(final["voters"]))
    # J3
    mine = [e for e in ev if e["machine"] == T]
    others = [e for e in ev if e["machine"] != T]
    exp = {"label": {}, "drain": {"machine.drained": 1}, "leave": {"machine.left": 1}}[kind]
    got = {}
    for e in mine:
        got[e["type"]] = got.get(e["type"], 0) + 1
    add("J3 events machine.* of the target: exactly one per transition", got == exp, got=got, expected=exp,
        other_machines_events=[(e["type"], short(e["machine"])) for e in others])
    # J4
    prom = [x for x in jl if "voter management" in x["line"] and "action=Promote" in x["line"] and "ok=true" in x["line"]]
    # A leaving leader logs its hand-over of the leadership as `RemoveVoter ok=true` on its own machine; the removal itself
    # is logged by the leader that takes over. The count is of the lines of the other machines.
    remv = [x for x in jl if "voter management" in x["line"] and "action=RemoveVoter" in x["line"] and "ok=true" in x["line"]
            and x["machine"] != notes["target_name"]]
    handover = [x for x in jl if "voter management" in x["line"] and "action=RemoveVoter" in x["line"] and "ok=true" in x["line"]
                and x["machine"] == notes["target_name"]]
    notes["leader_handover_lines"] = len(handover)
    exp_n = 1 if (kind in ("drain", "leave") and was_voter) else 0
    add("J4 Promote ok and RemoveVoter ok counts in the journals", len(prom) == exp_n and len(remv) == exp_n,
        promotes=len(prom), remove_voters=len(remv), expected=exp_n, handover_lines_of_the_target=len(handover))
    aud = [x for x in jl if "audit action=" in x["line"]]
    notes["audit_machine_lines"] = [x["line"][:120] for x in aud]
    # Second attempt (change 2), reported apart, not judged: audit lines `machine.left` in the journal of the leaving machine.
    notes["audit_left_on_target"] = len([x for x in aud if x["machine"] == notes["target_name"] and 'action="machine.left"' in x["line"]])
    # J5
    t_first_end = calls[0].t_end
    i_b = None
    for i, s in enumerate(series):
        if s["t"] < t_first_end - 0.0:
            continue
        if kind == "label":
            i_b = i
            break
        ok_pods = len(s["pods"]) == NPODS and all(p[2] == "ready" and p[3] for p in s["pods"]) and all(p[1] != T for p in s["pods"])
        if kind == "drain":
            if (exp_final_v is not None and s["voters"] == exp_final_v and s["standbys"] == exp_final_l and ok_pods
                    and s["target"] and s["target"]["state"] == "draining"):
                i_b = i
                break
        else:
            if (exp_final_v is not None and s["voters"] == exp_final_v and s["standbys"] == exp_final_l and ok_pods
                    and s["target"] and s["target"]["state"] == "left"):
                i_b = i
                break
    if kind == "leave":  # the first call exits only when the machine has gone: B comes before that exit
        i_b = None
        for i, s in enumerate(series):
            elsewhere = [p for p in s["pods"] if p[1] != T]
            ok_pods = len(elsewhere) == NPODS and all(p[2] == "ready" and p[3] for p in elsewhere)
            if (exp_final_v is not None and s["voters"] == exp_final_v and s["standbys"] == exp_final_l and ok_pods
                    and s["target"] and s["target"]["state"] == "left" and s["t"] >= calls[0].t_acc):
                i_b = i
                break
    if i_b is None:
        add("J5 baseline B reached (first call's consequences complete)", False)
        return out
    B = series[i_b]
    notes["B_at_s_after_first_call_start"] = round(B["t"] - calls[0].t_start, 2)
    add("J5 baseline B reached (first call's consequences complete)", True, seconds_after_first_call_start=notes["B_at_s_after_first_call_start"])
    if kind == "label":
        add("J5 the label is set once: idm3 equals the seed's value in B", B["target"]["labels"].get("idm3") == f"s{notes['seed']}",
            labels=B["target"]["labels"])
    gone_at = None
    for s in series[i_b:]:
        if s["target"] is None:
            gone_at = s["t"]
            break
    stable = [s for s in series[i_b:] if s["target"] is not None or kind != "leave"]
    if kind != "leave":
        stable = series[i_b:]
    loose = kind == "leave"
    deviating = [s for s in stable if key(s, loose) != key(B, loose)]
    add("J5 every sample from B to the end of the case equals B (record apart from last_seen, voters, standbys, pods, target pods)",
        not deviating, samples=len(stable), deviating=len(deviating),
        first_deviation=(changepoints(deviating[:1]) if deviating else None))
    if kind == "leave":
        def around(s):
            return json.dumps([s["voters"], s["standbys"], [p for p in s["pods"] if p[1] != T]], sort_keys=True)
        rest = series[i_b:]
        off = [s for s in rest if around(s) != around(B)]
        add("J5 every sample from B on, machine present or gone: voters, standbys and pods elsewhere equal B", not off,
            samples=len(rest), gone=sum(1 for s in rest if s["target"] is None), deviating=len(off))
        for k, c in enumerate(calls[1:], start=2):
            q = next((s for s in series if s["t"] >= max(c.t_end + 1.0, B["t"])), None)
            add(f"J5 after repeat {k} ended: a sample exists, voters, standbys and pods elsewhere equal B",
                q is not None and around(q) == around(B), ended_at=round(c.t_end - calls[0].t_start, 2))
        # J8b: after the first replacement a further standby, learner since before the case, is still there
        add("J8b after the first replacement a further caught-up standby exists (a second replacement is possible)",
            len(B["standbys"]) >= 1 and set(B["standbys"]) <= set(l0), standbys_in_B=[short(x) for x in B["standbys"]])
        texts = [c.out for c in calls]
        add("J9 the first call ends as left, both repeats as already left",
            " left cluster " in texts[0] and "already left" not in texts[0] and all("already left cluster" in t for t in texts[1:]),
            last_lines=[t.strip().split("\n")[-1][:90] for t in texts])
    cli_all = [s for s in series[i_b:] if "cli_get" in s and s["target"] is not None]
    def rec(x):
        return {k: v for k, v in x.items() if not (loose and k == "resources")}
    # Second attempt (EXPECTATIONS.txt, change 3): for a leave, a read that finds the machine gone (exit 1, `not_found`) is not a
    # difference; a read that finds it there is compared with B. The reads found gone are counted apart.
    def is_gone(x):
        return loose and x.get("rc") not in (None, 0) and "not_found" in (x.get("err") or "")
    cli_gone = [s for s in cli_all if is_gone(s["cli_get"])]
    cli = [s for s in cli_all if not is_gone(s["cli_get"])]
    cli_bad = [s["cli_get"] for s in cli if rec(s["cli_get"]) != rec(B["target"])]
    add("J5 `nca machine get ID --json` (apart from last_seen) equals the record of B in every CLI read from B on that finds the machine", cli and not cli_bad,
        reads=len(cli_all), compared=len(cli), found_gone=len(cli_gone), differing=len(cli_bad), first_differing=cli_bad[:1])
    for k, c in enumerate(calls[1:], start=2):
        t_q = max(c.t_acc + 1.0, B["t"])
        q = next((s for s in series if s["t"] >= t_q and (s["target"] is not None or kind != "leave")), None)
        before_b = c.t_start < B["t"]
        notes[f"repeat{k}_sent_s_after_first_call_start"] = round(c.t_start - calls[0].t_start, 2)
        notes[f"repeat{k}_sent_before_B"] = before_b
        if q is None:
            # Round of 2026-12-23: a repeat sent when the machine is gone has no sample of the machine after it; the two checks
            # "after repeat k ended" and "every sample from B on" above judge the voters, standbys and pods of that case.
            if kind != "leave":
                add(f"J5 repeat {k}: sample after it exists", False, t_q_after_start=round(t_q - calls[0].t_start, 2))
            else:
                notes[f"repeat{k}_no_sample_of_the_machine_after_it"] = True
            continue
        add(f"J5 repeat {k} (sent {notes[f'repeat{k}_sent_s_after_first_call_start']} s after the first call, {'before' if before_b else 'after'} B): record, voters, standbys, pods equal B",
            key(q, loose) == key(B, loose), q_at=round(q["t"] - calls[0].t_start, 2))
    # J6
    ids0 = set(notes["pod_ids_p0"])
    all_ids = {p[0] for s in series for p in s["pods"]}
    new_ids = all_ids - ids0
    new_on_t = {p[0] for s in series for p in (s["tpods"] or []) if p[0] not in ids0}
    expected_new = 0 if kind == "label" else p0_pods_on_t
    add("J6 no new pod on the target; new pod ids equal the pods the target held (label: none)", not new_on_t and len(new_ids) == expected_new,
        new_on_target=sorted(new_on_t), new_pod_ids=len(new_ids), target_pods_at_start=p0_pods_on_t)
    return out


# --------------------------------------------------------------------------------------------- one case
def run_case(kind, T, rnd, names, members, observer, seed, ctx):
    """names: machine id -> container name for the machines present now."""
    info = {"kind": kind, "target": T, "target_name": names[T], "observer": names[observer]}
    present = sorted(names)
    gaps = [rnd.uniform(0, 10), rnd.uniform(0, 10)]
    if MODE == "control" and kind == "leave":
        # Second attempt (EXPECTATIONS.txt, change 6): the control draws the gaps of the leave repeats into the window in which the
        # leaving machine is still a voter, 0.2 to 1 s after the previous call (the same two draws, scaled, so that every other
        # draw of the seed stays as it was).
        gaps = [0.2 + 0.08 * g for g in gaps]
    if kind == "leave":
        callers = [T, T, T]
    else:
        # a machine that serves the call is a Raft member (voter or standby) that stays; the drained machine is no member any more
        pool = sorted(m for m in members if (kind == "label" or m != T))
        c1 = rnd.choice(pool)
        c2 = rnd.choice([m for m in pool if m != c1])
        c3 = rnd.choice([m for m in pool if m != c2])
        callers = [c1, c2, c3]
    info.update(gaps=[round(g, 3) for g in gaps], callers=[short(c) for c in callers])
    series = Series(names[observer], T)
    deadline = time.time() + 10
    while len(series.samples) < 10 and time.time() < deadline:
        time.sleep(0.2)
    time.sleep(1.0)
    first = [s for s in series.samples if "err" not in s]
    if not first:
        series.end()
        raise RuntimeError("no sample")
    p0 = first[-1]
    v0, l0 = list(p0["voters"]), list(p0["standbys"])
    was_voter = T in v0
    p0_pods_on_t = len(p0["tpods"] or [])
    notes = {"pod_ids_p0": [p[0] for p in p0["pods"]], "seed": seed, "target_name": names[T]}
    # J8: the precondition
    pre5 = [s for s in first if s["t"] >= p0["t"] - 5.0]
    if kind == "leave":
        ok8 = was_voter and len(l0) == 2 and all(T in s["voters"] and set(l0) <= set(s["standbys"]) for s in pre5)
        info["J8"] = {"ok": ok8, "voters": [short(x) for x in v0], "standbys": [short(x) for x in l0]}
    info.update(voters0=[short(x) for x in v0], standbys0=[short(x) for x in l0], target_was_voter=was_voter, target_pods_at_start=p0_pods_on_t,
                leader=short(p0["leader"]) if p0.get("leader") else None)
    ev_last = ctx["cursor"]
    t_ms = int(time.time() * 1000)
    t_start = time.time() + 0.3
    if kind == "label":
        args = ["--json", "machine", "label", T, f"idm3=s{seed}"]
    elif kind == "drain":
        args = ["--json", "machine", "drain", T]
    else:
        args = ["machine", "leave"]
    offs = [0.0, gaps[0], gaps[0] + gaps[1]]
    aim = aim_of(seed) if kind == "leave" else None
    watch = None
    if kind == "leave":
        watch = f"/tmp/idm3-watch-{seed}"
        put(names[T], "/tmp/idm3-aim.sh", AIM_SCRIPT)
        put(names[T], "/tmp/idm3-watch.sh", WATCH_SCRIPT)
        dx(names[T], "rm", "-f", watch, watch + ".stop")
        subprocess.run(["docker", "exec", "-d", live.container(names[T]), "bash", "/tmp/idm3-watch.sh", watch], check=True)
        t_start = time.time() + 0.5
    calls = []
    for i, off in enumerate(offs):
        how = aim if (aim and i == 2) else "now"
        calls.append(Call(f"{kind}-{i + 1}", names[callers[i]], args, t_start if how != "now" else t_start + off, tty=(kind == "leave"),
                          argv=["bash", "/tmp/idm3-aim.sh", how] if kind == "leave" else None))
    for c in calls:
        c.join(timeout=300)
    t_calls_end = time.time()
    # quiet: nothing changes for 5 s (and, for a leave, the target is gone)
    limit = time.time() + (240 if kind == "leave" else 90)
    last_change, last_key = time.time(), None
    while time.time() < limit:
        ss = [s for s in series.samples if "err" not in s]
        if ss:
            k = key(ss[-1])
            if k != last_key:
                last_key, last_change = k, time.time()
        gone = bool(ss) and ss[-1]["target"] is None
        if (kind != "leave" or gone) and time.time() - last_change >= 5.0 and all(c.t_end for c in calls):
            break
        time.sleep(0.5)
    samples = series.end()
    ev, ctx["cursor"] = events_since(names[observer], ev_last, t_ms)
    jl = journal(t_start - 1, [n for n in ctx["all_names"]])
    restart = None
    if kind == "leave":
        down, up, lines = restart_window(names[T], watch)

        def where(c):
            if down is None or c.in_start is None:
                return "unknown"
            if down <= c.in_start and (up is None or c.in_start < up):
                return "inside"
            if c.in_start < down:
                return "before, under way across it" if c.in_end and c.in_end > down else "before, ended before it"
            return "after"

        t1 = calls[0].t_start
        restart = {"aim": aim, "down_at": down and round(down - t1, 2), "up_at": up and round(up - t1, 2),
                   "seconds": round(up - down, 2) if up and down else None, "transitions": lines,
                   "repeats": [{"call": i + 1, "aimed": bool(aim and i == 2), "where": where(c), "rc": c.rc,
                                "sent_after_first": c.in_start and round(c.in_start - t1, 2),
                                "sent_after_previous": c.in_start and calls[i - 1].in_start and round(c.in_start - calls[i - 1].in_start, 2),
                                "sent_after_down": c.in_start and down and round(c.in_start - down, 2),
                                "answer": c.out.strip().split("\n")[-1][:200]} for i, c in enumerate(calls) if i]}
    checks = judge_case(kind, T, was_voter, v0, l0, samples, calls, ev, jl, t_start, p0_pods_on_t, notes)
    if kind == "leave":
        checks.append({"check": "J10 the daemon's restart was seen once: socket gone, then listening again",
                       "ok": restart["down_at"] is not None and restart["up_at"] is not None and len(restart["transitions"]) == 2,
                       "down_at": restart["down_at"], "up_at": restart["up_at"]})
    if kind == "leave":
        checks.append({"check": "J8 precondition: the leaving machine is a voter and two standbys exist, also 5 s before", "ok": info["J8"]["ok"], **info["J8"]})
    info.update(restart=restart, cursor_before=ev_last, t_ms=t_ms, calls=[c.summary() for c in calls], checks=checks, notes=notes, events=ev, journal=[{"t": round(x["t"], 3), "m": x["machine"], "line": x["line"]} for x in jl],
                changepoints=changepoints(samples), samples=len(samples), seconds=round(time.time() - t_start, 1))
    info["ok"] = all(c["ok"] for c in checks)
    say(f"seed {seed} {kind} {short(T)}({names[T]}) voter={was_voter} pods={p0_pods_on_t} gaps={info['gaps']} callers={info['callers']} "
        f"{'OK' if info['ok'] else 'FAIL ' + '; '.join(c['check'][:60] for c in checks if not c['ok'])}")
    if restart:
        say(f"seed {seed} leave restart: down {restart['down_at']} up {restart['up_at']} aim {restart['aim']} repeats "
            + "; ".join(f"call {r['call']}{' aimed' if r['aimed'] else ''} +{r['sent_after_first']}s rc={r['rc']} {r['where']}" for r in restart["repeats"]))
    return info


def after_left(V, names, ctx):
    """J7: the machine that left, asked on its own daemon, and the API about it."""
    name = names[V]
    obs = ctx["api"]
    res = {}
    r = dx(name, "nca", "machine", "leave", timeout=60)
    res["leave_again_rc"] = r.returncode
    res["leave_again_out"] = r.stdout.strip()[:200]
    r = dx(name, "nca", "--json", "status", timeout=60)
    st = jparse(r.stdout) or {}
    left = (st.get("local") or {}).get("left") or {}
    res["status_rc"] = r.returncode
    res["status_left"] = {"machine": left.get("machine"), "cluster_id_present": bool(left.get("cluster_id")), "left_at": left.get("left_at"),
                          "error_code": (st.get("error") or {}).get("code"), "message_has_join": "nca join" in ((st.get("local") or {}).get("message") or "")}
    s, body, _, _ = obs.call("DELETE", f"/v3/machines/{V}")
    res["delete"] = [s, body]
    s2, body2, _, _ = obs.call("GET", f"/v3/machines/{V}")
    res["get"] = s2
    res["ok"] = (res["leave_again_rc"] == 0 and "already left" in res["leave_again_out"] and res["status_left"]["machine"] == V
                 and res["status_left"]["cluster_id_present"] and res["status_left"]["left_at"] and res["status_left"]["error_code"] == "gone"
                 and res["status_left"]["message_has_join"] and s == 200 and isinstance(body, dict) and body.get("removed") is False and s2 == 404)
    return res


# --------------------------------------------------------------------------------------------- one seed
def machine_names(items):
    return {m["id"]: lib.name_of_address(m["address"]) for m in items}


def run_seed(seed, ctx):
    t_seed = time.time()
    rnd = random.Random(seed)
    api, _ = lib.voter_api()
    ctx["api"] = api
    secs, items = lib.steady(api, 5, 3, 2, NPODS, limit=240, hold=3.0)
    if items is None:
        raise RuntimeError("cluster not steady before the seed")
    names = machine_names(items)
    ctx["all_names"] = sorted(set(names.values()) | set(ctx.get("all_names", [])))
    voters, standbys = lib.lists(items)
    allids = sorted(names)
    X = rnd.choice(allids)
    D = rnd.choice(allids)
    V = rnd.choice([v for v in voters if v != D])
    observer = rnd.choice([v for v in voters if v not in (D, V)])
    res = {"seed": seed, "mode": MODE, "load_start": load(), "uptime_start": lib.uptime_line(), "steady_s": round(secs, 1),
           "X": short(X), "D": short(D), "V": short(V), "observer": short(observer), "names": {short(k): v for k, v in names.items()}, "cases": []}
    say(f"seed {seed}: X={short(X)} D={short(D)} V={short(V)} observer={short(observer)} voters={[short(v) for v in voters]} standbys={[short(v) for v in standbys]}")
    members = {m["id"] for m in items if m.get("raft_role")}
    res["cases"].append(run_case("label", X, rnd, names, members, observer, seed, ctx))

    def leave_case(names_in, members_in):
        leave = run_case("leave", V, rnd, names_in, members_in, observer, seed, ctx)
        res["cases"].append(leave)
        # V is gone: J7
        api_o = ctx["api_o"](names[observer])
        leave["J7"] = after_left(V, names, {"api": api_o})
        leave["checks"].append({"check": "J7 leave of a machine that left, status, DELETE and GET of it", "ok": leave["J7"]["ok"], **leave["J7"]})
        time.sleep(2)
        ev_end, _ = events_since(names[observer], leave["cursor_before"], leave["t_ms"])
        n_left = sum(1 for e in ev_end if e["machine"] == V and e["type"] == "machine.left")
        leave["checks"].append({"check": "J7b still exactly one machine.left after the further leave and the DELETE", "ok": n_left == 1, "n": n_left})
        leave["ok"] = all(c["ok"] for c in leave["checks"])

    def present():
        items_now = lib.machines_of(ctx["api_o"](names[observer]))
        return machine_names(items_now), {m["id"] for m in items_now if m.get("raft_role")}

    if LEAVE_FIRST:
        # Second attempt, change 8 (EXPECTATIONS.txt): the LEAVE case runs before the DRAIN case, so that the leaving voter has two
        # standbys at hand (a second replacement is possible); after the drain only one standby is left.
        leave_case(names, members)
        names_now, members_now = present()
        res["cases"].append(run_case("drain", D, rnd, names_now, members_now, observer, seed, ctx))
    else:
        res["cases"].append(run_case("drain", D, rnd, names, members, observer, seed, ctx))
        # D is drained: the machines now present
        names_now, members_now = present()
        leave_case(names_now, members_now)
    ev, ctx["cursor"] = events_since(names[observer], ctx["cursor"], int(time.time() * 1000) - 5000)
    # cleanup (not a counted case): D, drained and empty, is removed (`nca machine remove`; its own `nca machine leave` answers
    # `unavailable` when it was a voter that the drain replaced, see evidence), then D and V join again as controllers
    peer = names[observer]
    d_rm = dx(peer, "nca", "--json", "machine", "remove", D, timeout=120)
    res["cleanup_d_remove_rc"] = d_rm.returncode
    res["cleanup_d_remove_out"] = (d_rm.stdout or d_rm.stderr).strip()[:160].replace("\n", " ")
    if d_rm.returncode:
        raise RuntimeError(f"removal of the drained machine failed: {res['cleanup_d_remove_out']}")
    for _ in range(60):
        left = lib.machines_of(ctx["api_o"](peer))
        if left is not None and all(m["id"] != D for m in left):
            break
        time.sleep(1)
    res["rejoin_seconds"] = {}
    for m in (V, D):
        try:
            res["rejoin_seconds"][short(m)] = round(lib.rejoin(names[m], peer, say), 1)
        except Exception as exc:  # noqa: BLE001
            res["rejoin_error"] = repr(exc)[:300]
            raise
    res["ok"] = all(c["ok"] for c in res["cases"])
    res["seconds"] = round(time.time() - t_seed, 1)
    res["load_end"] = load()
    say(f"seed {seed} done in {res['seconds']} s: {'OK' if res['ok'] else 'FAIL'}")
    return res


def main():
    api, vname = lib.voter_api()
    # the cluster must be ready: deploy the app once
    s, body, secs, e = lib.deploy_idm3(api, NPODS)
    say(f"deploy of idm3: {s} in {secs:.2f} s")
    ctx = {"api": api, "api_o": lambda name: Api(name), "all_names": [f"m{i}" for i in range(1, 6)], "cursor": 0}
    secs, items = lib.steady(api, 5, 3, 2, NPODS, limit=300, hold=5.0)
    say(f"steady after {secs} s")
    if items is None:
        sys.exit(2)
    names = machine_names(items)
    _, ctx["cursor"] = events_since(names[lib.lists(items)[0][0]], 0, 0)
    say(f"start: uptime {lib.uptime_line()}; mode {MODE}; seeds {FIRST}..{LAST}")
    failures = 0
    for seed in range(FIRST, LAST + 1):
        try:
            res = run_seed(seed, ctx)
        except Exception as exc:  # noqa: BLE001 - a fault of the harness or of the cluster: recorded, the run goes on once
            say(f"seed {seed} ERROR {exc!r}")
            res = {"seed": seed, "error": repr(exc)[:400], "ok": False}
            failures += 1
        with open(RESULTS, "a") as f:
            f.write(json.dumps(res, default=str) + "\n")
        if "error" in res and failures >= 2:
            say("two seeds failed to run: stopping")
            break
    say(f"end: uptime {lib.uptime_line()}")


if __name__ == "__main__":
    main()
