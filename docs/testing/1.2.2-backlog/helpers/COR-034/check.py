#!/usr/bin/env python3
"""COR-034 on a live cluster of three machines (m1, m2, m3, all controllers): two apps in one deploy.

Runs on the WSL host against a cluster made by ``setup.sh``. ``check.py OUT_DIR [--smoke]``. Environment: LIVE_PREFIX,
LIVE_SUBNET_PREFIX, PYTHONPATH=<clone>/sdk/python/src. The admin key is read from ``$LIVE_WORK/api_key`` and never printed.

Part A (the record's "simulated cluster: 3 nodes, 50 seeds", run on the live cluster as briefs/INPROCESS.md decides).
  Seeds 1..50, one after the other. Seed S, with ``random.Random(S)``, chooses: the controller that gets the deploy, the
  controller the observer reads from, the order of the two apps in the call, a pause of 0 to 1 s before the call, and the
  pause between two observer reads (0.3 to 0.5 s). One ``cluster.deploy(web, worker)`` call: ``web`` scale 2 (a busybox
  httpd on port 8080), ``worker`` scale 3 (portless busybox loop), images from the fixture registry. The deploying client is
  closed the moment the call returns; the observer is another ``Cluster`` object that only reads. Judged per seed:
  cluster revision +1 and one history entry per app; within 30 s of the start of the call 2 + 3 pods exist and all are
  ``ready``; every pod has a machine, a generation and a digest-pinned image; on each machine ``docker ps -a`` lists
  exactly the containers (label ``nca.alloc`` = ``<app>/main/<slot>``) the pods are assigned to there, each running; 5 s
  later the same pods, the same containers, no restart; in every sample of the sampler no label has two containers.
  Then both apps are removed (not judged) and the next seed starts when no container of them is left.

Part B (live, public images, no registry login). ``web`` = ``nginx:alpine`` scale 2 on port 80, ``worker`` =
  ``alpine:3.20`` scale 3, portless; docker.io, anonymous. ``deploy_client.py`` is its own process: it makes the one call
  and exits. Then: within 120 s of the call all 5 pods ready; on each machine ``docker ps -a`` lists exactly the pods'
  containers; ``nca app pods`` (CLI, JSON and text) shows each pod with machine, generation and a digest-pinned image; no
  pod pending, failed or unknown 10 s after.

Writes OUT_DIR/results.json, OUT_DIR/check.log, OUT_DIR/raw/*. Exit status 1 when a required check fails.
"""
import argparse
import concurrent.futures
import gzip
import json
import os
import random
import re
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402
import restore_lib as R  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--smoke", action="store_true", help="2 seeds; part B with the fixture's busybox instead of the public images")
ap.add_argument("--part", default="AB", help="A, B or AB")
ap.add_argument("--rejudge", metavar="DIR", help="judge the seeds of an earlier run again from DIR/results.json and DIR/raw (no cluster is touched)")
ARGS = ap.parse_args()
OUT = ARGS.out
os.makedirs(os.path.join(OUT, "raw"), exist_ok=True)

MACH = ["m1", "m2", "m3"]
REG = f"{live.SUBNET}.29:5000"
IMG_LOCAL = f"{REG}/live/busybox:stable"
IMG_WEB_PUBLIC, IMG_WORKER_PUBLIC = "nginx:alpine", "alpine:3.20"
SEEDS = list(range(1, 3)) if ARGS.smoke else list(range(1, 51))
SEED_BOUND = 30.0
LIVE_BOUND = 120.0
LOAD_LIMIT = 8.0
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
WEB_SH = 'p=; trap \'kill $p 2>/dev/null; exit 0\' TERM; httpd -f -p 8080 -h /tmp & p=$!; wait $p'
RESULTS = {"meta": {}, "checks": [], "timeline": [], "seeds": [], "partB": {}}
T0 = time.monotonic()
LOGF = open(os.path.join(OUT, "check.log"), "a", buffering=1)


def loadavg():
    return float(open("/proc/loadavg").read().split()[0])


def say(text):
    line = f"[{time.monotonic() - T0:8.1f}s load {loadavg():5.2f}] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")


def jdefault(v):
    return str(v)


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=jdefault)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    line = "CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=jdefault)
    print(line, flush=True)
    LOGF.write(line + "\n")


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), "load": loadavg(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=jdefault)[:500]}")


def uptime_line():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def wait_for_quiet(label):
    """briefs/QUIET.md: wait until the 1-minute load average is below 8, every 30 s for up to 30 minutes."""
    t = time.monotonic()
    if ARGS.smoke:  # a rehearsal of the harness counts nothing and does not wait
        return loadavg() < LOAD_LIMIT
    while loadavg() >= LOAD_LIMIT and time.monotonic() - t < 1800:
        say(f"waiting for load < {LOAD_LIMIT} before {label}")
        time.sleep(30)
    waited = time.monotonic() - t
    ok = loadavg() < LOAD_LIMIT
    note("quiet wait", before=label, waited_s=round(waited), load_now=loadavg(), below_limit=ok)
    return ok


