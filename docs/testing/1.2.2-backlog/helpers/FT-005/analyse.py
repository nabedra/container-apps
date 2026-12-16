#!/usr/bin/env python3
"""FT-005: reads the files that run.py wrote in RUN_DIR and prints the numbers the evidence note quotes.

Usage: python3 analyse.py RUN_DIR      (standard library only)

The derived field `polls.step2_violations_commit_above_m3_last` that run.py put in summary.json is mis-defined (it counts the
entries that were committed with m2's help in step 1 as if step 2 had committed them); this script replaces it: what counts is
whether the leader's commit index ADVANCED during step 2, and whether it ever stood above what m3 holds on disk after
step 2 began.
"""
import collections
import gzip
import json
import pathlib
import re
import statistics
import sys

D = pathlib.Path(sys.argv[1])


def read(name):
    """The file, or its gzip (the assets keep the large ones compressed)."""
    f = D / name
    return f.read_text() if f.exists() else gzip.decompress((D / (name + ".gz")).read_bytes()).decode()


S = json.loads(read("summary.json"))
W = [json.loads(l) for l in read("writes.jsonl").splitlines() if l]
P = [json.loads(l) for l in read("polls.jsonl").splitlines() if l]
control = S["control"]


def jidx(text):
    return json.loads(text)["index"] if text else None


def line(*a):
    print(*a)


line(f"run: {D.name}  control={control}  binary sha256 {S['binary_sha256']}")
line(f"uptime at start: {S['uptime_start']}")
line(f"uptime at end of steps: {S['uptime_end_core']}")
line(f"m3 filesystem before the run (df 1B-blocks, du -sb): {S['m3_fs']!r}")
line(f"leader before fill {S['leader_before_fill']}, after fill {S['leader_after_fill']}, "
     f"step 1 start {S.get('leader_step1_start')}, step 2 start {S['leader_step2_start']} (quorum available {S['quorum_step2_start']}), "
     f"step 2 end {S['leader_step2_end']}, step 3 {S['leader_step3']}")

for step in (1, 2):
    rs = [r for r in W if r["step"] == step]
    if not rs:
        continue
    codes = collections.Counter(r["code"] for r in rs)
    d = [r["dur"] for r in rs]
    line(f"step {step}: {len(rs)} writes, answers {dict(codes)}; client time-out {60} s; "
         f"duration min {min(d):.3f} median {statistics.median(d):.3f} max {max(d):.3f} s; "
         f"other codes than unavailable/unknown_outcome: {sorted(set(codes) - {'unavailable', 'unknown_outcome'})}")
    msgs = collections.Counter(r["msg"][:110] for r in rs if r["code"] != "success")
    for m, n in msgs.most_common(3):
        line(f"   {n} x message: {m}")
r2 = [r for r in W if r["step"] == 2]
t2a, t2b = min(r["t0"] for r in r2), max(r["t1"] for r in r2)

# the filler
F = S["free_stats"]
line(f"free bytes: {F['samples']} samples every ~0.2 s over {F['last'] - F['first']:.0f} s; available after each refill: max {F['max_avail_after_refill']}; "
     f"available when read (before the refill): max {F['max_avail_before_refill']}; "
     f"{F['times_space_was_free']} readings above 0, {F['bytes_refilled']} bytes refilled in all; readings: {F['first_free_events']}")

# what m3 holds on disk, what the leader committed
m1 = [p for p in P if p["m"] == "m1" and p.get("last") is not None]
m3 = [p for p in P if p["m"] == "m3" and p.get("last") is not None]
line(f"polls: {len(P)} (m1 {len(m1)}, m3 {len(m3)}); read of m3's files: {dict(collections.Counter(p.get('src') for p in m3))}; "
     f"m3 daemon state seen: {dict(collections.Counter(p.get('state') for p in m3))}; "
     f"NRestarts of m3 {m3[0]['restarts']} -> {m3[-1]['restarts']}")
