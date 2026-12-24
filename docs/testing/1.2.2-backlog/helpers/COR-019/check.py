#!/usr/bin/env python3
"""COR-019 on a live cluster: a drain or a leave of a machine that runs a job attempt which never ends.

Expectations are in ``expectations.md``. Runs on the WSL host beside a cluster made by ``live prepare && live enroll``
(controllers m1, m2, m4, worker m3). The admin key is read from ``$LIVE_WORK/api_key`` and never printed.

    check.py leave SEED OUT    `nca machine leave`, run in machine 3's container
    check.py drain SEED OUT    `machines.drain` of the SDK with its default timeout
    check.py eval OUT          judge again from OUT/raw.json and the Docker event files (no cluster needed)

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, COR019_OBSERVE_S (default 780), PYTHONPATH with the SDK.
Exit 0 when every check passes, 1 otherwise, 2 when the run could not be made.
"""
import json
import os
import random
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
MODE = sys.argv[1]
if MODE == "eval":
    SEED, OUT = None, sys.argv[2]
else:
    SEED, OUT = int(sys.argv[2]), sys.argv[3]
os.makedirs(OUT, exist_ok=True)
OBSERVE_S = float(os.environ.get("COR019_OBSERVE_S", "780"))
NAMES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
TARGET = "m3"
RETRIES, RESULTS = [], []
LOGFILE = open(os.path.join(OUT, "check.log"), "a")

# The bounds of the record, in seconds.
STOP_MIN, STOP_MAX = 600.0, 690.0  # "between 10 m and 11 m 30 s after the command"
SECOND_MAX = 60.0                  # "a second attempt ... starts on machine 1 or 2 within 60 s after that"
GONE_MAX = 720.0                   # "removed within 12 m" / "0 pods on machine 3 within 12 m"
SPEC_GONE_MAX = 690.0              # SPEC: 10 m + 30 s + 60 s of the command (reported beside GONE_MAX)


def say(text):
    line = f"{time.strftime('%H:%M:%S', time.gmtime())} {text}"
    print(line, flush=True)
    LOGFILE.write(line + "\n")
    LOGFILE.flush()


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def check(cid, ok, detail, required=True):
    RESULTS.append({"id": cid, "ok": bool(ok), "required": required, "detail": detail})
    say(f"{'PASS' if ok else 'FAIL'} {cid}{'' if required else ' (observation)'}: {detail}")


# ───────────────────────────── judging ─────────────────────────────

def docker_events(name):
    out = []
    try:
        with open(os.path.join(OUT, f"docker-events-{name}.jsonl")) as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except FileNotFoundError:
        pass
    return out


def attempt_events(run_id):
    """Container events of the run's attempts on every machine, by time."""
    rows = []
    for m in NAMES:
        for e in docker_events(m):
            attrs = e.get("Actor", {}).get("Attributes", {})
            alloc = attrs.get("nca.alloc", "")
            if run_id not in alloc:
                continue
            rows.append({"machine": m, "action": e.get("Action"), "t": e.get("timeNano", 0) / 1e9,
                         "alloc": alloc, "attempt": int(alloc.rsplit("/", 1)[1]),
                         "container": e.get("Actor", {}).get("ID", "")[:12],
                         "signal": attrs.get("signal"), "exit": attrs.get("exitCode")})
    return sorted(rows, key=lambda r: r["t"])