KEY = live.api_key()
CLIENTS = {}


def client(m, tag=""):
    k = (threading.get_ident(), m, tag)
    if k not in CLIENTS:
        CLIENTS[k] = Cluster(f"https://{live.ip_of(m)}:7400", api_key=KEY, timeout="10s")
    return CLIENTS[k]


def parallel(fn, items):
    with concurrent.futures.ThreadPoolExecutor(len(items)) as ex:
        return dict(zip(items, ex.map(fn, items)))


# ---------------------------------------------------------------------------------------------- the machines' Docker

LIST_SH = r'''
docker ps -a -q --no-trunc | while read id; do
  docker inspect --format 'C|{{.Id}}|{{index .Config.Labels "nca.alloc"}}|{{.State.Status}}|{{.RestartCount}}|{{.Image}}|{{.Name}}|{{.Config.Image}}' "$id"
done
docker images --digests --no-trunc --format 'I|{{.ID}}|{{.Repository}}|{{.Tag}}|{{.Digest}}'
'''


def list_machine(m):
    out = live.mx(m, "sh", "-c", LIST_SH)
    cons, imgs = [], {}
    for line in out.splitlines():
        p = line.split("|")
        if p[0] == "C" and len(p) >= 8:
            alloc = "" if p[2] == "<no value>" else p[2]
            cons.append({"id": p[1], "alloc": alloc, "state": p[3], "restarts": int(p[4]), "image_id": p[5], "name": p[6], "config_image": "|".join(p[7:])})
        elif p[0] == "I" and len(p) >= 5:
            imgs.setdefault(p[1], []).append({"repo": p[2], "tag": p[3], "digest": p[4]})
    return {"containers": cons, "images": imgs}


def list_all():
    return parallel(list_machine, MACH)


def host_of(machine_id):
    return "m" + str(int(machine_id))


def pod_label(p):
    return f"{p.app_id}/main/{p.slot}"


def digest_of(image):
    m = re.search(r"@(sha256:[0-9a-f]{64})$", image or "")
    return m.group(1) if m else None


def compare(pods, listing, apps):
    """Pods of ``apps`` against the containers of the machines. Returns a dict of facts."""
    want = {m: sorted(pod_label(p) for p in pods if p.machine_id and host_of(p.machine_id) == m) for m in MACH}
    unplaced = [p.id for p in pods if not p.machine_id]
    have, other, notrun, digests, dup = {}, {}, [], {}, []
    for m in MACH:
        mine = [c for c in listing[m]["containers"] if c["alloc"] and c["alloc"].split("/")[0] in apps]
        have[m] = sorted(c["alloc"] for c in mine)
        other[m] = sorted(c["name"] + " " + c["config_image"][:60] for c in listing[m]["containers"] if not c["alloc"])
        notrun += [(m, c["alloc"], c["state"]) for c in mine if c["state"] != "running"]
        for lab in set(have[m]):
            if have[m].count(lab) > 1:
                dup.append((m, lab))
        for p in pods:
            if p.machine_id and host_of(p.machine_id) == m:
                cs = [c for c in mine if c["alloc"] == pod_label(p)]
                if len(cs) == 1:
                    c = cs[0]
                    d = digest_of(p.image)
                    repo = [x["digest"] for x in listing[m]["images"].get(c["image_id"], [])]
                    digests[pod_label(p)] = {"pod_image": p.image, "container_config_image": c["config_image"],
                                            "config_image_equals_pod_image": c["config_image"] == p.image,
                                            "digest_in_repo_digests": bool(d and any(d.split(":")[1] in r for r in repo)),
                                            "repo_digests": repo}
    return {"want": want, "have": have, "equal": want == have and not unplaced, "unplaced": unplaced, "not_running": notrun,
            "duplicates": dup, "other_containers": other, "digests": digests}


SAMPLER = open(os.path.join(HERE, "sampler.sh")).read()


def start_samplers():
    for m in MACH:
        live.mx(m, "sh", "-c", "cat > /tmp/c34-sampler.sh; : > /tmp/c34-ps.log", input=SAMPLER)
        subprocess.run(["docker", "exec", "-d", live.container(m), "sh", "/tmp/c34-sampler.sh"], check=True)
    time.sleep(2)


def stop_samplers():
    out = {}
    for m in MACH:
        live.mx(m, "sh", "-c", "kill $(cat /tmp/c34-ev.pid) $(cat /tmp/c34.pid) 2>/dev/null; sleep 1; true", check=False)
        out[m] = (live.mx(m, "cat", "/tmp/c34-ps.log"), live.mx(m, "cat", "/tmp/c34-events.log"))
    return out


def parse_ps(text):
    blocks, rows = [], {}
    for line in text.splitlines():
        parts = line.split(" ", 3)
        if len(parts) < 3:
            continue
        t = parts[0]
        if parts[1] == "END":
            try:
                blocks.append((float(t), float(parts[2]), rows.pop(t, [])))
            except ValueError:
                pass
            continue
        alloc = parts[3].strip() if len(parts) > 3 else ""
        rows.setdefault(t, []).append((parts[1], parts[2], alloc))
    return sorted(blocks)


