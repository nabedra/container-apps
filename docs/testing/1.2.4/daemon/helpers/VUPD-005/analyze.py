#!/usr/bin/env python3
"""Reads the records of one scenario of run.sh and compares them with EXPECTED.md.

    python3 -I analyze.py RESULTS_DIR      writes RESULTS_DIR/result.json and prints it
"""
import datetime
import json
import pathlib
import re
import sys

R = pathlib.Path(sys.argv[1])
ALLOWED_VERSIONS = ("1.2.4", "1.2.5")


def kv(path):
    out = {}
    if path.exists():
        for line in path.read_text(errors="replace").splitlines():
            key, sep, value = line.partition("=")
            if sep and re.fullmatch(r"\w+", key):
                out[key] = value
    return out


def lines(path):
    out = []
    if path.exists():
        for line in path.read_text(errors="replace").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


def stamp(text):
    text = re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", text)
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def journal(machine):
    path = R / "after" / f"{machine}.nca.log"
    out = []
    if path.exists():
        for line in path.read_text(errors="replace").splitlines():
            when = stamp(line.split(" ", 1)[0])
            if when is not None:
                out.append((when, line))
    return out


meta, kill = kv(R / "meta.txt"), kv(R / "kill.txt")
sc = meta["scenario"]
start = float(meta["start"])
rel = lambda t: None if t is None else round(float(t) - start, 3)

names, ids = {}, {}
for line in (R / "endpoints.tsv").read_text().splitlines():
    name, ident = line.split("\t")[:2]
    names[ident], ids[name] = name, ident
machines = sorted(ids)
mover = meta["mover"]
killed = meta.get("killed_leader") if sc == "f" else mover
kill_t = float(kill["kill_t"]) if "kill_t" in kill else None

a_sha, b_sha = meta["cluster_binary_sha"], meta["b_sha"]
allowed = {a_sha, b_sha} | ({meta["plain_a_sha"]} if sc == "control" else set())
label = lambda sha: {a_sha: "A", b_sha: "B", meta["plain_a_sha"]: "plain A"}.get(sha, f"neither ({str(sha)[:12]})")

result = {"scenario": sc, "killed_machine": killed, "mover": mover, "first_leader": meta.get("leader"),
          "start_wall": start, "kill_after_start_s": rel(kill_t), "uptime_start": meta.get("uptime_start"),
          "uptime_end": meta.get("uptime_end"), "shas": {"A": a_sha, "B": b_sha}}

# ── the kill: where it landed ───────────────────────────────────────────────────────────────
b_size = int(meta["b_size"])
number = lambda key: int(kill[key]) if kill.get(key, "none").isdigit() else None
if sc in ("a", "control"):
    partial = number("download_size_after_kill")
    on_point = partial is not None and partial < b_size and (
        sc == "control" or kill.get("after_kill_installed_sha") == a_sha)
    landed = f"{kill.get('download_file')} had {partial} of {b_size} bytes"
elif sc == "b":
    on_point = (kill.get("before_kill_installed_sha") == a_sha and kill.get("before_kill_new_sha") == b_sha
                and '"to":"1.2.5"' in kill.get("before_kill_pending", ""))
    landed = (f"paused before the swap: installed {label(kill.get('before_kill_installed_sha'))}, .nca.new "
              f"{label(kill.get('before_kill_new_sha'))}, running {label(kill.get('before_kill_exe_sha'))}")
elif sc == "c":
    on_point = (kill.get("before_kill_installed_sha") == b_sha and kill.get("before_kill_exe_sha") == a_sha)
    landed = (f"paused before the restart: installed {label(kill.get('before_kill_installed_sha'))}, running "
              f"{label(kill.get('before_kill_exe_sha'))}")
elif sc == "d":
    on_point = (kill.get("kill_exe_is_installed") == "yes" and float(kill.get("kill_age_s", 99)) <= 1.0
                and kill.get("after_kill_installed_sha") == b_sha)
    landed = (f"new process was {kill.get('kill_age_s')} s old, running the installed file: "
              f"{kill.get('kill_exe_is_installed')}, pending.json at the kill: {kill.get('pending_at_kill')}")
