#!/usr/bin/env python3
"""COR-206, sentence (5): 50 seeds x 20 deploys on the 3-controller cluster. Usage: sim.py OUT_DIR [SEEDS DEPLOYS]

SEEDS is "1-50" by default (a single number for a shake-out), DEPLOYS 20. The expectations (P5.1 to P5.4) are in
``expectations.md``. Every seed writes its choices to ``deploys.jsonl``, so a seed can be run again."""

from __future__ import annotations

import concurrent.futures
import gzip
import json
import random
import subprocess
import sys
import threading
import time

from lib import (CONTAINER, FIXTURE, MACHINES, PRIVATE, check, cluster, containers, finish, get, live, nca, password, say, sleeper,
                 split_list, uptime, web)

OUT = sys.argv[1]
SEEDS = sys.argv[2] if len(sys.argv) > 2 else "1-50"
DEPLOYS = int(sys.argv[3]) if len(sys.argv) > 3 else 20
LANES = 8
KW = dict(reserved_cpu=0.01, reserved_memory="16Mi", stop_timeout="1s")
ROWS = open(f"{OUT}/deploys.jsonl", "w")
ROW_LOCK = threading.Lock()
TEARDOWN: dict[str, int] = {}
CHANGES: dict[str, int] = {}


def names(seed):
    p = f"s{seed:03d}"
    return dict(apps=[f"{p}a{i}" for i in range(6)], job=f"{p}job", hook=f"{p}hook", sec=f"{p}-sec", reg=f"{p}-reg")


def declare(n, i, version):
    app = n["apps"][i]
    if i == 0:
        return nca.App(app, image=f"{FIXTURE}/c206:v{version}", port=8080, command=web(app), **KW)
    if i == 5:
        login = nca.Login(username="c206user", password=nca.Secret(n["reg"]))
        return nca.App(app, image=nca.PrivateImage(f"{PRIVATE}:v{version}", credentials=login), port=None, command=sleeper(), **KW)
    extra = {"connects_to": [n["apps"][0]]} if i == 1 else {"env": {"TOKEN": nca.Secret(n["sec"])}} if i == 2 else {}
    return nca.App(app, image=f"{FIXTURE}/c206:v{version}", port=None, command=sleeper(), **extra, **KW)


def read(path, machine):
    status, body = get(path, machine)
    assert status == 200, (path, status, body[:200])
    return body


def snapshot(n, machine, skip=()):
    """Raw bytes of every resource of the seed except the apps in ``skip``: list entries and reads by id."""
    S = {}
    apps, _ = split_list(read("/v3/apps?limit=1000", machine))
    for a in n["apps"]:
        if a not in skip:
            S[f"apps/entry/{a}"] = apps.get(a)
            S[f"apps/get/{a}"] = read(f"/v3/apps/{a}", machine) if a in apps else None
    jobs, _ = split_list(read("/v3/jobs?limit=1000", machine))
    S["jobs/entry"], S["jobs/get"] = jobs.get(n["job"]), read(f"/v3/jobs/{n['job']}", machine)
    hooks, _ = split_list(read("/v3/webhooks?limit=1000", machine))
    S["webhooks/entry"], S["webhooks/get"] = hooks.get(n["hook"]), read(f"/v3/webhooks/{n['hook']}", machine)
    secrets, _ = split_list(read("/v3/secrets?limit=1000", machine))
    for s in (n["sec"], n["reg"]):
        S[f"secrets/entry/{s}"] = secrets.get(s)
    S["connection"] = read(f"/v3/apps/{n['apps'][0]}/sources", machine)
    return S


def pods(c, apps):
    """For each app: the pod ids the API lists and the ids of the running containers Docker reports."""
    docker = containers()
    return {a: (sorted(p.id for p in c.apps.pods(a)), sorted(i for i, v in docker.get(a, {}).items() if v[2] == "running")) for a in apps}


def one_container(apps, limit=60):
    """Wait until each of ``apps`` has exactly one container, running (the rollout has retired the old one)."""
    t0 = time.monotonic()
    while True:
        docker = containers()
        states = {a: sorted(v[2] for v in docker.get(a, {}).values()) for a in apps}
        if all(s == ["running"] for s in states.values()):
            return True, states
        if time.monotonic() - t0 > limit:
            return False, states
        time.sleep(1)