def judge(raw):
    mode, t0, ids = raw["mode"], raw["t0"], raw["ids"]
    say(f"judging seed {raw['seed']} mode {mode} sigterm={raw['choices']['sigterm']}")
    name_of = {v: k for k, v in ids.items()}
    ev = attempt_events(raw["run_id"])
    rel = lambda t: None if t is None else round(t - t0, 3)  # noqa: E731
    loads = {s["t"]: s["load"] for s in raw["samples"]}

    def load_at(t):
        return None if t is None or not loads else loads[min(loads, key=lambda x: abs(x - t))]

    pre = raw["precondition"]
    check("pre", pre["voter_ids"] and ids[TARGET] not in pre["voter_ids"] and len(pre["voter_ids"]) == 3
          and pre["run_state"] == "running" and [a["machine_id"] for a in pre["attempts"]] == [ids[TARGET]]
          and pre["containers_on_target"] == 1 and pre["pods_on_target"] == 1 and pre["retries"] == 0
          and pre["schedule"] is None,
          f"voters {sorted(name_of.get(v, v) for v in pre['voter_ids'])}, leader {name_of.get(pre['leader_id'])}; run "
          f"{pre['run_state']} with {len(pre['attempts'])} attempt on "
          f"{[name_of.get(a['machine_id']) for a in pre['attempts']]}; pod containers on m3 {pre['containers_on_target']}, "
          f"pods listed on m3 {pre['pods_on_target']}; retries {pre['retries']}, schedule {pre['schedule']}")

    die = next((e for e in ev if e["machine"] == TARGET and e["attempt"] == 1 and e["action"] == "die"), None)
    kills = [(rel(e["t"]), e["signal"]) for e in ev if e["machine"] == TARGET and e["attempt"] == 1 and e["action"] == "kill"]
    t_die = die["t"] if die else None
    check("stop", die is not None and STOP_MIN <= t_die - t0 <= STOP_MAX,
          f"attempt 1 died {rel(t_die)} s after the command (bound {STOP_MIN:.0f} to {STOP_MAX:.0f}); exit code "
          f"{die['exit'] if die else None}; signals (s after the command, number) {kills}; load {load_at(t_die)}")

    starts = [e for e in ev if e["attempt"] >= 2 and e["action"] == "start"]
    second = starts[0] if starts else None
    t_second = second["t"] if second else None
    gap = None if None in (t_die, t_second) else round(t_second - t_die, 3)
    check("second", second is not None and second["attempt"] == 2 and second["machine"] in ("m1", "m2")
          and gap is not None and 0 < gap <= SECOND_MAX,
          f"attempt {second['attempt'] if second else None} started on {second['machine'] if second else None} "
          f"{rel(t_second)} s after the command, {gap} s after attempt 1 died (bound {SECOND_MAX:.0f}); load {load_at(t_second)}")

    final = raw["final"]
    attempts = final["run"].get("attempts") or []
    brief = [(a["attempt"], a["state"], name_of.get(a.get("machine_id")), a.get("message"), a.get("exit_code")) for a in attempts]
    check("retries", final["run"]["state"] == "running" and final["run"]["attempt"] == 2 and len(attempts) == 2
          and attempts[0]["state"] == "cancelled" and attempts[1]["state"] == "running"
          and name_of.get(attempts[1].get("machine_id")) in ("m1", "m2") and len({e["container"] for e in starts}) == 1,
          f"retries=0; run {final['run']['state']}, attempt {final['run']['attempt']}; attempts (n, state, machine, "
          f"message, exit) {brief}; containers started for attempts 2 and up: {len({e['container'] for e in starts})}")
    running2 = [(m, c["alloc"]) for m, cs in final["containers"].items() for c in cs
                if raw["run_id"] in c["alloc"] and c["state"] == "running"]
    check("one_copy", len(running2) == 1 and running2[0][0] in ("m1", "m2") and running2[0][1].endswith("/2"),
          f"running containers of the run at the end: {running2}")

    if mode == "leave":
        gone = next((s["t"] for s in raw["samples"] if s["t"] >= t0 and s["target"] is None), None)
        word = "m3 removed from /v3/machines"
    else:
        gone = next((s["t"] for s in raw["samples"] if s["t"] >= t0 and s["target_pods"] == 0), None)
        word = "0 pods listed on m3"
    at_12m = next((s for s in raw["samples"] if s["t"] >= t0 + GONE_MAX), None)
    listed = "" if at_12m is None else f"; at {rel(at_12m['t'])} s m3 is {at_12m['target']!r} with {at_12m['target_pods']} pods"
    check("gone", gone is not None and gone - t0 <= GONE_MAX,
          f"{word} {rel(gone)} s after the command (bound {GONE_MAX:.0f}){listed}; load {load_at(gone)}")
    check("gone_spec", gone is not None and gone - t0 <= SPEC_GONE_MAX,
          f"{word} {rel(gone)} s after the command (SPEC bound {SPEC_GONE_MAX:.0f}: drain timeout + 30 s + 60 s)", required=False)
    left = final["containers"].get(TARGET)
    check("m3_empty", left is not None and not left, f"pod containers left on m3 (docker ps -a, label nca.alloc): {left}")

    cmd = raw["command"]
    if mode == "leave":
        check("leave_cli", cmd.get("rc") == 0,
              f"`nca machine leave` exit {cmd.get('rc')} after {cmd.get('took')} s; stdout {cmd.get('stdout')!r}; "
              f"stderr {cmd.get('stderr')!r}; load {cmd.get('load_end')}")
    else:
        d = final["drain"]
        check("drain_done", d.get("state") == "completed" and final["target_state"] == "draining",
              f"drain read: state {d.get('state')}, reason {d.get('reason')}, message {d.get('message')}; machine state "
              f"{final['target_state']}")
        check("drain_call", cmd.get("raised") is None,
              f"machines.drain() {'returned' if cmd.get('raised') is None else 'raised ' + str(cmd.get('raised'))} after "
              f"{cmd.get('took')} s: {cmd.get('message')}; load {cmd.get('load_end')}", required=False)

    bad = [r["id"] for r in RESULTS if r["required"] and not r["ok"]]
    summary = {"seed": raw["seed"], "mode": mode, "sigterm": raw["choices"]["sigterm"], "results": RESULTS,
               "failed": bad, "t0": t0, "load_at_command": raw["load_at_command"], "load_end": raw["load_end"],
               "seconds_after_command": {"attempt1_died": rel(t_die), "attempt2_started": rel(t_second),
                                         "gone": rel(gone), "second_after_stop": gap},
               "signals": kills, "attempt_events": [{**e, "t": rel(e["t"])} for e in ev],
               "leader_retries": raw["retries"]}
    json.dump(summary, open(os.path.join(OUT, "results.json"), "w"), indent=1)
    say(f"{sum(1 for r in RESULTS if r['ok'])} of {len(RESULTS)} checks pass; required failures {bad}; "
        f"503 no-leader retries {len(raw['retries'])}")
    return 0 if not bad else 1