def parse_events(text):
    out = []
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("Type") != "container":
            continue
        a = e.get("Actor", {}).get("Attributes", {})
        alloc = a.get("nca.alloc", "")
        if alloc:
            out.append({"t": e["timeNano"] / 1e9, "action": e.get("Action", "").split(":")[0], "alloc": alloc, "exit": a.get("exitCode"), "signal": a.get("signal")})
    return out


# ---------------------------------------------------------------------------------------------- part A

def seed_specs(seed):
    web = dict(image=IMG_LOCAL, port=8080, command=["sh", "-c", WEB_SH], reserved_cpu=0.1, reserved_memory="32Mi", scale=2)
    worker = dict(image=IMG_LOCAL, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=3)
    return f"c34s{seed:02d}-web", web, f"c34s{seed:02d}-wk", worker


def all_ready(pods, want):
    return all(len(pods[a]) == n and all(p.state == "ready" and p.ready for p in pods[a]) for a, n in want.items())


def read_pods(cl, want):
    return {a: cl.apps.pods(a) for a in want}


def run_seed(seed):
    rng = random.Random(seed)
    ctl_deploy, ctl_obs = rng.choice(MACH), rng.choice(MACH)
    order = rng.choice(["web,worker", "worker,web"])
    pre = round(rng.uniform(0, 1.0), 3)
    poll_pause = round(rng.uniform(0.3, 0.5), 3)
    web_id, web, wk_id, wk = seed_specs(seed)
    want = {web_id: 2, wk_id: 3}
    row = {"seed": seed, "deploy_via": ctl_deploy, "observer_via": ctl_obs, "order": order, "pause_before": pre, "poll_pause": poll_pause,
           "apps": [web_id, wk_id]}
    obs = client(ctl_obs, "obs")
    rev0 = obs.status().revision
    time.sleep(pre)
    decl = {web_id: App(web_id, **web), wk_id: App(wk_id, **wk)}
    first = [web_id, wk_id] if order == "web,worker" else [wk_id, web_id]
    row["load_at_call"] = loadavg()
    dep = Cluster(f"https://{live.ip_of(ctl_deploy)}:7400", api_key=KEY, timeout="10s")
    t_call, w_call = time.monotonic(), time.time()
    try:
        d = dep.deploy(decl[first[0]], decl[first[1]])
    except Exception as e:  # noqa: BLE001
        row.update(error=f"deploy: {type(e).__name__}: {str(e)[:200]}")
        dep.close()
        return row
    t_ret = time.monotonic()
    dep.close()  # the deploying client goes at once
    row.update(deployment=d.id, revision_after_call=d.revision, action=d.action, call_s=round(t_ret - t_call, 3), t_call_wall=w_call)
    polls, ready_at, errors, bad_states = [], None, 0, set()
    pods = None
    while True:
        now = time.monotonic()
        if now - t_call > SEED_BOUND:
            break
        try:
            pods = read_pods(obs, want)
        except Exception as e:  # noqa: BLE001
            errors += 1
            pods = None
            polls.append([round(time.monotonic() - t_call, 2), "error", type(e).__name__])
            time.sleep(poll_pause)
            continue
        t_seen = time.monotonic() - t_call
        states = {a: sorted(p.state + ("+" if p.ready else "-") for p in pods[a]) for a in want}
        for a in want:
            for p in pods[a]:
                if p.state in ("failed", "unknown"):
                    bad_states.add(p.state)
        polls.append([round(t_seen, 2), states[web_id], states[wk_id]])
        if all_ready(pods, want):
            ready_at = t_seen
            break
        time.sleep(poll_pause)
    row.update(polls=polls, poll_errors=errors, failed_or_unknown_seen=sorted(bad_states), ready_s=None if ready_at is None else round(ready_at, 2),
               load_at_ready=loadavg(), ready_wall=time.time())
    if ready_at is None:
        row["last_pods"] = {a: [(p.id, p.state, p.ready, p.machine_id, p.message) for p in (pods or {}).get(a, [])] for a in want}
        listing = list_all()
        row["docker_at_timeout"] = {m: [(c["alloc"], c["state"]) for c in listing[m]["containers"]] for m in MACH}
        return finish_seed(row, obs, want, rev0, None, None)
    listing = list_all()
    allp = pods[web_id] + pods[wk_id]
    cmp1 = compare(allp, listing, set(want))
    row["pods"] = [{"id": p.id, "app": p.app_id, "slot": p.slot, "machine": host_of(p.machine_id) if p.machine_id else None, "generation": p.generation,
                    "image": p.image, "state": p.state, "ready": p.ready} for p in allp]
    row["compare_at_ready"] = cmp1
    time.sleep(5)  # stability: nothing is left to do, nothing moves
    pods2 = read_pods(obs, want)
    listing2 = list_all()
    allp2 = pods2[web_id] + pods2[wk_id]
    cmp2 = compare(allp2, listing2, set(want))
    row["compare_after_5s"] = cmp2
    row["pods_after_5s"] = [(p.id, p.state, p.ready, p.machine_id, p.generation, p.image) for p in allp2]
    row["same_pods_after_5s"] = [(p.id, p.machine_id, p.generation, p.image) for p in allp] == [(p.id, p.machine_id, p.generation, p.image) for p in allp2]
    row["containers_same_after_5s"] = sorted((c["id"], m, c["restarts"]) for m in MACH for c in listing[m]["containers"] if c["alloc"]) == \
        sorted((c["id"], m, c["restarts"]) for m in MACH for c in listing2[m]["containers"] if c["alloc"])
    row["all_ready_after_5s"] = all_ready(pods2, want)
    return finish_seed(row, obs, want, rev0, pods2, allp2)