line(f"m3 raft.db last index over all polls: min {min(p['last'] for p in m3)} max {max(p['last'] for p in m3)}; "
     f"stored vote values seen: {sorted({p['vote'] for p in m3 if p.get('vote')})}; "
     f"committed above last? {any(p['committed'] > p['last'] for p in m3 if p.get('committed') is not None)}; "
     f"applied above committed? {any(p['applied'] > p['committed'] for p in m3 if p.get('applied') is not None and p.get('committed') is not None)}")
line(f"m1 (leader) raft.db last index over all polls: min {min(p['last'] for p in m1)} max {max(p['last'] for p in m1)}")
s2 = [p for p in m1 if t2a <= p["t"] <= t2b + 2]
c2 = [max(p.get("committed") or 0, p.get("applied") or 0) for p in s2]
before = [p for p in m1 if p["t"] < t2a]
c_before = max(before[-1].get("committed") or 0, before[-1].get("applied") or 0) if before else None
m3_last_in_s2 = [p["last"] for p in m3 if p["t"] >= t2a]
line(f"step 2 window {t2b - t2a:.0f} s: leader commit index at step-2 start (last poll before) {c_before}; during step 2: {len(s2)} polls, "
     f"min {min(c2)} max {max(c2)}; m3's last index during step 2: min {min(m3_last_in_s2)} max {max(m3_last_in_s2)}")
line(f"   leader commit advanced during step 2: {max(c2) > (c_before or 0)}; "
     f"leader commit above m3's last index at some poll of step 2 that is not explained by entries committed before step 2: "
     f"{[ (p['t'], c) for p, c in zip(s2, c2) if c > max(m3_last_in_s2) and c > (c_before or 0)][:3]}")
for tag in ("snap_before_fill_m3", "snap_end_step1_m3", "snap_end_step1_m1", "snap_end_step2_m3", "snap_end_step2_m1"):
    if tag in S:
        v = S[tag]
        line(f"copy {tag}: last index {v['last_index']}, committed {jidx(v.get('committed'))}, sm_applied {jidx(v.get('sm_applied'))}, vote {v.get('vote')}")

# the journal of m3
J = S["journal_m3_steps_1_2"]
line(f"m3 journal steps 1-2: {J['lines']} lines, {J['full_errors']} lines with a write error (disk full / disk I/O error), "
     f"{J['daemon_starts']} daemon starts, {J['raft_core_stopped']} 'raft core stopped' lines")
line(f"   first append error: {J['first_append_error']}")
text = gzip.decompress((D / "m3-journal-steps-1-2.log.gz").read_bytes()).decode()
n_rpc = len(re.findall(r"Raft::append_entries: rpc:", text))
with_entries = re.findall(r"Raft::append_entries: rpc: .*entries=\[T[^\]]*\]", text)
ok_pat = re.compile(r"resp: AppendEntries Ok\(T\d+-N\d+\.(\d+)\)")
ok_idx = sorted({int(x) for x in ok_pat.findall(text)})
n_vote = len(re.findall(r"Raft::vote", text))
line(f"   AppendEntries received by m3 in the window: {n_rpc}, of which with entries: {len(with_entries)}; "
     f"'Raft::vote' RPC lines (vote requests received): {n_vote}; "
     f"highest log index in a queued 'AppendEntries Ok' answer: {ok_idx[-3:]}")
line(f"   error kinds (message after the level):")
kinds = collections.Counter(re.sub(r".*?(ERROR|WARN) ", r"\1 ", l)[:120] for l in text.splitlines() if re.search(r" (ERROR|WARN) ", l))
for k, n in kinds.most_common(6):
    line(f"     {n:4d} x {k}")

# step 3
line(f"step 3: converged (applied index of m1, m2, m3; seconds) {S['converged']}")
line(f"   step-1 keys in each machine's own state.db: {json.dumps(S['step1_in_state_db'])}; the label maps of the three state.db are equal: {S['state_dbs_equal_labels']}")
line(f"   step-2 keys by answer: {json.dumps(S['step2_existence'])}")
if control:
    ok = [r for r in r2 if r["code"] == "success"]
    line(f"   step-2 writes answered success: {[(r['i'], r['key'], round(r['t1'] - t2a, 1)) for r in ok]}")