def run_seed(seed):
    n = names(seed)
    rng = random.Random(seed)
    clients = {m: cluster(m) for m in MACHINES}
    c = clients["m1"]
    t_start = time.time()
    c.secrets.set(n["sec"], "placeholder-value-of-the-check")
    c.secrets.set(n["reg"], password())
    version = [0] * 6
    job = nca.Job(n["job"], schedule="0 3 29 2 *", image=f"{FIXTURE}/busybox:stable", command=["true"], **KW)
    hook = nca.Webhook(n["hook"], url="https://hooks.example.test/c206", events=["machine.lost"], secret=nca.Secret(n["sec"]))
    c.deploy(*[declare(n, i, 0) for i in range(6)], job, hook).wait_ready(timeout="5m")
    ok, states = one_container(n["apps"])
    check(f"seed {seed}: the 6 apps start", ok, states, quiet=True)
    for a in n["apps"]:
        CHANGES[a] = 0
    failed = 0
    for step in range(DEPLOYS):
        chosen = rng.sample(range(6), rng.randint(1, 3))
        changed = [i for i in chosen if rng.random() < 0.5]
        machine = rng.choice(MACHINES)
        passed = [n["apps"][i] for i in chosen]
        rest = [a for a in n["apps"] if a not in passed]
        before_s = snapshot(n, machine, skip=passed)
        before_p = pods(clients[machine], rest)
        for i in changed:
            version[i] ^= 1
            CHANGES[n["apps"][i]] += 1
        row = dict(seed=seed, step=step, via=machine, passed=passed, changed=[n["apps"][i] for i in changed])
        t0 = time.monotonic()
        error = None
        try:
            dep = clients[machine].deploy(*[declare(n, i, version[i]) for i in chosen])
            row["action"], row["revision"] = str(dep.action), dep.revision
            dep.wait_ready(timeout="180s")
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {str(e)[:300]}"
        row["seconds"], row["error"] = round(time.monotonic() - t0, 2), error
        ok, states = one_container([n["apps"][i] for i in changed]) if not error else (False, {})
        good1 = check(f"seed {seed} step {step} P5.1: the deploy returns and is ready", not error and ok, error or states, quiet=True)
        after_s = snapshot(n, machine, skip=passed)
        after_p = pods(clients[machine], rest)
        missing = [k for k, v in after_s.items() if v is None]
        differ = [k for k in before_s if before_s[k] != after_s.get(k)]
        good2 = check(f"seed {seed} step {step} P5.2: every resource not passed is listed with the same bytes", not differ and not missing,
                      dict(differ=differ, missing=missing), quiet=True)
        moved = {a: (before_p[a], after_p[a]) for a in rest if before_p[a] != after_p[a] or len(after_p[a][1]) != 1 or len(after_p[a][0]) != 1}
        good3 = check(f"seed {seed} step {step} P5.3: every pod not passed keeps its container", not moved, moved, quiet=True)
        row.update(resources_compared=len(before_s), pods_compared=len(rest), p51=good1, p52=good2, p53=good3)
        failed += not (good1 and good2 and good3)
        with ROW_LOCK:
            ROWS.write(json.dumps(row) + "\n")
            ROWS.flush()
    time.sleep(3)
    TEARDOWN[f"s{seed:03d}"] = time.time_ns()
    errors = []
    for fn, what in [(c.jobs.remove, n["job"]), (c.webhooks.remove, n["hook"]), (c.apps.remove, n["apps"][1])] \
            + [(c.apps.remove, a) for a in n["apps"] if a != n["apps"][1]] + [(c.secrets.remove, n["sec"]), (c.secrets.remove, n["reg"])]:
        try:
            fn(what)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{what}: {type(e).__name__}: {str(e)[:120]}")
    say("SEED", seed=seed, deploys=DEPLOYS, deploys_with_a_failed_check=failed, image_changes=sum(CHANGES[a] for a in n["apps"]),
        seconds=round(time.time() - t_start, 1), teardown_errors=errors, load=uptime().split("load average:")[1].strip())