def finish_seed(row, obs, want, rev0, pods, allp):
    try:
        row["revision_before"], row["revision_after"] = rev0, obs.status().revision
        row["history_entries"] = {a: len(obs.apps.history(a)) for a in want}
    except Exception as e:  # noqa: BLE001
        row["history_error"] = f"{type(e).__name__}: {str(e)[:160]}"
    row["t_cleanup_wall"] = time.time()
    t = time.monotonic()
    for a in want:
        try:
            obs.apps.remove(a)
        except Exception as e:  # noqa: BLE001
            row.setdefault("remove_errors", []).append(f"{a}: {type(e).__name__}: {str(e)[:120]}")
    gone = False
    while time.monotonic() - t < 120:
        listing = list_all()
        left = [c["alloc"] for m in MACH for c in listing[m]["containers"] if c["alloc"] and c["alloc"].split("/")[0] in want]
        pods_left = 0
        for a in want:
            try:
                pods_left += len(obs.apps.pods(a))
            except NotFoundError:
                pass
            except Exception:  # noqa: BLE001
                pods_left += 1
        if not left and not pods_left:
            gone = True
            break
        time.sleep(0.7)
    row["cleanup_s"] = round(time.monotonic() - t, 1)
    row["cleanup_done"] = gone
    return row


def part_a(samples_ready):
    rows = []
    for seed in SEEDS:
        row = run_seed(seed)
        rows.append(row)
        RESULTS["seeds"].append(row)
        ok = row.get("ready_s") is not None
        say(f"seed {seed:2d}: via {row['deploy_via']} order {row['order']} pause {row['pause_before']:.2f}: "
            f"{'ready in %.2f s' % row['ready_s'] if ok else 'NOT ready in %.0f s' % SEED_BOUND} (load {row.get('load_at_call')} -> {row.get('load_at_ready')}); "
            f"cleanup {row.get('cleanup_s')} s")
        if not row.get("cleanup_done", False):
            note("cleanup incomplete", seed=seed)
        save()
    return rows


def judge_seed(row, ps_by_machine, ev_all):
    """The checks of one seed, from its row and the samplers' data."""
    s = row["seed"]
    pre = f"seed {s:2d}: "
    check(pre + "the deploy call returned", "error" not in row and "deployment" in row, error=row.get("error"))
    if "error" in row:
        return
    check(pre + "one revision committed (cluster revision +1, one history entry per app)",
          row.get("revision_after") == row.get("revision_before", -9) + 1 and all(v == 1 for v in row.get("history_entries", {}).values()) and len(row.get("history_entries", {})) == 2,
          before=row.get("revision_before"), after=row.get("revision_after"), history=row.get("history_entries"))
    check(pre + f"all 5 pods ready within {SEED_BOUND:.0f} s of the call", row.get("ready_s") is not None, ready_s=row.get("ready_s"),
          load_at_call=row.get("load_at_call"), load_at_ready=row.get("load_at_ready"))
    if row.get("ready_s") is None:
        return
    pods = row["pods"]
    check(pre + "2 web and 3 worker pods, each with a machine, a generation and a digest-pinned image",
          len(pods) == 5 and sum(p["app"].endswith("web") for p in pods) == 2 and sum(p["app"].endswith("wk") for p in pods) == 3
          and all(p["machine"] in MACH and isinstance(p["generation"], int) and p["generation"] >= 1 and digest_of(p["image"]) for p in pods)
          and sorted((p["app"], p["slot"]) for p in pods) == sorted([(a, i) for a, n in ((row["apps"][0], 2), (row["apps"][1], 3)) for i in range(n)]),
          machines=sorted(str(p["machine"]) for p in pods), generations=sorted({p["generation"] for p in pods}))
    c1, c2 = row["compare_at_ready"], row["compare_after_5s"]
    check(pre + "on each machine docker lists exactly the containers the pods are assigned to, each running, one per pod (at ready)",
          c1["equal"] and not c1["not_running"] and not c1["duplicates"], want=c1["want"], have=c1["have"], not_running=c1["not_running"])
    check(pre + "each container runs the pod's digest-pinned image",
          len(c1["digests"]) == 5 and all(v["config_image_equals_pod_image"] and v["digest_in_repo_digests"] for v in c1["digests"].values()), digests=c1["digests"])
    check(pre + "5 s later: same pods, same containers, none restarted, all still ready, listing still exact",
          row["same_pods_after_5s"] and row["containers_same_after_5s"] and row["all_ready_after_5s"] and c2["equal"] and not c2["not_running"] and not c2["duplicates"])
    check(pre + "no pod failed or unknown at any read, none pending at the end",
          not row["failed_or_unknown_seen"] and all(p[1] == "ready" and p[2] for p in row["pods_after_5s"]), seen=row["failed_or_unknown_seen"])
    # samplers: from the call to the removal, no label with two containers on a machine, no label on two machines
    lo, hi = row["t_call_wall"], row["t_cleanup_wall"]
    apps = set(row["apps"])
    per_label_max, label_machines = {}, {}
    n_samples = 0
    for m in MACH:
        for (t0, t1, rows) in ps_by_machine[m]:
            if t1 < lo or t0 > hi:
                continue
            n_samples += 1
            cnt = {}
            for cid, state, alloc in rows:
                if alloc and alloc.split("/")[0] in apps:
                    cnt[alloc] = cnt.get(alloc, 0) + 1
                    label_machines.setdefault(alloc, set()).add(m)
            for k, v in cnt.items():
                per_label_max[k] = max(per_label_max.get(k, 0), v)
    evs = [e for e in ev_all if e["alloc"].split("/")[0] in apps]
    creates = [e for e in evs if e["action"] == "create"]
    early_stops = [e for e in evs if e["action"] in ("die", "kill", "oom", "stop") and e["t"] < hi]
    check(pre + "sampler: no pod ever had two containers or a second machine; docker created exactly 5 containers and stopped none before the removal",
          per_label_max and max(per_label_max.values()) == 1 and all(len(v) == 1 for v in label_machines.values()) and len(per_label_max) == 5
          and len(creates) == 5 and not early_stops,
          samples=n_samples, labels=len(per_label_max), creates=len(creates), early_stops=[(e["action"], e["alloc"]) for e in early_stops])


