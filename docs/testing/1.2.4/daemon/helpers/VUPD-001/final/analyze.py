#!/usr/bin/env python3
"""VUPD-001: computes what EXPECTED.md fixes from the files run.sh left. Usage: analyze.py OUTDIR

Prints one JSON object: per key `observed` ("true", "false" or "not observed") and the numbers.
"""
import datetime
import json
import pathlib
import re
import sys

out = pathlib.Path(sys.argv[1])
RESULT = {}


def lines(name):
    path = out / name
    return [json.loads(x) for x in path.read_text().splitlines() if x.startswith("{")] if path.exists() else []


def whole(name):
    path = out / name
    if not path.exists():
        return None
    text = path.read_text()
    start = text.find("{")
    try:
        return json.loads(text[start:]) if start >= 0 else None
    except json.JSONDecodeError:
        return None


def put(key, holds, **numbers):
    RESULT[key] = {"observed": "not observed" if holds is None else ("true" if holds else "false"), **numbers}


def iso(stamp):
    return datetime.datetime.fromisoformat(stamp).timestamp()


machines = {}
for row in (out / "machines.tsv").read_text().splitlines():
    name, mid, role, raft, ingress, endpoint = row.split("\t")
    machines[mid] = {"name": name, "role": role}
name_of = {k: v["name"] for k, v in machines.items()}
controllers = [k for k, v in machines.items() if v["role"] == "controller"]
workers = [k for k, v in machines.items() if v["role"] == "worker"]

timeline = lines("timeline.jsonl")
polls = sorted((x for x in timeline if x["kind"] == "status"), key=lambda x: x["mono"])
ok_polls = [x for x in polls if x["ok"]]
events = [x for x in timeline if x["kind"] == "event"]
start = whole("start.json")
t_call = start["wall"] if start and "wall" in start else None
finished = next((e for e in events if e["type"] == "update.finished"), None)
started = next((e for e in events if e["type"] == "update.started"), None)
window = (t_call - 2, finished["event_time"] + 30 if finished else t_call + 600)
RESULT["run"] = {
    "start_call_wall": t_call, "window_s": round(window[1] - window[0], 1),
    "update_started_to_finished_s": round(finished["event_time"] - started["event_time"], 2) if finished and started else None,
    "call_answer": {k: start["update"].get(k) for k in ("state", "target", "version")} if start else None,
    "uptime_start": (out / "uptime-start.txt").read_text().strip(),
    "uptime_end": (out / "uptime-end.txt").read_text().strip(),
}


def inside(x):
    return window[0] <= x["wall"] <= window[1]


# requests
per_client, holds = {}, True
for name in ("route", "pod"):
    all_lines = lines(name + ".jsonl")
    part = [x for x in all_lines if inside(x)]
    failed = [x for x in part if not x["ok"]]
    need = int(0.9 * 20 * (window[1] - window[0]))
    covers = bool(all_lines) and finished is not None and (
        min(x["wall"] for x in all_lines) < t_call and max(x["wall"] for x in all_lines) > finished["event_time"])
    holds = holds and not failed and len(part) >= need and covers
    per_client[name] = {
        "sent_in_window": len(part), "needed": need, "failed_in_window": len(failed), "covers_the_update": covers,
        "max_ms": max((x["ms"] for x in part), default=None),
        "max_late_ms": max((x["late_ms"] for x in part), default=None),
        "sent_in_all": len(all_lines), "failed_in_all": sum(not x["ok"] for x in all_lines),
        "failures": [{k: x[k] for k in ("wall", "status", "error", "ms")} for x in all_lines if not x["ok"]][:10],
    }
put("requests", holds, **per_client)

# deploys
all_deploys = sorted(lines("deploy.jsonl"), key=lambda x: x["n"])
part = [x for x in all_deploys if inside(x)]
bad = [x for x in part if not (x["deploy_ok"] and x["deploy_ms"] <= 10000 and x["ready"] and x.get("ready_ms", 1e12) <= 60000)]
summary = whole("deploy.jsonl.summary.json") or {}
every_5_s = int(0.9 * (window[1] - window[0]) / 5)
actions = sorted({str(x.get("action")) for x in part})
put("deploys", len(part) >= max(10, every_5_s) and not bad and summary.get("unfinished") == 0
    and set(actions) <= {"created", "updated"} and len({x.get("deployment") for x in part}) == len(part),
    needed=max(10, every_5_s), actions=actions, distinct_deployments=len({x.get("deployment") for x in part}),
    in_window=len(part), bad_in_window=len(bad), unfinished=summary.get("unfinished"),
    max_deploy_ms=max((x["deploy_ms"] for x in part), default=None),
    max_ready_ms=max((x.get("ready_ms", 0) for x in part), default=None),
    in_all=len(all_deploys), ready_in_all=sum(x["ready"] for x in all_deploys),
    bad=[{k: x.get(k) for k in ("n", "app", "wall", "deploy_ok", "deploy_ms", "ready", "ready_ms", "ready_state", "error", "ready_error")} for x in bad][:10])