elif sc == "e":
    partial = number("stopped_new_size")
    on_point = kill.get("stopped_running") == "false" and partial is not None and partial < b_size
    landed = f"container stopped; .nca.new had {partial} of {b_size} bytes"
else:
    landed, on_point = None, None

# ── the source's log: downloads per machine ─────────────────────────────────────────────────
downloads = {m: [] for m in machines}
for entry in lines(R / "source-access.log"):
    if entry.get("phase") == "end" and entry.get("path", "").endswith("nca-linux-amd64"):
        m = "m%d" % (int(entry["client"].rsplit(".", 1)[1]) - 10)
        downloads.setdefault(m, []).append(
            {"end_after_start_s": rel(entry["t"]), "bytes": entry["sent"], "complete": entry["complete"],
             "seconds": entry.get("seconds")})

# ── status polls and events ─────────────────────────────────────────────────────────────────
timeline = lines(R / "timeline.jsonl")
polls = sorted((e for e in timeline if e.get("kind") == "status"), key=lambda e: e["wall"])
ok = [p for p in polls if p.get("ok")]
first_updating, first_b, all_b = {}, {}, None
for p in ok:
    rows = p["update"]["machines"]
    for row in rows:
        name = names.get(row["machine_id"], row["machine_id"])
        if row["state"] == "updating":
            first_updating.setdefault(name, rel(p["wall"]))
        if row["version"] == "1.2.5":
            first_b.setdefault(name, rel(p["wall"]))
    if all_b is None and p["wall"] >= start and len(rows) == 4 and all(r["version"] == "1.2.5" for r in rows):
        all_b = rel(p["wall"])
last = ok[-1]["update"] if ok else {}

if sc == "f":
    led = [p for p in ok if p.get("leader_id") and p["wall"] <= kill_t]
    leader_at_kill = names.get(led[-1]["leader_id"]) if led else None
    after_kill = [names.get(p["leader_id"]) for p in ok if p["wall"] > kill_t and p.get("leader_id")]
    new_leader = next((n for n in after_kill if n != killed), None)
    mover_end = [d for d in downloads[mover] if d["end_after_start_s"] > rel(kill_t)]
    on_point = leader_at_kill == killed and killed != mover and bool(mover_end)
    landed = (f"killed leader {killed} (polls before the kill say {leader_at_kill}); {mover}'s download ended "
              f"{mover_end[0]['end_after_start_s'] if mover_end else None} s after the start, "
              f"kill at {rel(kill_t)} s")
    result["new_leader"] = new_leader
result["kill_landed"] = landed
result["kill_on_its_point"] = on_point

events = [e for e in lines(R / "events.jsonl") if e.get("kind") == "event"]
of = lambda kind: [e for e in events if e["type"] == kind]
machine_of = lambda e: names.get(e.get("machine_id") or (e.get("data") or {}).get("machine_id"), "?")
updated = {m: sum(machine_of(e) == m for e in of("update.machine_updated")) for m in machines}
result["events"] = {
    "started": len(of("update.started")), "finished": len(of("update.finished")),
    "machine_updated": updated, "machine_updated_total": len(of("update.machine_updated")),
    "machine_failed": [e.get("data") for e in of("update.machine_failed")],
    "stopped": [e.get("data") for e in of("update.stopped")],
    "log": [[e["type"], machine_of(e) if e["type"] == "update.machine_updated" else None,
             rel(e["event_time"])] for e in events],
}

# ── one complete binary ─────────────────────────────────────────────────────────────────────
seen = {}
for key in ("after_kill_installed_sha", "stopped_installed_sha", "back_installed_sha", "control_end_installed_sha"):
    if key in kill:
        seen[key] = kill[key]
final = {m: kv(R / f"final-{m}.txt") for m in machines}
for m in machines:
    seen[f"end_{m}"] = final[m].get("final_installed_sha")
