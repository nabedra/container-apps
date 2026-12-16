#!/usr/bin/env python3
"""EDGE-024 on a live cluster: an unsatisfiable volume size change is refused and changes nothing.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (SDK of this clone, machines reached
with ``docker exec``). The volume that is local to a machine is ``Volume(type="local")`` on 1.2.

Cases (each app is a busybox ``sleep`` with ``Volume("data", type="local", size="100Mi")`` at ``/data``,
``env TAG=base``; 60 MiB of random bytes are written to ``/data/blob`` of every slot, the sha256 is kept):

  A  scale=1, pod running.   B  scale=1 deployed, then redeployed at scale=0 (volume detached).
  S  scale=2, slots on different machines.   G  (only when A's 200Mi step did not succeed) a fresh
  scale=1 app that grows 100Mi -> 200Mi with no earlier step.

Steps per case, each with a snapshot before and after (volume records, data sha256 on the machine's disk and
in the pod, container id/start/restarts, app version and declared env/size, cluster revision, event log):

  S50   size 50Mi,  env TAG changed     (below the bytes held and below the declared size)
  S80   size 80Mi,  env TAG changed     (above the bytes held, below the declared size)
  S50C  case A only: 50Mi + env change through the CLI (``nca deploy -f``)
  SFREE size = free disk of the home machine (``df``, read just before) + 1Gi, env TAG changed
  S200  size 200Mi, env TAG=base       (a growth that fits; only the size changes)

The machines share the laptop's disk, so nothing is written to fill it: the size is only declared.
Nothing is judged while collecting; the checks at the end read RAW. Exit 0 when every check holds.

Usage: check.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
Environment: EDGE024_LABEL (text kept in raw.json). The admin key is read by live.py and never printed.
"""
import copy
import dataclasses
import hashlib
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Volume  # noqa: E402
from nabedra_container_apps.errors import ContainerAppsError  # noqa: E402

OUT = sys.argv[1]
LABEL = os.environ.get("EDGE024_LABEL", "product")
MI = 1 << 20
GI = 1 << 30
DECLARED = 100 * MI
BLOB = 60 * MI
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
MACHINES = ["m1", "m2", "m3", "m4"]
VOLNAME = "data"
RAW = {"label": LABEL, "meta": {}, "cases": {}, "checks": []}
T0 = time.monotonic()


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {text}", flush=True)


def save():
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        json.dump(RAW, f, indent=1, sort_keys=True, default=str)