# journals
journal = {}
MARKS = {"download": "downloading the update", "restart": "restarting on the new version",
         "stopping": "nca daemon stopping", "started": "nabedra_container_apps: daemon started",
         "active": "this machine runs the new version", "handover": "handing the lead over before this machine is updated"}
for mid, m in machines.items():
    found = {k: [] for k in MARKS}
    path = out / "after" / f"{m['name']}.nca.log"
    warnings = []
    for line in path.read_text(errors="replace").splitlines() if path.exists() else []:
        stamp = line.split(" ", 1)[0]
        plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
        for key, text in MARKS.items():
            if text in plain:
                found[key].append(iso(stamp))
        if " WARN " in plain or " ERROR " in plain:
            warnings.append(plain[:300])
    journal[mid] = {**found, "warnings": warnings}

observe = {n: whole(f"{n}/observe.json") for n in ("before", "after", "after2")}
after = observe["after"]["machines"]
sums = dict(reversed(x.split(None, 1)) for x in (out / "binaries.txt").read_text().splitlines() if len(x.split()) == 2)
sha_b = next(v for k, v in sums.items() if k.strip().endswith("/rel/updF/B"))

# setup: what was there before the start call
sha_run = [x.split()[0] for x in (out / "binaries.txt").read_text().splitlines() if len(x.split()) == 2][2]
first = observe["before"]["machines"]
running = {n: (m.get("version"), m.get("sha256") == sha_run) for n, m in first.items()}
web = observe["before"]["pods"]["web"]
roles = sorted(m["role"] for m in machines.values())
put("setup", roles == ["controller"] * 3 + ["worker"] * 2 and len(running) == 5
    and all("1.2.5" in (v or "") and same for v, same in running.values())
    and len(web) == 4 and all(p.get("ready") for p in web) and len({p.get("on") for p in web}) >= 3
    and bool(start) and start["update"]["target"] == "1.2.6" and start["update"]["last_check"]["result"] == "update",
    roles=roles, nca_version_and_sha_is_the_runs=running,
    web_pods=[[p["pod"], p.get("on"), p.get("ready")] for p in web],
    start_target=start["update"]["target"] if start else None)

# all_on_b
first_all = next((p for p in ok_polls if t_call and p["wall"] >= t_call
                  and len(p["update"]["machines"]) == 5 and all(m["version"] == "1.2.6" for m in p["update"]["machines"])), None)
versions = {n: (m.get("version"), m.get("sha256") == sha_b) for n, m in after.items() if n != "m6"}
put("all_on_b", bool(first_all) and first_all["wall"] - t_call <= 600 and len(versions) == 5
    and all("1.2.6" in (v or "") and same for v, same in versions.values()),
    seconds_from_call=round(first_all["wall"] - t_call, 1) if first_all else None,
    nca_version_and_sha_is_b=versions)

# one_controller
gaps = {}
for mid in controllers:
    g = after[name_of[mid]]["daemon_gaps"]
    gaps[name_of[mid]] = [(iso(x["stopping"]), iso(x["started"]), x["away_s"]) for x in g]
flat = sorted((a, b, n) for n, g in gaps.items() for a, b, _ in g)
overlaps = [(x[2], y[2], round(x[1] - y[0], 3)) for i, x in enumerate(flat) for y in flat[i + 1:]
            if x[2] != y[2] and y[0] < x[1]]
together = []
for p in ok_polls:
    who = [name_of.get(m["machine_id"], m["machine_id"]) for m in p["update"]["machines"]
           if m["role"] == "controller" and m["state"] == "updating"]
    if len(who) > 1:
        together.append({"wall": p["wall"], "updating": who})
once = all(len(g) == 1 for g in gaps.values()) and len(gaps) == 3
put("one_controller", once and not overlaps and not together,
    away_s={n: [x[2] for x in g] for n, g in gaps.items()},
    away_at={n: [[round(a - t_call, 3), round(b - t_call, 3)] for a, b, _ in g] for n, g in gaps.items()},
    overlapping_gaps=overlaps, polls_with_two_controllers_updating=len(together), first_such_polls=together[:3])