history = {}
for m in machines:
    rows = []
    path = R / f"installed-{m}.log"
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        parts = line.split()
        if len(parts) >= 4:
            rows.append({"after_start_s": rel(parts[0]), "bytes": int(parts[2]), "sha": label(parts[3])})
        elif len(parts) >= 2:
            rows.append({"after_start_s": rel(parts[0]), "bytes": None, "sha": "no file"})
    history[m] = rows
bad_seen = {k: label(v) for k, v in seen.items() if v not in allowed}
bad_history = {m: [r for r in rows if r["sha"].startswith("neither")] for m, rows in history.items()}
bad_history = {m: rows for m, rows in bad_history.items() if rows}
result["installed_binary"] = {
    "at_the_points": {k: label(v) for k, v in seen.items()},
    "not_A_or_B": bad_seen,
    "sampler": {m: (rows if sc != "control" else rows[:3] + rows[-3:]) for m, rows in history.items()},
    "sampler_contents_not_A_or_B": {m: (rows if sc != "control" else [len(rows), rows[0], rows[-1]])
                                    for m, rows in bad_history.items()},
}

# ── the killed machine comes back ───────────────────────────────────────────────────────────
MESSAGES = ("downloading the update", "restarting on the new version", "this machine runs the new version")
log = journal(killed) if killed else []
after = [(t, line) for t, line in log if kill_t is not None and t > kill_t]
wanted = ("daemon started",) if sc == "f" else MESSAGES
told = next((t for t, line in after if any(w in line for w in wanted)), None)
used = "daemon started" if sc == "f" else "controller-answered message"
if told is None and sc == "d":
    told, used = next((t for t, line in after if "daemon started" in line), None), "daemon started"
back_seen = float(kill["back_seen_t"]) if "back_seen_t" in kill else None
active_poll = None
if back_seen is not None:
    for p in ok:
        if p["wall"] >= back_seen and any(
                names.get(m["id"]) == killed and m["state"] == "active" for m in p.get("machines", [])):
            active_poll = p["wall"]
            break
since_kill = lambda t: None if t is None or kill_t is None else round(t - kill_t, 3)
both = None if told is None or active_poll is None else since_kill(max(told, active_poll))
states = []
for p in ok:
    for m in p.get("machines", []):
        if names.get(m["id"]) == killed and (not states or states[-1][1] != m["state"]):
            states.append([rel(p["wall"]), m["state"]])
result["back"] = {
    "new_process_after_kill_s": since_kill(back_seen),
    "controller_answered_after_kill_s": since_kill(told), "which_line": used,
    "first_active_poll_after_it_s": since_kill(active_poll),
    "active_again_s": both,
    "after_docker_start_s": (round(kill_t + both - float(kill["docker_start_t"]), 3)
                             if sc == "e" and both is not None else None),
    "came_back_with": label(kill.get("back_installed_sha")), "running": label(kill.get("back_exe_sha")),
    "version_rc": kill.get("back_version_rc"), "version": kill.get("back_version"),
    "machine_states_seen": states,
    "journal_after_kill": [re.sub(r"\x1b\[[0-9;]*m", "", line)[:220] for t, line in after
                           if "update" in line or "daemon started" in line or " WARN " in line
                           or " ERROR " in line][:25],
}

# ── the app, the end, the counts ────────────────────────────────────────────────────────────
summary = json.loads((R / "route.jsonl.summary.json").read_text())
failures = [r for r in lines(R / "route.jsonl") if not r.get("ok")]
result["requests"] = {k: summary.get(k) for k in ("sent", "ok", "failed", "failures", "max_ms", "p99_ms",
                                                  "longest_gap_between_successes_s")}
result["requests"]["failed_after_start_s"] = [rel(r["wall"]) for r in failures][:50]
result["pods"] = [line for line in (R / "setup-app.txt").read_text().splitlines() if '"pod"' in line]
result["machines_order"] = {"first_updating_after_start_s": first_updating, "first_on_B_after_start_s": first_b}
result["all_4_on_B_after_start_s"] = all_b
result["end_status"] = {k: last.get(k) for k in ("state", "target", "version", "reason")}
result["end_status"]["machines"] = {names.get(r["machine_id"]): [r["version"], r["state"]]
                                    for r in last.get("machines", [])}