def run(argv, input=None, timeout=300):
    try:
        r = subprocess.run(argv, input=input, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, b"", "timeout"
    return r.returncode, r.stdout, r.stderr.decode(errors="replace").strip()


def mx(m, *cmd, input=None, timeout=300):
    return run(["docker", "exec", "-i", live.container(m), *cmd], input=input, timeout=timeout)


def inner(m, *cmd, input=None, timeout=300):
    return mx(m, "docker", *cmd, input=input, timeout=timeout)


def txt(res):
    return res[1].decode(errors="replace").strip()


def mname(machine_id):
    return None if machine_id is None else f"m{int(machine_id)}"


# ── observation ─────────────────────────────────────────────────────────────────────────────────
def all_events():
    items, cursor = [], 0
    while True:
        out = live.cli("m1", "events", "--cursor", str(cursor), "--limit", "1000")
        page = out["items"]
        if not page:
            return items
        items += [[e["id"], e["type"], e.get("app_id")] for e in page]
        cursor = max(e["id"] for e in page)


def containers_of(app_id):
    """Every container of the app on any machine (running or not): id, state, started, restarts."""
    found = []
    for m in MACHINES:
        rc, out, err = inner(m, "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc", "--format",
                             '{{.ID}}\t{{.Label "nca.alloc"}}')
        for line in out.decode().splitlines():
            cid, alloc = (line.split("\t") + [""])[:2]
            if not alloc.startswith(app_id + "/"):
                continue
            rc, o, e = inner(m, "inspect", "--format",
                             "{{.State.Status}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.Created}}", cid)
            status, started, restarts, created = (o.decode().strip().split("|") + ["", "", "", ""])[:4]
            found.append({"machine": m, "id": cid, "alloc": alloc, "slot": int(alloc.split("/")[-1]),
                          "status": status, "started_at": started, "restarts": int(restarts or 0), "created": created})
    return sorted(found, key=lambda c: (c["slot"], c["id"]))


def df_of(m, path):
    rc, out, err = mx(m, "df", "-B1", "--output=avail,size,target", path)
    lines = out.decode().strip().splitlines()
    if rc or len(lines) < 2:
        return {"error": err or "no output"}
    avail, size, target = lines[-1].split(None, 2)
    return {"avail": int(avail), "size": int(size), "target": target}


def machine_disk():
    """What the daemon holds for each machine's disk: allocatable and allocated (``nca machines``)."""
    out = {}
    for it in live.cli("m1", "machines")["items"]:
        r = it["resources"]
        out[mname(it["id"])] = {"allocatable": r["allocatable"]["disk"], "allocated": r["allocated"]["disk"],
                                "available": r["available"]["disk"], "capacity": r["capacity"]["disk"]}
    return out


def sha_file(m, path):
    rc, out, err = mx(m, "sh", "-c", f"sha256sum {path} && stat -c %s {path}")
    lines = out.decode().split("\n")
    if rc or len(lines) < 2:
        return {"error": err or out.decode()[:100]}
    return {"sha": lines[0].split()[0], "size": int(lines[1])}


def snap(case, label):
    app_id = case["app"]
    s = {"label": label, "t": round(time.monotonic() - T0, 1), "loadavg": open("/proc/loadavg").read().split()[0]}
    vols = CL.volumes.list(app_id=app_id)
    s["volumes"] = {str(v.slot): {"id": v.id, "type": v.type, "size_bytes": v.size_bytes, "state": v.state,
                                  "machine_id": v.machine_id, "backing": v.backing, "message": v.message} for v in vols}
    s["volumes_get"] = {v.id: {"size_bytes": g.size_bytes, "state": g.state, "machine_id": g.machine_id}
                        for v in vols for g in [CL.volumes.get(v.id)]}
    a = CL.apps.get(app_id)
    s["app"] = {"version": a.version, "env": dict(a.env), "scale": a.scale,
                "volumes": {p: {"name": v.name, "type": v.type, "size": v.size} for p, v in a.volumes.items()}}
    st = CL.status()
    s["cluster"] = {"revision": st.revision, "app_count": st.app_count, "pod_count": st.pod_count}
    s["events"] = all_events()
    s["containers"] = containers_of(app_id)
    s["pods"] = sorted(([p.slot, p.state, p.ready, p.machine_id, p.generation] for p in CL.apps.pods(app_id)))
    data = {}
    for slot, host in case.get("hostdir", {}).items():
        m = host["machine"]
        rec = {"machine": m, "host": sha_file(m, f"{host['dir']}/blob")}
        running = [c for c in s["containers"] if c["slot"] == int(slot) and c["status"] == "running"]
        if running:
            rc, out, err = inner(m, "exec", running[0]["id"], "sh", "-c", "sha256sum /data/blob")
            rec["pod"] = {"sha": out.decode().split()[0]} if rc == 0 and out.strip() else {"error": err[:100], "rc": rc}
        data[slot] = rec
    s["data"] = data
    s["df"] = {host["machine"]: df_of(host["machine"], host["dir"]) for host in case.get("hostdir", {}).values()}
    s["machine_disk"] = machine_disk()
    case["snaps"].append(s)
    return s


VOLATILE = ("t", "loadavg", "df", "machine_disk", "label")


def fingerprint(s):
    return {k: v for k, v in s.items() if k not in VOLATILE}


def differences(a, b, path=""):
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            out += differences(a.get(k), b.get(k), f"{path}.{k}" if path else str(k))
    elif a != b:
        out.append(f"{path}: {a!r} -> {b!r}")
    return out


# ── deploy ──────────────────────────────────────────────────────────────────────────────────────
def mk_app(case, size, tag, scale):
    return App(case["app"], image=IMG, port=None, command=["sleep", "3600"], env={"TAG": tag}, scale=scale,
               volumes={"/data": Volume(VOLNAME, type="local", size=size)}, reserved_cpu=0.1, reserved_memory="32Mi",
               stop_timeout="1s")


def do_deploy(case, size, tag, scale, via="sdk", wait=True):
    app = mk_app(case, size, tag, scale)
    rec = {"size": size, "tag": tag, "scale": scale, "via": via, "ok": None}
    t = time.monotonic()
    if via == "cli":
        body = {"resources": [{"kind": "app", "spec": app.to_dict()}]}
        mx("m1", "sh", "-c", "cat > /tmp/edge024.json", input=json.dumps(body).encode())
        rc, out, err = mx("m1", "nca", "--json", "deploy", "-f", "/tmp/edge024.json")
        mx("m1", "rm", "-f", "/tmp/edge024.json")
        rec.update(rc=rc, stdout=out.decode(errors="replace")[:2000], stderr=err[:2000], ok=(rc == 0))
        if rc:
            try:  # with --json the error body goes to stderr
                e = json.loads(err or out.decode() or "{}").get("error", {})
            except ValueError:
                e = {}
            rec["error"] = {"code": e.get("code"), "path": e.get("path"), "message": e.get("message")}
    else:
        try:
            d = CL.deploy(app)
            rec.update(ok=True, receipt={"id": d.id, "action": d.action, "revision": d.revision,
                                         "changes": [dataclasses.asdict(c) for c in d.changes]})
            if wait:
                try:
                    d.wait_ready(timeout="240s")
                    rec["ready"] = True
                except ContainerAppsError as e:
                    rec["ready"] = False
                    rec["wait_error"] = repr(e)[:300]
        except ContainerAppsError as e:
            rec.update(ok=False, error={"type": type(e).__name__, "code": e.code, "path": e.path, "status": e.status,
                                        "message": e.message, "request_id": e.request_id})
    rec["seconds"] = round(time.monotonic() - t, 1)
    case["deploys"].append(rec)
    say(f"{case['app']} deploy {size} {tag} scale={scale} via={via}: ok={rec['ok']} "
        f"{json.dumps(rec.get('error'))[:300]}")
    return rec


def wait_for(description, predicate, timeout, every=1.0):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            say(f"timeout waiting for {description}")
            return None
        time.sleep(every)


def new_case(name, app_id, scale):
    case = {"name": name, "app": app_id, "scale": scale, "snaps": [], "deploys": [], "steps": [], "expected": {}, "hostdir": {}}
    RAW["cases"][name] = case
    return case


def setup(case, scale):
    """Deploy at the declared size, wait, find each slot's container and host directory, write 60 MiB of random data."""
    rec = do_deploy(case, DECLARED, "base", scale)
    if not rec["ok"] or not rec.get("ready"):
        raise RuntimeError(f"{case['name']}: setup deploy failed: {rec}")
    conts = wait_for("containers", lambda: (lambda c: c if len({x["slot"] for x in c if x["status"] == "running"}) == scale else None)(
        containers_of(case["app"])), 120)
    case["setup_containers"] = conts
    vols = {v.slot: v for v in CL.volumes.list(app_id=case["app"])}
    for c in conts:
        slot = c["slot"]
        if c["status"] != "running":
            continue
        m = c["machine"]
        insp = json.loads(inner(m, "inspect", c["id"])[1])[0]
        src = [x["Source"] for x in insp["Mounts"] if x["Destination"] == "/data"]
        case["hostdir"][str(slot)] = {"machine": m, "dir": src[0], "volume_id": vols[slot].id,
                                      "mounts": [{"destination": x["Destination"], "source": x["Source"], "rw": x["RW"]} for x in insp["Mounts"]]}
        data = os.urandom(BLOB)
        case["expected"][str(slot)] = {"sha": hashlib.sha256(data).hexdigest(), "size": len(data)}
        rc, out, err = inner(m, "exec", "-i", c["id"], "sh", "-c", "cat > /data/blob.tmp && sync && mv /data/blob.tmp /data/blob",
                             input=data)
        case["expected"][str(slot)]["write_rc"] = rc
        say(f"{case['app']} slot {slot} on {m}: wrote {len(data)} bytes, sha {case['expected'][str(slot)]['sha'][:12]}, rc {rc} {err[:100]}")


def step(case, name, size, tag, scale, via="sdk"):
    before = snap(case, f"{name}:before")
    rec = do_deploy(case, size, tag, scale, via)
    after = snap(case, f"{name}:after")
    settled = None
    if rec["ok"]:
        time.sleep(10)
        settled = snap(case, f"{name}:settled")
    case["steps"].append({"name": name, "size": size, "tag": tag, "scale": scale, "via": via, "deploy_index": len(case["deploys"]) - 1,
                          "before": len(case["snaps"]) - (3 if settled else 2), "after": len(case["snaps"]) - (2 if settled else 1),
                          "settled": len(case["snaps"]) - 1 if settled else None})
    save()
    return rec


def home_free(case):
    return {slot: df_of(h["machine"], h["dir"]) for slot, h in case["hostdir"].items()}


def refusal_sequence(case, scale, with_cli):
    step(case, "S50", 50 * MI, "changed-S50", scale)
    step(case, "S80", 80 * MI, "changed-S80", scale)
    if with_cli:
        step(case, "S50C", 50 * MI, "changed-S50C", scale, via="cli")
    free = home_free(case)
    case["free_read"] = {"df": free, "machine_disk": machine_disk(), "t": round(time.monotonic() - T0, 1)}
    size = max(f["avail"] for f in free.values()) + GI
    case["free_size"] = size
    step(case, "SFREE", size, "changed-SFREE", scale)
    step(case, "S200", 200 * MI, "base", scale)


# ── judgement ───────────────────────────────────────────────────────────────────────────────────
CHECKS = []


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(f"{'PASS' if ok else 'FAIL'} {name} {detail}")


def judge_refusal(case, st, want_code):
    n = f"{case['name']}/{st['name']}"
    d = case["deploys"][st["deploy_index"]]
    b, a = case["snaps"][st["before"]], case["snaps"][st["after"]]
    err = d.get("error") or {}
    check(f"{n}: refused", d["ok"] is False, f"ok={d['ok']}")
    check(f"{n}: code {want_code}", err.get("code") == want_code, f"code={err.get('code')}")
    path = err.get("path") or ""
    if want_code == "invalid":
        check(f"{n}: path is volumes[..].size", 'volumes[' in path and path.endswith(".size"), f"path={path}")
    diffs = differences(fingerprint(b), fingerprint(a))
    check(f"{n}: nothing changed (volumes, data, containers, app, revision, events)", not diffs, "; ".join(diffs)[:600])
    for slot, v in a["volumes"].items():
        check(f"{n}: slot {slot} volume stays 100Mi", v["size_bytes"] == DECLARED and v["state"] == b["volumes"][slot]["state"],
              f"size={v['size_bytes']} state={v['state']} machine={v['machine_id']}")
    check(f"{n}: declared env TAG stays base", a["app"]["env"].get("TAG") == "base", f"TAG={a['app']['env'].get('TAG')}")
    for slot, exp in case["expected"].items():
        dd = a["data"][slot]
        check(f"{n}: slot {slot} data sha256 unchanged (machine disk)", dd["host"].get("sha") == exp["sha"], f"{dd['host']}")
        if "pod" in dd:
            check(f"{n}: slot {slot} data sha256 unchanged (in the pod)", dd["pod"].get("sha") == exp["sha"], f"{dd['pod']}")
    running_b = [(c["id"], c["started_at"]) for c in b["containers"] if c["status"] == "running"]
    running_a = [(c["id"], c["started_at"]) for c in a["containers"] if c["status"] == "running"]
    check(f"{n}: same running containers, same start times", running_a == running_b, f"{len(running_b)} -> {len(running_a)}")


def judge_growth(case, st):
    n = f"{case['name']}/{st['name']}"
    d = case["deploys"][st["deploy_index"]]
    b, a, z = case["snaps"][st["before"]], case["snaps"][st["after"]], case["snaps"][st["settled"] or st["after"]]
    check(f"{n}: succeeds", d["ok"] is True, f"ok={d['ok']} {json.dumps(d.get('error'))[:300]}")
    if not d["ok"]:
        return
    for slot, v in z["volumes"].items():
        check(f"{n}: slot {slot} volume is 200Mi", v["size_bytes"] == 200 * MI, f"size={v['size_bytes']} state={v['state']}")
    check(f"{n}: declared size 200Mi", all(v["size"] == "200Mi" for v in z["app"]["volumes"].values()),
          json.dumps(z["app"]["volumes"]))
    for slot, exp in case["expected"].items():
        dd = z["data"][slot]
        check(f"{n}: slot {slot} data sha256 unchanged (machine disk)", dd["host"].get("sha") == exp["sha"], f"{dd['host']}")
        if "pod" in dd:
            check(f"{n}: slot {slot} data sha256 unchanged (in the pod)", dd["pod"].get("sha") == exp["sha"], f"{dd['pod']}")
    ids_b = sorted(c["id"] for c in b["containers"] if c["status"] == "running")
    ids_z = sorted(c["id"] for c in z["containers"] if c["status"] == "running")
    st["container_replaced"] = ids_b != ids_z
    st["containers_before"], st["containers_after"] = ids_b, ids_z
    st["volume_ids_same"] = {s: b["volumes"][s]["id"] == z["volumes"][s]["id"] for s in z["volumes"]}
    say(f"{n}: containers before {[i[:12] for i in ids_b]} after {[i[:12] for i in ids_z]} replaced={st['container_replaced']}")


def judge(case, scale):
    for st in case["steps"]:
        if st["name"] in ("S50", "S80", "S50C"):
            judge_refusal(case, st, "invalid")
        elif st["name"] == "SFREE":
            judge_refusal(case, st, "conflict")
        elif st["name"] == "S200":
            judge_growth(case, st)
    if scale == 0:
        for s in case["snaps"]:
            check(f"{case['name']}/{s['label']}: no pod container running at scale=0",
                  not [c for c in s["containers"] if c["status"] == "running"], f"{[c['status'] for c in s['containers']]}")


def main():
    global CL
    os.makedirs(OUT, exist_ok=True)
    CL = Cluster(f"https://{live.ip_of('m2')}:7400", api_key=live.api_key())
    RAW["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "image": IMG,
                   "loadavg_start": open("/proc/loadavg").read().strip(), "machine_disk": machine_disk(),
                   "uptime": txt(run(["uptime"]))}
    if os.environ.get("EDGE024_ONLY") == "H":
        # Rerun of the failed part "growth that fits, at scale=0": B's 200Mi step followed an accepted
        # free-disk step, so it was refused as a shrink. H grows 100Mi -> 200Mi at scale=0 with no step before it.
        H = new_case("H", "edge024-h", 1)
        setup(H, 1)
        do_deploy(H, DECLARED, "base", 0)
        wait_for("pod containers stopped", lambda: not [c for c in containers_of(H["app"]) if c["status"] == "running"], 120)
        time.sleep(5)
        snap(H, "H:start")
        step(H, "S200", 200 * MI, "base", 0)
        judge(H, 0)
        for slot, exp in H["expected"].items():
            check(f"H: slot {slot} started with sha256 of the bytes written", H["snaps"][0]["data"][slot]["host"].get("sha") == exp["sha"], "")
        RAW["checks"] = CHECKS
        save()
        bad = [c for c in CHECKS if not c["ok"]]
        say(f"{len(CHECKS) - len(bad)} of {len(CHECKS)} checks hold; {len(bad)} fail")
        with open(os.path.join(OUT, "checks.json"), "w") as f:
            json.dump(CHECKS, f, indent=1)
        return 1 if bad else 0
    # A: scale 1, running
    A = new_case("A", "edge024-a", 1)
    setup(A, 1)
    snap(A, "A:start")
    refusal_sequence(A, 1, with_cli=True)
    if os.environ.get("EDGE024_ONLY") == "A":
        # Rerun of case A alone (its 60 MiB write was killed in the full run: exit 137 of the docker exec).
        judge(A, 1)
        for slot, exp in A["expected"].items():
            check(f"A: slot {slot} wrote {BLOB} bytes", exp["write_rc"] == 0 and A["snaps"][0]["data"][slot]["host"].get("size") == BLOB,
                  f"rc={exp['write_rc']} {A['snaps'][0]['data'][slot]['host']}")
            check(f"A: slot {slot} started with sha256 of the bytes written", A["snaps"][0]["data"][slot]["host"].get("sha") == exp["sha"], "")
        RAW["checks"] = CHECKS
        save()
        bad = [c for c in CHECKS if not c["ok"]]
        say(f"{len(CHECKS) - len(bad)} of {len(CHECKS)} checks hold; {len(bad)} fail")
        with open(os.path.join(OUT, "checks.json"), "w") as f:
            json.dump(CHECKS, f, indent=1)
        return 1 if bad else 0
    # B: scale 0 (volume detached)
    B = new_case("B", "edge024-b", 1)
    setup(B, 1)
    rec = do_deploy(B, DECLARED, "base", 0)
    wait_for("pod containers stopped", lambda: not [c for c in containers_of(B["app"]) if c["status"] == "running"], 120)
    time.sleep(5)
    B["scale0_ready"] = rec.get("ready")
    snap(B, "B:start")
    refusal_sequence(B, 0, with_cli=False)
    # S: scale 2, slots on different machines
    S = new_case("S", "edge024-s", 2)
    setup(S, 2)
    snap(S, "S:start")
    S["machines"] = sorted({h["machine"] for h in S["hostdir"].values()})
    refusal_sequence(S, 2, with_cli=False)
    save()
    # G: only when A's growth did not succeed after earlier steps (decided here, before any result is read)
    a200 = [s for s in A["steps"] if s["name"] == "S200"][0]
    a_ok = A["deploys"][a200["deploy_index"]]["ok"] is True
    if not a_ok:
        G = new_case("G", "edge024-g", 1)
        setup(G, 1)
        snap(G, "G:start")
        step(G, "S200", 200 * MI, "base", 1)
    # judge
    for name, case in RAW["cases"].items():
        scale = 0 if name == "B" else case["scale"]
        # case S has its own check that the slots are on different machines
        judge(case, scale)
    S_machines = RAW["cases"]["S"]["machines"]
    check("S: the two slots are on different machines", len(S_machines) == 2, f"machines={S_machines}")
    for name, case in RAW["cases"].items():
        for slot, exp in case["expected"].items():
            check(f"{name}: slot {slot} wrote {BLOB} bytes", exp["write_rc"] == 0 and case["snaps"][0]["data"][slot]["host"].get("size") == BLOB,
                  f"rc={exp['write_rc']} {case['snaps'][0]['data'][slot]['host']}")
            check(f"{name}: slot {slot} started with sha256 of the bytes written", case["snaps"][0]["data"][slot]["host"].get("sha") == exp["sha"], "")
    RAW["checks"] = CHECKS
    RAW["meta"]["loadavg_end"] = open("/proc/loadavg").read().strip()
    save()
    bad = [c for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS) - len(bad)} of {len(CHECKS)} checks hold; {len(bad)} fail")
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump(CHECKS, f, indent=1)
    return 1 if bad else 0


if __name__ == "__main__":
    try:
        code = main()
    finally:
        save()
    sys.exit(code)