# the moves
moves = sorted((journal[m]["download"][0], m) for m in machines if journal[m]["download"])
order = [m for _, m in moves]
active = {m: journal[m]["active"][0] for m in machines if journal[m]["active"]}
table = [{"machine": name_of[m], "id": m, "role": machines[m]["role"], "download_at_s": round(t - t_call, 3),
          "restart_at_s": round(journal[m]["restart"][0] - t_call, 3) if journal[m]["restart"] else None,
          "active_at_s": round(active[m] - t_call, 3) if m in active else None} for t, m in moves]

# leader_last
leader = (out / "leader-at-start.txt").read_text().split()[1]
updated = [e["data"]["machine_id"] for e in events if e["type"] == "update.machine_updated"]
updated_controllers = [m for m in updated if m in controllers]
ctl_order = [m for m in order if m in controllers]
put("leader_last", bool(ctl_order) and len(ctl_order) == 3 and ctl_order[-1] == leader
    and bool(updated_controllers) and updated_controllers[-1] == leader,
    leader_at_start=name_of.get(leader, leader), controller_move_order=[name_of[m] for m in ctl_order],
    controller_updated_event_order=[name_of.get(m, m) for m in updated_controllers],
    hand_over_logged_by=[name_of[m] for m in machines if journal[m]["handover"]])

# deploy_endpoint (the reading fixed for VUPD-001)
endpoint = (whole("deploy.jsonl.summary.json") or {}).get("endpoint")
ids_of = {row.split("\t")[5]: row.split("\t")[1] for row in (out / "machines.tsv").read_text().splitlines()}
at = ids_of.get(endpoint)
rank = ctl_order.index(at) + 1 if at in ctl_order else None
put("deploy_endpoint", at in controllers and at != leader and rank in (1, 2),
    endpoint=endpoint, machine=name_of.get(at), leader_at_start=name_of.get(leader), moved_as_controller_number=rank)

# one_after_another
late_starts = []
for i in range(1, len(order)):
    before, this = order[i - 1], order[i]
    margin = journal[this]["download"][0] - active.get(before, float("inf"))
    late_starts.append({"next": name_of[this], "after": name_of[before],
                        "s_after_the_one_before_was_active": None if before not in active else round(margin, 3)})
poll_bad = []
for p in ok_polls:
    version = {m["machine_id"]: m["version"] for m in p["update"]["machines"]}
    for m in p["update"]["machines"]:
        if m["state"] == "updating" and m["machine_id"] in order:
            behind = [name_of[x] for x in order[: order.index(m["machine_id"])] if version.get(x) != "1.2.6"]
            if behind:
                poll_bad.append({"wall": p["wall"], "updating": name_of[m["machine_id"]], "not_yet_on_b": behind})
workers_after = (len(active) == 5 and all(journal[w]["download"] for w in workers)
                 and min(journal[w]["download"][0] for w in workers) > max(active[c] for c in controllers))
put("one_after_another", len(order) == 5 and len(active) == 5
    and all((x["s_after_the_one_before_was_active"] or -1) > 0 for x in late_starts) and not poll_bad and workers_after,
    moves=table, gaps_between_moves=late_starts, polls_out_of_order=len(poll_bad), first_such_polls=poll_bad[:3],
    workers_after_all_controllers=workers_after)

# pods_untouched
before_pods = {p["pod"]: p for p in observe["before"]["pods"]["web"]}
after_pods = {p["pod"]: p for p in observe["after"]["pods"]["web"]}
keys = ("machine_id", "on", "container", "container_started_at")
same = (len(before_pods) == 4 and before_pods.keys() == after_pods.keys()
        and all(before_pods[k].get("container") and all(before_pods[k].get(f) == after_pods[k].get(f) for f in keys) for k in before_pods))
put("pods_untouched", same,
    before={k: [v.get("on"), str(v.get("container"))[:12], v.get("container_started_at")] for k, v in before_pods.items()},
    after={k: [v.get("on"), str(v.get("container"))[:12], v.get("container_started_at")] for k, v in after_pods.items()},
    machines_with_a_web_pod=len({v.get("on") for v in before_pods.values()}))

# events
up_to_finish = events[: events.index(finished) + 1] if finished else events
types = [e["type"] for e in up_to_finish]
ids = [e["data"].get("machine_id") for e in up_to_finish if e["type"] == "update.machine_updated"]
holds = (types.count("update.started") == 1 and types.count("update.finished") == 1 and len(ids) == 5
         and set(ids) == set(machines) and "update.machine_failed" not in types and "update.stopped" not in types
         and types.index("update.started") < types.index("update.machine_updated")
         and types[-1] == "update.finished"
         and len(types) - 1 - types[::-1].index("update.machine_updated") < types.index("update.finished"))