result["downloads"] = downloads
result["daemon_starts_after_start"] = {
    m: sum("nca daemon started" in line and t > start for t, line in journal(m)) for m in machines}
result["polls"] = {"sent": len(polls), "failed": len(polls) - len(ok)}
sends = sorted(r["wall"] for r in lines(R / "route.jsonl"))
result["requests"]["largest_gap_between_sends_s"] = round(max((b - a for a, b in zip(sends, sends[1:])), default=0), 3)
result["requests"]["sent_from_to_after_start_s"] = [rel(sends[0]), rel(sends[-1])] if sends else None

# ── records the sentences rest on ───────────────────────────────────────────────────────────
points = {"a": ["after_kill", "back"], "b": ["after_kill", "back"], "c": ["after_kill", "back"],
          "d": ["after_kill", "back"], "e": ["stopped", "back"], "f": ["after_kill", "back"],
          "control": ["after_kill"]}[sc]
missing = [f"{p}_installed_sha" for p in points if not kill.get(f"{p}_installed_sha")]
missing += [f"sampler {m}" for m in machines if not history[m]]
missing += [f"end {m}" for m in machines if not final[m].get("final_installed_sha")]
result["missing_records"] = missing

# ── runs one complete binary and rejoins ────────────────────────────────────────────────────
end_exe = {m: label(final[m].get("final_exe_sha")) for m in machines}
last_rows = ok[-1].get("machines", []) if ok else []
killed_row = next((m for m in last_rows if names.get(m["id"]) == killed), {})
result["rejoined"] = {"killed_machine_daemon_runs": label(kill.get("back_exe_sha")), "end_daemons_run": end_exe,
                      "killed_machine_last_poll": {k: killed_row.get(k) for k in
                                                   ("role", "raft_role", "state", "daemon_version")}}
if sc == "f":
    before = [p for p in ok if p["wall"] <= kill_t]
    rows = before[-1]["update"]["machines"] if before else []
    result["mover_state_at_kill"] = next((r["state"] for r in rows if names.get(r["machine_id"]) == mover), None)
again = {m: [d for i, d in enumerate(ds) if any(x["complete"] for x in ds[:i])] for m, ds in downloads.items()}
result["downloaded_again_after_whole"] = {m: v for m, v in again.items() if v}

version_ok = kill.get("back_version_rc") == "0" and any(v in kill.get("back_version", "") for v in ALLOWED_VERSIONS)
if sc != "control":
    s = {
        "1_one_complete_binary": not bad_seen and not bad_history,
        "2_nca_version_runs": version_ok,
        "3_active_within_120s": both is not None and both <= 120,
        "4_all_on_B_within_600s": all_b is not None and all_b <= 600,
        "5_idle_no_target": last.get("state") == "idle" and last.get("target") is None,
        "6_events": (result["events"]["started"] == 1 and result["events"]["finished"] == 1
                     and all(n == 1 for n in updated.values())),
        "7_no_failed_request": summary["failed"] == 0 and summary["sent"] > 0,
    }
    if sc == "f":
        s["8_new_leader_no_repeat"] = (result.get("new_leader") is not None and s["6_events"]
                                       and not result["downloaded_again_after_whole"])
    s["9_runs_A_or_B_and_rejoined"] = (
        kill.get("back_exe_sha") in allowed
        and all(final[m].get("final_exe_sha") == b_sha for m in machines)
        and killed_row.get("state") == "active"
        and (killed_row.get("role") != "controller" or killed_row.get("raft_role") in ("leader", "follower")))
    if missing:
        s["1_one_complete_binary"] = None if s["1_one_complete_binary"] else False
    result["sentences"] = s
else:
    result["sentences"] = {"1_one_complete_binary": not bad_seen and not bad_history, "2_nca_version_runs": version_ok}
    result["control_end"] = {k: v for k, v in kill.items() if k.startswith("control_end")}

(R / "result.json").write_text(json.dumps(result, indent=1) + "\n")
print(json.dumps(result, indent=1))