if MODE == "eval":
    sys.exit(judge(json.load(open(os.path.join(OUT, "raw.json")))))

# ───────────────────────────── the cluster side ─────────────────────────────

sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import restore_lib as R  # noqa: E402
from nabedra_container_apps import Cluster, Job  # noqa: E402

KEY = open(os.path.join(R.WORK, "api_key")).read().strip()
IMG = f"{R.REGISTRY}/live/busybox:stable"
SDK = {m: Cluster(f"https://{R.ip(m)}:7400", api_key=KEY) for m in CONTROLLERS}
APIS = {m: R.Api(R.ip(m), KEY) for m in CONTROLLERS}


def raw_call(method, path, via, params=None, timeout=15):
    """A raw /v3 call; a 503 without a leader is sent again for up to 30 s and counted."""
    end = time.time() + 30
    while True:
        st, out = APIS[via].call(method, path, params=params, timeout=timeout)
        if st == 503 and "leader" in json.dumps(out) and time.time() < end:
            RETRIES.append({"t": time.time(), "method": method, "path": path, "answer": str(out)[:120]})
            time.sleep(1)
            continue
        return st, out


def get(path, via, params=None):
    st, out = raw_call("GET", path, via, params)
    if st != 200:
        raise RuntimeError(f"GET {path} -> {st} {str(out)[:200]}")
    return out


def name_of(row):
    return "m" + row["address"].split(":")[0].rsplit(".", 1)[1][1:]


def containers(m):
    """Pod containers (label nca.alloc) of a machine's inner Docker, stopped ones included."""
    out = R.inner(m, "ps", "-a", "--filter", "label=nca.alloc", "--format", '{{.ID}} {{.State}} {{.Label "nca.alloc"}}')
    return [{"id": f[0], "state": f[1], "alloc": f[2]} for f in (line.split() for line in out.splitlines()) if len(f) == 3]


def events_after(cursor, via):
    items = []
    while True:
        page = get("/v3/events", via, {"cursor": cursor, "limit": 1000})["items"]
        if not page:
            return items
        items += page
        cursor = max(e["id"] for e in page)


def wait(predicate, timeout, what):
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001
            last = repr(exc)[:200]
        time.sleep(1)
    raise RuntimeError(f"setup: {what} {last or ''}")