put("events", holds, stream=[(e["type"], name_of.get(e["data"].get("machine_id")),
                              round(e["event_time"] - t_call, 3)) for e in events])

# status_during
during, straddling = [], []
for p in polls:
    if not (started and finished):
        break
    begun, done = p["wall"], p["wall"] + p["ms"] / 1000
    if started["event_time"] <= begun and done <= finished["event_time"]:
        during.append(p)
    elif done >= started["event_time"] and begun <= finished["event_time"]:
        straddling.append({"sent_after_started_s": round(begun - started["event_time"], 3), "ms": p["ms"], "ok": p["ok"],
                           "state": p.get("update", {}).get("state"), "target": p.get("update", {}).get("target")})
answered = [p for p in during if p["ok"]]
wrong = [p for p in answered if not (p["update"]["target"] == "1.2.6" and p["update"]["state"] == "updating"
         and len(p["update"]["machines"]) == 5 and all(m["version"] and m["state"] for m in p["update"]["machines"]))]
seen = {name_of[mid]: sum(any(m["machine_id"] == mid and m["state"] == "updating" for m in p["update"]["machines"]) for p in ok_polls)
        for mid in machines}
states = sorted({m["state"] for p in answered for m in p["update"]["machines"]})
# A poll sent just before an event and answered after it is not wrong: list them with their offsets.
put("status_during", bool(answered) and not wrong and all(seen.values()),
    polls=len(during), failed=len(during) - len(answered), wrong=len(wrong), straddling_an_edge=straddling,
    wrong_examples=[{"wall_after_start_event": round(p["wall"] - started["event_time"], 3),
                     "wall_before_finish_event": round(finished["event_time"] - p["wall"], 3), "ms": p["ms"],
                     "target": p["update"]["target"], "state": p["update"]["state"]} for p in wrong][:5],
    polls_showing_updating=seen, machine_states_seen=states,
    failed_errors=sorted({p.get("error", "")[:200] for p in during if not p["ok"]})[:5],
    polls_in_all=len(polls), poll_errors_in_all=sum("error" in p for p in polls))


def the_status(name):
    value = whole(name)
    return value.get("update") if value else None


# status_after
sdk = the_status("sdk-after.json") or (ok_polls[-1]["update"] if ok_polls else None)
put("status_after", bool(sdk) and sdk["version"] == "1.2.6" and sdk["state"] == "idle" and sdk["target"] is None
    and len(sdk["machines"]) == 5 and all(m["version"] == "1.2.6" and m["state"] == "updated" for m in sdk["machines"]),
    status={k: sdk[k] for k in ("version", "target", "state", "reason")} if sdk else None,
    machines=[[name_of.get(m["machine_id"]), m["version"], m["state"]] for m in sdk["machines"]] if sdk else None)

# old_refused
if (out / "join-old.rc").exists():
    rc = int((out / "join-old.rc").read_text())
    text = (out / "join-old.txt").read_text()
    listed = len(whole("machines-after-join.json")["items"])
    put("old_refused", rc != 0 and "daemon version 1.2.5" in text and listed == 5,
        exit_status=rc, output=text.strip()[:600], machines_listed=listed,
        binary_version=(out / "join-old-version.txt").read_text().strip())
else:
    put("old_refused", None)

# second_start
two = the_status("start2.json")
third = whole("cli-third.json")
if two and third and observe["after2"]:
    def said(s):
        check = s.get("last_check") or {}
        return (check.get("result") == "up_to_date" and "up to date" in check.get("message", "")
                and s["state"] == "idle" and s["target"] is None)
    second = observe["after2"]["machines"]
    changed = [(n, f) for n in ("m1", "m2", "m3", "m4", "m5") for f in ("version", "sha256", "pid", "process_start")
               if after[n].get(f) != second[n].get(f)]
    pods2 = {p["pod"]: (p.get("container"), p.get("container_started_at")) for p in observe["after2"]["pods"]["web"]}
    pods1 = {k: (v.get("container"), v.get("container_started_at")) for k, v in after_pods.items()}
    text = (out / "cli-second.txt").read_text()
    put("second_start", said(two) and said(third) and not changed and pods1 == pods2
        and "up to date" in text and text.rstrip().endswith("rc=0"),
        sdk_answer={"state": two["state"], "target": two["target"], "last_check": two["last_check"]},
        cli_answer={"state": third["state"], "target": third["target"], "last_check": third["last_check"]},
        changed_on_machines=changed, web_containers_same=pods1 == pods2,
        events_after_finish=[(e["type"], e["data"].get("machine_id"), e["data"].get("reason")) for e in
                             [x for x in lines("timeline2.jsonl") if x["kind"] == "event"]
                             if finished and e["event_time"] > finished["event_time"]])