# ---------------------------------------------------------------------------------------------- part B

def part_b():
    B = RESULTS["partB"]
    if ARGS.smoke:
        web = dict(image=IMG_LOCAL, port=8080, command=["sh", "-c", WEB_SH], reserved_cpu=0.1, reserved_memory="32Mi", scale=2)
        worker = dict(image=IMG_LOCAL, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=3)
    else:
        web = dict(image=IMG_WEB_PUBLIC, port=80, reserved_cpu=0.1, reserved_memory="64Mi", scale=2)
        worker = dict(image=IMG_WORKER_PUBLIC, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi", scale=3)
    B["declarations"] = {"web": web, "worker": worker}
    want = {"web": 2, "worker": 3}
    quiet = wait_for_quiet("part B")
    B["quiet"] = quiet
    B["uptime_start"] = uptime_line()
    api = R.Api(R.ip("m2"), KEY)
    st = client("m2", "b").status()
    B["leader"] = st.leader_id
    B["voters"] = st.voter_ids
    B["revision_before"] = st.revision
    B["machines"] = [{"id": m["id"], "state": m["state"], "role": m.get("role")} for m in api.items("/v3/machines")]
    check("B: the cluster is healthy before the deploy: 3 active machines, 3 voters, quorum", len(B["machines"]) == 3 and all(m["state"] == "active" for m in B["machines"])
          and len(st.voter_ids) == 3 and st.quorum_available, leader=st.leader_id, machines=B["machines"])
    # no registry login anywhere: no secrets in the cluster, no docker credentials on the machines, plain image strings
    secrets = api.get("/v3/secrets")
    auth_counts = {m: live.mx(m, "sh", "-c", "for f in /root/.docker/config.json /etc/docker/config.json; do [ -f $f ] && grep -c '\"auth\"' $f; done; true", check=False).split() for m in MACH}
    pre = list_all()
    B["images_before"] = {m: sorted({f"{x['repo']}:{x['tag']}" for v in pre[m]["images"].values() for x in v}) for m in MACH}
    B["containers_before"] = {m: [(c["alloc"], c["name"]) for c in pre[m]["containers"]] for m in MACH}
    check("B: no registry login: the declarations carry plain image strings, the cluster holds no secret, the machines' Docker holds no credential",
          all(isinstance(d["image"], str) for d in (web, worker)) and not secrets.get("items") and all(all(x == "0" for x in v) for v in auth_counts.values()),
          secrets=len(secrets.get("items", [])), docker_auth_entries=auth_counts)
    if not ARGS.smoke:
        cold = all(not any(r.startswith(("nginx", "alpine")) or "/nginx:" in r or "/alpine:" in r for r in B["images_before"][m]) for m in MACH)
        check("B: before the deploy no machine holds the images (a real pull)", cold, images_before=B["images_before"])
    env = dict(os.environ, NCA_ENDPOINT=f"https://{R.ip('m2')}:7400", NCA_API_KEY=KEY)
    note("part B: deploy client starts", via="m2", leader=st.leader_id, images=[web["image"], worker["image"]])
    t_spawn = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "deploy_client.py"), json.dumps({"web": web, "worker": worker})], capture_output=True,
                       text=True, env=env, timeout=120)
    t_exit = time.time()
    try:
        dc = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        dc = {}
    B["deploy_client"] = {"exit": r.returncode, "stdout": r.stdout.strip()[-400:], "stderr": r.stderr.strip()[-400:], "t_exit": t_exit, **dc, "t_spawn": t_spawn}
    check("B: the deploy call returned and the client process exited", r.returncode == 0 and "deployment" in dc, call_s=round(dc.get("t_return", 0) - dc.get("t_call", 0), 3),
          exit_after_return_s=round(t_exit - dc.get("t_return", t_exit), 3), stderr=r.stderr.strip()[-200:])
    if "deployment" not in dc:
        return
    t_call = dc["t_call"]
    B["load_at_call"] = loadavg()
    obs = client("m1", "b")  # another controller than the deploy went to
    polls, ready_at, bad = [], None, set()
    pods = None
    deadline = t_call + LIVE_BOUND + 30  # observed past the bound only to describe a miss
    while time.time() < deadline:
        try:
            pods = read_pods(obs, {"web": 2, "worker": 3})
        except Exception as e:  # noqa: BLE001
            polls.append([round(time.time() - t_call, 2), "error", type(e).__name__])
            time.sleep(1)
            continue
        ts = time.time() - t_call
        for a in pods:
            for p in pods[a]:
                if p.state in ("failed", "unknown"):
                    bad.add((p.id, p.state, p.message))
        polls.append([round(ts, 2), {a: sorted(p.state + ("+" if p.ready else "-") for p in pods[a]) for a in pods}])
        if all_ready(pods, want):
            ready_at = ts
            break
        time.sleep(1)
    B.update(polls=polls, ready_s=None if ready_at is None else round(ready_at, 2), load_at_ready=loadavg(), failed_or_unknown_seen=sorted(map(str, bad)))
    check(f"B: all 5 pods ready within {LIVE_BOUND:.0f} s of the call", ready_at is not None and ready_at <= LIVE_BOUND, ready_s=B["ready_s"], load_at_call=B["load_at_call"], load_at_ready=B["load_at_ready"])
    if pods is None:
        return
    allp = pods["web"] + pods["worker"]
    B["pods"] = [{"id": p.id, "app": p.app_id, "slot": p.slot, "machine": host_of(p.machine_id) if p.machine_id else None, "generation": p.generation,
                  "image": p.image, "state": p.state, "ready": p.ready, "message": p.message} for p in allp]
    listing = list_all()
    cmp1 = compare(allp, listing, set(want))
    B["compare_at_ready"] = cmp1
    B["containers_at_ready"] = {m: [(c["alloc"], c["name"], c["state"], c["config_image"][:90]) for c in listing[m]["containers"]] for m in MACH}
    all_containers_equal = all(sorted(c["alloc"] for c in listing[m]["containers"]) == cmp1["want"][m] for m in MACH)
    # Reading fixed before the run: the containers `nca app pods` assigns are the workload containers (label nca.alloc). The
    # platform's own proxy and DNS containers (no nca.alloc label) are named and judged apart.
    check("B: on each machine docker lists exactly the containers `nca app pods` assigns to it (workload containers, label nca.alloc), each running, one per pod",
          cmp1["equal"] and not cmp1["not_running"] and not cmp1["duplicates"],
          want=cmp1["want"], have=cmp1["have"], not_running=cmp1["not_running"])
    check("B: every container of a machine without the nca.alloc label is one of the platform's own (nca-caddy, nca-caddy-dns)",
          all(o.split(" ")[0] in ("/nca-caddy", "/nca-caddy-dns") for v in cmp1["other_containers"].values() for o in v), other_containers=cmp1["other_containers"])
    check("B (strict reading): `docker ps -a` of each machine lists nothing but the pods' containers, the platform's own included",
          all_containers_equal, required=False, other_containers=cmp1["other_containers"])
    check("B: each container runs the pod's digest-pinned image (config image equals the pod image; the digest is the image's repo digest)",
          len(cmp1["digests"]) == 5 and all(v["config_image_equals_pod_image"] and v["digest_in_repo_digests"] for v in cmp1["digests"].values()), digests=cmp1["digests"])
    check("B: 2 web and 3 worker pods, each with a machine, a generation and a digest-pinned image",
          len(allp) == 5 and len(pods["web"]) == 2 and len(pods["worker"]) == 3 and all(p["machine"] in MACH and p["generation"] >= 1 and digest_of(p["image"]) for p in B["pods"]),
          machines=sorted(str(p["machine"]) for p in B["pods"]), images=sorted({p["image"] for p in B["pods"]}))
    # the CLI
    cli = {}
    for app in ("web", "worker"):
        rc, so, se = (lambda r: (r.returncode, r.stdout, r.stderr))(subprocess.run(["docker", "exec", live.container("m3"), "nca", "--json", "app", "pods", app], capture_output=True, text=True, timeout=60))
        rc2, so2, se2 = (lambda r: (r.returncode, r.stdout, r.stderr))(subprocess.run(["docker", "exec", live.container("m3"), "nca", "app", "pods", app], capture_output=True, text=True, timeout=60))
        try:
            items = json.loads(so)["items"]
        except (ValueError, KeyError):
            items = []
        cli[app] = {"rc_json": rc, "rc_text": rc2, "items": [{k: i.get(k) for k in ("id", "app_id", "slot", "machine_id", "generation", "image", "state", "ready")} for i in items], "text": so2, "stderr": (se + se2)[-200:]}
    B["cli"] = cli
    cli_ok = all(cli[a]["rc_json"] == 0 and cli[a]["rc_text"] == 0 and len(cli[a]["items"]) == n and all(i["machine_id"] and i["generation"] and digest_of(i["image"]) and i["state"] == "ready" and i["ready"] for i in cli[a]["items"])
                 for a, n in want.items())
    sdk_keys = sorted((p["id"], p["machine"], p["generation"], p["image"]) for p in B["pods"])
    cli_keys = sorted((i["id"], host_of(i["machine_id"]), i["generation"], i["image"]) for a in cli for i in cli[a]["items"] if i["machine_id"])
    check("B: `nca --json app pods` shows every pod with machine, generation and a digest-pinned image, the same pods as apps.pods", cli_ok and sdk_keys == cli_keys, sdk=len(sdk_keys), cli=len(cli_keys))
    text_all = cli["web"]["text"] + cli["worker"]["text"]
    text_rows = [ln for ln in text_all.splitlines()[1:] if ln.strip()] if text_all else []
    header = text_all.splitlines()[0] if text_all else ""
    check("B: the text of `nca app pods APP` shows each pod with its machine, generation and digest-pinned image (the digest of each pod's image appears in its row)",
          len(text_rows) >= 5 and all(any(p["id"] in ln and (digest_of(p["image"]) or "?").split(":")[-1][:12] in ln for ln in text_rows) for p in B["pods"]),
          header=header, rows=len(text_rows), text=text_all[-900:])
    # deployment and status
    try:
        dep = api.get(f"/v3/deployments/{dc['deployment']}")
        B["deployment_status"] = {"state": dep.get("state"), "revision": dep.get("revision"), "message": dep.get("message")}
    except Exception as e:  # noqa: BLE001
        B["deployment_status"] = {"error": str(e)[:200]}
    B["deployment_status_load"] = loadavg()
    st2 = client("m3", "b").status()
    B["revision_after"] = st2.revision
    B["history_entries"] = {a: len(obs.apps.history(a)) for a in want}
    check("B: one revision committed (cluster revision +1, one history entry per app)", st2.revision == B["revision_before"] + 1 and all(v == 1 for v in B["history_entries"].values()),
          before=B["revision_before"], after=st2.revision, history=B["history_entries"], deployment=B["deployment_status"])
    # 10 s later
    time.sleep(10)
    pods2 = read_pods(obs, want)
    listing2 = list_all()
    allp2 = pods2["web"] + pods2["worker"]
    cmp2 = compare(allp2, listing2, set(want))
    same = sorted((p.id, p.machine_id, p.generation, p.image) for p in allp) == sorted((p.id, p.machine_id, p.generation, p.image) for p in allp2)
    same_c = sorted((c["id"], m, c["restarts"]) for m in MACH for c in listing[m]["containers"]) == sorted((c["id"], m, c["restarts"]) for m in MACH for c in listing2[m]["containers"])
    B["pods_after_10s"] = [(p.id, p.state, p.ready, p.machine_id) for p in allp2]
    check("B: 10 s later no pod pending, failed or unknown; same pods, same containers, none restarted; listing still exact",
          all(p.state == "ready" and p.ready for p in allp2) and same and same_c and cmp2["equal"] and not B["failed_or_unknown_seen"], failed_or_unknown_seen=B["failed_or_unknown_seen"])
    imgs = {m: sorted({f"{x['repo']}:{x['tag']}@{x['digest']}" for v in listing2[m]["images"].values() for x in v if "alpine" in x["repo"] or "nginx" in x["repo"] or "busybox" in x["repo"]}) for m in MACH}
    B["images_after"] = imgs
    B["uptime_end"] = uptime_line()