def main():
    mode = MODE
    rng = random.Random(f"cor019-{SEED}")
    sigterm = "ignore" if mode == "drain" else ("ignore", "exit143", "exit0")[SEED % 3]
    choices = {"sigterm": sigterm, "deploy_via": rng.choice(CONTROLLERS), "run_via": rng.choice(CONTROLLERS),
               "watch_via": rng.choice(CONTROLLERS), "command_via": rng.choice(CONTROLLERS),
               "label_order": rng.sample(["m1", "m2"], 2), "pause_s": round(rng.uniform(0, 15), 2)}
    say(f"seed {SEED} mode {mode} choices {json.dumps(choices)} load {load()}")
    via = choices["watch_via"]
    status = get("/v3/cluster/status", via)
    listed = {name_of(m): m for m in get("/v3/machines", via)["items"]}
    if sorted(listed) != NAMES or any(m["state"] != "active" for m in listed.values()):
        raise RuntimeError(f"setup: machines {[(k, v['state']) for k, v in listed.items()]}")
    ids = {n: m["id"] for n, m in listed.items()}
    say("machines " + ", ".join(f"{n}={m['id']} role={m['role']}" for n, m in sorted(listed.items())))

    procs = []
    since = str(int(time.time()) - 1)
    for name in NAMES:
        f = open(os.path.join(OUT, f"docker-events-{name}.jsonl"), "w")
        cmd = ["docker", "exec", R.ctr(name), "docker", "events", "--since", since, "--format", "{{json .}}",
               "--filter", "type=container"]
        for a in ("create", "start", "die", "kill", "destroy"):
            cmd += ["--filter", f"event={a}"]
        procs.append(subprocess.Popen(cmd, stdout=f, stderr=subprocess.DEVNULL))

    script = {"ignore": "trap '' TERM; while :; do sleep 3600; done",
              "exit143": "trap 'exit 143' TERM; while :; do sleep 3600 & wait $!; done",
              "exit0": "trap 'exit 0' TERM; while :; do sleep 3600 & wait $!; done"}[sigterm]
    job_id = f"cor019-s{SEED}"
    SDK["m1"].machines.label(ids[TARGET], {"cor019": "1"})
    SDK[choices["deploy_via"]].deploy(Job(job_id, image=IMG, command=["sh", "-c", script], retries=0,
                                          requires={"cor019": "1"}, reserved_cpu=0.02, reserved_memory="16Mi"))
    run = SDK[choices["run_via"]].jobs.run(job_id)
    say(f"job {job_id} run {run.id} triggered")

    def running_on_target():
        r = get(f"/v3/runs/{run.id}", via)
        c = [x for x in containers(TARGET) if run.id in x["alloc"] and x["state"] == "running"]
        return r["state"] == "running" and len(c) == 1 and r

    wait(running_on_target, 90, "attempt 1 running on m3")
    for m in choices["label_order"]:
        SDK["m1"].machines.label(ids[m], {"cor019": "1"})
    time.sleep(3 + choices["pause_s"])

    status = get("/v3/cluster/status", via)
    stored = get(f"/v3/jobs/{job_id}", via)
    r = get(f"/v3/runs/{run.id}", via)
    precondition = {"voter_ids": status["voter_ids"], "leader_id": status["leader_id"], "run_state": r["state"],
                    "attempts": r["attempts"], "containers_on_target": len(containers(TARGET)),
                    "pods_on_target": len(get(f"/v3/machines/{ids[TARGET]}/pods", via)["items"]),
                    "retries": stored.get("retries"), "schedule": stored.get("schedule"), "job": stored,
                    "labels": {n: m["labels"] for n, m in
                               ((name_of(x), x) for x in get("/v3/machines", via)["items"])},
                    "containers": {m: containers(m) for m in NAMES}}
    cursor = max((e["id"] for e in events_after(0, via)), default=0)

    # ── the command ──
    command = {}
    load_at_command = load()
    t0 = time.time()
    if mode == "leave":
        proc = subprocess.Popen(["docker", "exec", R.ctr(TARGET), "nca", "--json", "machine", "leave"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def finish_cli():
            out, err = proc.communicate()
            command.update(rc=proc.returncode, took=round(time.time() - t0, 3), load_end=load(),
                           stdout=out.decode(errors="replace").strip()[:900],
                           stderr=err.decode(errors="replace").strip()[:900])
            say(f"nca machine leave ended: exit {proc.returncode} after {command['took']} s; load {load()}")

        thread = threading.Thread(target=finish_cli, daemon=True)
        say(f"COMMAND nca machine leave in {R.ctr(TARGET)}; load {load_at_command}")
    else:
        def drain():
            raised = message = None
            try:
                SDK[choices["command_via"]].machines.drain(ids[TARGET])
            except Exception as exc:  # noqa: BLE001
                raised, message = type(exc).__name__, str(exc)
            command.update(raised=raised, message=message, took=round(time.time() - t0, 3), load_end=load())
            say(f"machines.drain ended: {raised or 'returned'} after {command['took']} s: {message}; load {load()}")

        thread = threading.Thread(target=drain, daemon=True)
        say(f"COMMAND machines.drain(m3) via {choices['command_via']}; load {load_at_command}")
    thread.start()

    # ── observe ──
    samples, container_samples, done_at, n, last_line = [], [], None, 0, None
    while time.time() - t0 < OBSERVE_S:
        t = time.time()
        row = {"t": t, "load": load()}
        try:
            now = {name_of(m): m for m in get("/v3/machines", via)["items"]}
            row["target"] = now[TARGET]["state"] if TARGET in now else None
            r = get(f"/v3/runs/{run.id}", via)
            row["run"] = [r["state"], r["attempt"], [[a["attempt"], a["state"]] for a in r["attempts"]]]
            st, body = raw_call("GET", f"/v3/machines/{ids[TARGET]}/pods", via)
            row["target_pods"] = len(body["items"]) if st == 200 else (0 if st == 404 else None)
            if mode == "drain":
                st, body = raw_call("GET", f"/v3/machines/{ids[TARGET]}/drain", via)
                row["drain"] = body.get("state") if st == 200 else st
            if n % 5 == 0:
                container_samples.append({"t": t, "containers": {m: containers(m) for m in NAMES}})
        except Exception as exc:  # noqa: BLE001
            row["error"] = repr(exc)[:200]
        if "error" not in row:
            samples.append(row)
            line = json.dumps([row["target"], row["run"], row["target_pods"], row.get("drain")])
            if line != last_line:
                say(f"+{t - t0:7.1f} s m3 {row['target']} run {row['run']} pods on m3 {row['target_pods']} "
                    f"drain {row.get('drain')} load {row['load']}")
                last_line = line
            gone = row["target"] is None if mode == "leave" else (row["target_pods"] == 0 and row.get("drain") != "running")
            if done_at is None and gone and row["run"][:2] == ["running", 2] and command:
                done_at = t
        else:
            say(f"+{t - t0:7.1f} s sample error {row['error']}")
        if done_at is not None and t - done_at >= 30:
            break
        n += 1
        time.sleep(max(0.0, 1.0 - (time.time() - t)))

    observed_s = round(time.time() - t0, 1)
    say(f"observed {observed_s} s; load {load()}")
    listing = {name_of(m): m for m in get("/v3/machines", via)["items"]}
    drain_read = None
    if mode == "drain":
        drain_read = get(f"/v3/machines/{ids[TARGET]}/drain", via)
    final = {"run": get(f"/v3/runs/{run.id}", via), "containers": {m: containers(m) for m in NAMES},
             "target_state": listing.get(TARGET, {}).get("state"), "drain": drain_read,
             "machines": {n_: m["state"] for n_, m in listing.items()}}
    if not command:
        command.update(still_running_after_s=observed_s, load_end=load())
        say(f"the command had not ended {observed_s} s after it was sent")
    events = [e for e in events_after(cursor, via)]
    time.sleep(2)
    for p in procs:
        p.kill()
    raw = {"seed": SEED, "mode": mode, "choices": choices, "ids": ids, "run_id": run.id, "job_id": job_id, "t0": t0,
           "load_at_command": load_at_command, "load_end": load(), "precondition": precondition, "command": dict(command),
           "samples": samples, "container_samples": container_samples, "final": final, "events": events,
           "retries": RETRIES, "observed_s": observed_s}
    json.dump(raw, open(os.path.join(OUT, "raw.json"), "w"))
    return judge(raw)


try:
    sys.exit(main())
except SystemExit:
    raise
except Exception:  # noqa: BLE001
    say(f"the run could not be made: {traceback.format_exc()[-1500:]}")
    sys.exit(2)