def main():
    lo, _, hi = SEEDS.partition("-")
    seeds = list(range(int(lo), int(hi or lo) + 1))
    say("START", uptime=uptime(), seeds=SEEDS, deploys_per_seed=DEPLOYS, lanes=LANES, sdk=nca.__version__,
        binary=live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0], version=live.mx("m1", "nca", "--version").strip(),
        docker=live.mx("m1", "docker", "version", "--format", "{{.Server.Version}}").strip())
    c = cluster()
    st = c.status()
    check("setup: 3 active machines, 3 voters", len(c.machines.list()) == 3 and len(st.voter_ids) == 3, st.voter_ids)
    say("CLUSTER", leader=st.leader_id, voters=st.voter_ids)
    streams = []
    for m in MACHINES:
        f = open(f"{OUT}/docker-events-{m}.txt", "w")
        streams.append((subprocess.Popen(
            ["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container", "--filter", "event=create",
             "--filter", "event=start", "--filter", "event=die", "--filter", "event=destroy",
             "--format", "{{.TimeNano}} {{.Action}} {{.Actor.ID}} {{.Actor.Attributes.name}}"], stdout=f, stderr=subprocess.STDOUT), f))
    time.sleep(2)
    with concurrent.futures.ThreadPoolExecutor(LANES) as pool:
        futures = {pool.submit(run_seed, s): s for s in seeds}
        for fut in concurrent.futures.as_completed(futures):
            try:
                fut.result()
            except Exception as e:  # noqa: BLE001
                check(f"seed {futures[fut]}: the seed runs to its end", False, f"{type(e).__name__}: {str(e)[:400]}")
    time.sleep(5)
    for proc, f in streams:
        proc.terminate()
        f.close()
    ROWS.close()

    # ---- P5.4: the containers Docker created and stopped, against the image changes of each app
    counts: dict[str, dict[str, set]] = {}
    total = 0
    for m in MACHINES:
        with open(f"{OUT}/docker-events-{m}.txt") as f:
            for line in f:
                part = line.split()
                if len(part) != 4:
                    continue
                found = CONTAINER.match(part[3])
                if not found or found.group(1)[:4] not in TEARDOWN or int(part[0]) >= TEARDOWN[found.group(1)[:4]]:
                    continue
                total += 1
                counts.setdefault(found.group(1), {}).setdefault(part[1], set()).add(part[2])
    wrong = {}
    for app, changes in sorted(CHANGES.items()):
        got = counts.get(app, {})
        seen = [len(got.get(k, ())) for k in ("create", "start", "die")]
        if seen != [1 + changes, 1 + changes, changes]:
            wrong[app] = dict(image_changes=changes, create_start_die=seen)
    check("P5.4: per app, containers created and started = 1 + image changes and containers exited = image changes",
          not wrong and len(CHANGES) == 6 * len(seeds), dict(apps=len(CHANGES), wrong=dict(list(wrong.items())[:10])))
    for m in MACHINES:
        path = f"{OUT}/docker-events-{m}.txt"
        with open(path, "rb") as src, gzip.open(path + ".gz", "wb") as dst:
            dst.write(src.read())
        subprocess.run(["rm", path], check=True)
    rows = [json.loads(x) for x in open(f"{OUT}/deploys.jsonl")]
    say("TOTAL", seeds=len(seeds), deploys=len(rows), deploys_that_changed=sum(1 for r in rows if r["changed"]),
        deploys_that_changed_nothing=sum(1 for r in rows if not r["changed"]),
        deploy_errors=sum(1 for r in rows if r["error"]), resources_compared=sum(r["resources_compared"] for r in rows),
        pod_checks=sum(r["pods_compared"] for r in rows), image_changes=sum(CHANGES.values()), container_events=total,
        p51_failed=sum(1 for r in rows if not r["p51"]), p52_failed=sum(1 for r in rows if not r["p52"]),
        p53_failed=sum(1 for r in rows if not r["p53"]))
    check(f"{len(seeds)} seeds x {DEPLOYS} deploys were run", len(rows) == len(seeds) * DEPLOYS, len(rows))
    finish()


if __name__ == "__main__":
    main()