def cleanup_b():
    RESULTS["partB"]["t_cleanup"] = time.time()
    obs = client("m1", "b")
    for a in ("web", "worker"):
        try:
            obs.apps.remove(a)
        except Exception as e:  # noqa: BLE001
            say(f"remove {a}: {type(e).__name__}")


# ---------------------------------------------------------------------------------------------- main

def main():
    RESULTS["meta"] = {"prefix": live.PREFIX, "subnet": live.SUBNET, "smoke": ARGS.smoke, "seeds": SEEDS, "uptime_start": uptime_line(),
                       "sdk": os.environ.get("PYTHONPATH", ""), "part": ARGS.part}
    st = client("m1").status()
    RESULTS["meta"].update(leader=st.leader_id, voters=st.voter_ids, machines=st.machine_count, revision_start=st.revision)
    note("start", leader=st.leader_id, voters=st.voter_ids, machines=st.machine_count, uptime=uptime_line())
    start_samplers()
    try:
        if "A" in ARGS.part:
            RESULTS["meta"]["quiet_A"] = wait_for_quiet("part A")
            RESULTS["meta"]["uptime_A_start"] = uptime_line()
            part_a(None)
            RESULTS["meta"]["uptime_A_end"] = uptime_line()
        if "B" in ARGS.part:
            part_b()
    finally:
        if "B" in ARGS.part and RESULTS["partB"].get("deploy_client"):
            cleanup_b()
        data = stop_samplers()
        for m in MACH:
            with gzip.open(os.path.join(OUT, "raw", f"{m}-ps.log.gz"), "wt") as f:
                f.write(data[m][0])
            with gzip.open(os.path.join(OUT, "raw", f"{m}-events.log.gz"), "wt") as f:
                f.write(data[m][1])
    ps = {m: parse_ps(data[m][0]) for m in MACH}
    ev = [e for m in MACH for e in parse_events(data[m][1])]
    for row in RESULTS["seeds"]:
        judge_seed(row, ps, ev)
    if "B" in ARGS.part:
        part_b_samples(ps, ev)
    RESULTS["meta"]["uptime_end"] = uptime_line()
    save()
    bad = [c for c in RESULTS["checks"] if not c["ok"] and c["required"]]
    say(f"{len(RESULTS['checks'])} checks, {len(bad)} required failed, {sum(1 for c in RESULTS['checks'] if not c['ok'] and not c['required'])} optional failed")
    for c in RESULTS["checks"]:
        if not c["ok"]:
            say(("FAILED " if c["required"] else "optional, not met: ") + c["check"])
    return 1 if bad else 0