else:
    put("second_start", None)

# cli_status
wire, table_text = whole("cli-after.json"), (out / "cli-after.txt").read_text() if (out / "cli-after.txt").exists() else ""
full = the_status("sdk-after.json")
if wire and full and table_text:
    differences = []
    for key in ("version", "target", "state", "reason", "automatic", "source"):
        if wire.get(key) != full.get(key):
            differences.append([key, wire.get(key), full.get(key)])

    def same_time(ms, seconds):
        if ms is None or seconds is None:
            return ms is None and seconds is None
        return abs(ms - seconds * 1000) <= 1

    if not same_time(wire.get("next_check"), full.get("next_check")):
        differences.append(["next_check", wire.get("next_check"), full.get("next_check")])
    a, b = wire.get("last_check") or {}, full.get("last_check") or {}
    for key in ("result", "version", "message"):
        if a.get(key) != b.get(key):
            differences.append(["last_check." + key, a.get(key), b.get(key)])
    if not same_time(a.get("at"), b.get("at")):
        differences.append(["last_check.at", a.get("at"), b.get("at")])
    rows = lambda s: sorted((m["machine_id"], m["role"], m["version"], m["state"], m["reason"] or "") for m in s["machines"])
    if rows(wire) != rows(full):
        differences.append(["machines", rows(wire), rows(full)])
    field = lambda key: next((x[len(key):].strip() for x in table_text.splitlines() if x.startswith(key + " ")), None)
    machine_rows = [x.split() for x in table_text.splitlines() if re.match(r"^\d{16}\s+\S+\s+\S+\s+\S+", x)]
    text_ok = (field("version") == "1.2.6" and field("state") == "idle" and field("target") == "-"
               and field("source") == full["source"] and field("result") == b.get("message")
               and sorted((r[0], r[1], r[2], r[3]) for r in machine_rows)
               == sorted((m["machine_id"], m["role"], "1.2.6", "updated") for m in full["machines"])
               and len(machine_rows) == 5)
    put("cli_status", not differences and text_ok, differences=differences, text_matches=text_ok, text=table_text.splitlines())
else:
    put("cli_status", None)

RESULT["journal_warnings"] = {name_of[m]: journal[m]["warnings"][:12] for m in machines}
RESULT["journal_warning_counts"] = {name_of[m]: len(journal[m]["warnings"]) for m in machines}
# Added: the laptop's load beside the counts of failed requests (recorded, not judged).
load = []
if (out / "load.tsv").exists():
    for row in (out / "load.tsv").read_text().splitlines():
        f = row.split()
        if len(f) >= 4:
            load.append((float(f[0]), float(f[1]), int(f[4]) if len(f) > 4 else 0))
judged = [x for x in load if window[0] <= x[0] <= window[1]]


def load_at(wall):
    near = min(load, key=lambda x: abs(x[0] - wall), default=None)
    return None if near is None else near[1]


RESULT["load"] = {
    "samples_in_window": len(judged),
    "load1_min": min((x[1] for x in judged), default=None),
    "load1_max": max((x[1] for x in judged), default=None),
    "samples_with_a_rustc": sum(x[2] > 0 for x in judged),
    "failed_requests": {name: [{"wall": x["wall"], "inside_window": inside(x), "load1": load_at(x["wall"]),
                                "status": x["status"], "error": x["error"], "ms": x["ms"]}
                               for x in lines(name + ".jsonl") if not x["ok"]][:40]
                        for name in ("route", "pod")},
}
# Added: the ingress containers before and after (recorded, not judged).
RESULT["ingress_containers"] = {
    moment: {n: sorted([c["name"], c["id"][:12], c["started_at"], c["state"]]
                       for c in m["containers"] if "nca.alloc" not in c["labels"])
             for n, m in observe[moment]["machines"].items()}
    for moment in ("before", "after") if observe.get(moment)
}
# Added: CPU cap and throttling of the web pods before and after (recorded, not judged).
RESULT["web_pods_cpu"] = {
    moment: {p["pod"]: {"cpu_limit": p.get("cpu_limit"), "cpu_stat": p.get("cpu_stat")}
             for p in observe[moment]["pods"]["web"]}
    for moment in ("before", "after") if observe.get(moment)
}
seq = [p["leader_id"] for p in polls if p.get("leader_id")]
RESULT["leader_ids_seen"] = [name_of.get(x, x) for i, x in enumerate(seq) if i == 0 or seq[i - 1] != x]
print(json.dumps(RESULT, indent=1))