def part_b_samples(ps, ev):
    B = RESULTS["partB"]
    dc = B.get("deploy_client", {})
    if "t_call" not in dc:
        return
    lo = dc["t_call"]
    labs = {f"{a}/main/{i}" for a, n in (("web", 2), ("worker", 3)) for i in range(n)}
    per_label_max, label_machines, n = {}, {}, 0
    for m in MACH:
        for (t0, t1, rows) in ps[m]:
            if t1 < lo:
                continue
            n += 1
            cnt = {}
            for cid, state, alloc in rows:
                if alloc in labs:
                    cnt[alloc] = cnt.get(alloc, 0) + 1
                    label_machines.setdefault(alloc, set()).add(m)
            for k, v in cnt.items():
                per_label_max[k] = max(per_label_max.get(k, 0), v)
    evs = [e for e in ev if e["alloc"] in labs and e["t"] >= lo]
    creates = [e for e in evs if e["action"] == "create"]
    first_start = {}
    for e in evs:
        if e["action"] == "start":
            first_start.setdefault(e["alloc"], e["t"] - lo)
    B["sampler"] = {"samples": n, "labels": len(per_label_max), "max_per_label": max(per_label_max.values()) if per_label_max else 0,
                    "creates": len(creates), "first_start_s": {k: round(v, 2) for k, v in sorted(first_start.items())},
                    "stops_before_cleanup": [(e["action"], e["alloc"]) for e in evs if e["action"] in ("die", "kill", "oom") and e["t"] < B.get("t_cleanup", 1e18)]}
    check("B: sampler: no pod ever had two containers or a second machine; docker created exactly 5 containers and stopped none before the removal",
          per_label_max and len(per_label_max) == 5 and max(per_label_max.values()) == 1 and all(len(v) == 1 for v in label_machines.values())
          and len(creates) == 5 and not B["sampler"]["stops_before_cleanup"], **B["sampler"])


def rejudge(src):
    """The seeds of a run whose own judging was cut short are judged from the data it saved; nothing is run."""
    old = json.load(open(os.path.join(src, "results.json")))
    RESULTS["meta"] = dict(old["meta"], rejudged_from=os.path.basename(src.rstrip("/")))
    RESULTS["seeds"] = old["seeds"]
    ps, ev = {}, []
    for m in MACH:
        ps[m] = parse_ps(gzip.open(os.path.join(src, "raw", f"{m}-ps.log.gz"), "rt").read())
        ev += parse_events(gzip.open(os.path.join(src, "raw", f"{m}-events.log.gz"), "rt").read())
    for row in RESULTS["seeds"]:
        judge_seed(row, ps, ev)
    save()
    bad = [c for c in RESULTS["checks"] if not c["ok"] and c["required"]]
    say(f"rejudged {len(RESULTS['seeds'])} seeds: {len(RESULTS['checks'])} checks, {len(bad)} required failed")
    return 1 if bad else 0


if __name__ == "__main__":
    rc = rejudge(ARGS.rejudge) if ARGS.rejudge else main()
    sys.exit(rc)
