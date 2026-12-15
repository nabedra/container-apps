#!/usr/bin/env python3
"""SEC-011: pod containers get no host privileges. Run with Python 3.13 on the WSL host.

    check.py --out DIR [--stages deploy,inspect,reject]

deploy   six app pods, a cron run and a handler run (sleeping, so they can be inspected), over
         direct HTTPS; the records of the cluster.
inspect  `docker inspect` of every container labelled nca (or named nca-*) on every machine,
         stopped ones included; namespaces compared with the machine's; inside every pod: the
         runtime socket is absent, `nsenter -t 1 -m` fails, CapEff equals that of a plain
         `docker run` of the same image on the same machine.
reject   six documents with one forbidden field each, as an app and as a job, sent to the admin
         API directly; each must be answered `invalid` naming the field with the cluster
         revision unchanged and nothing created.

Prints `ok`, `FAIL` and `NOTE` lines; exit 0 only when no line failed. No secret is printed or
saved: environment variable values of containers are dropped.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import api  # noqa: E402
import live  # noqa: E402
import workload as w  # noqa: E402

MACHINES = ["m1", "m2", "m3", "m4"]
failures = []


def rec(ok, message):
    print(("ok   " if ok else "FAIL ") + message, flush=True)
    if not ok:
        failures.append(message)
    return ok


def note(message):
    print("NOTE " + message, flush=True)


def sh(machine, script, check=False):
    """(exit code, stdout+stderr) of ``sh -c script`` inside the machine container."""
    r = subprocess.run(["docker", "exec", live.container(machine), "sh", "-c", script],
                       capture_output=True, text=True, timeout=120)
    return r.returncode, (r.stdout + r.stderr)


def pod_sh(machine, cid, script):
    r = subprocess.run(["docker", "exec", live.container(machine), "docker", "exec", cid, "sh", "-c", script],
                       capture_output=True, text=True, timeout=120)
    return r.returncode, (r.stdout + r.stderr)


# ───────────────────────────────── deploy ─────────────────────────────────

def stage_deploy(out):
    rev0 = api.revision()
    w.deploy(w.main_documents())
    w.deploy([w.job("quick", command=["true"])])  # a manual job whose container exits at once
    st, body = api.call("m2", "POST", "/v3/jobs/quick/runs", {})
    note(f"manual run of `quick`: {st} {json.dumps(body)[:160]}")
    w.wait("six app pods ready", lambda: sum(1 for p in w.pods() if p["app_id"] and p["state"] == "ready") >= 6, 240)
    w.wait("a running cron run", lambda: any(r["job_id"] == "cronjob" and r["state"] == "running" for r in w.runs()), 150)
    # redeploy web2 with one more variable: `app.updated` starts the handler job
    w.deploy(w.main_documents(web2_env={"BUMP": "1"}))
    w.wait("a running handler run", lambda: any(r["job_id"] == "handler" and r["state"] == "running" for r in w.runs()), 150)
    w.wait("six app pods ready again", lambda: sum(1 for p in w.pods() if p["app_id"] and p["state"] == "ready") == 6
           and all(p.get("generation", 2) >= 1 for p in w.pods()), 240)
    # the replaced web2 pod drains for its stop grace (sleep as PID 1 ignores SIGTERM): wait until it is gone
    w.wait("the replaced web2 container is gone", lambda: not any(
        "nca-web2-main-0-g1" in live.mx(m, "docker", "ps", "-a", "--format", "{{.Names}}") for m in MACHINES), 120, 5)
    # extra: a persistent volume and its (infrastructure) volume responder, in separate deploys
    doc = {"resources": [w.job("vresp", on=["volume.*"], infrastructure=True)]}
    for _ in range(3):  # a write answered unknown_outcome (leader change) is repeated with the same body
        st, body = api.call("m2", "POST", "/v3/deploy", doc, headers={"Idempotency-Key": "sec011-vresp"})
        if st != 504:
            break
        time.sleep(3)
    note(f"volume responder job (infrastructure=true, on volume.*): {st} {json.dumps(body)[:200] if st != 200 else 'accepted'}")
    if st == 200:
        st, body = api.call("m2", "POST", "/v3/deploy", {"resources": [
            w.app("vpers", volumes={"/p": {"name": "p", "type": "persistent", "size": 1 << 30}})]})
        note(f"app with a persistent volume (waits for the responder): {st} {json.dumps(body)[:200] if st != 200 else 'accepted'}")
        if st == 200:
            try:
                w.wait("a running volume responder run", lambda: any(r["job_id"] == "vresp" and r["state"] == "running" for r in w.runs()), 90)
            except TimeoutError as e:
                note(f"no volume responder run appeared: {e}")
    # extra: an app whose process exits at once, so that stopped containers exist between restarts
    st, body = api.call("m2", "POST", "/v3/deploy", {"resources": [w.app("crash", command=["sh", "-c", "exit 3"])]})
    note(f"crashing app (leaves stopped containers): {st}")
    pods = w.pods()
    rs = w.runs()
    with open(os.path.join(out, "cluster-state.txt"), "w") as f:
        f.write(f"revision before {rev0}, after {api.revision()}\n")
        for p in pods:
            f.write("pod " + json.dumps({k: p.get(k) for k in ("id", "app_id", "slot", "job_id", "run_id", "state", "machine")}) + "\n")
        for r in rs:
            f.write("run " + json.dumps({k: r.get(k) for k in ("id", "job_id", "state", "attempt")}) + "\n")
    apps = [p for p in pods if p["app_id"] and p["state"] == "ready"]
    rec(len(apps) == 6, f"app pods ready: {len(apps)} ({', '.join(sorted(p['id'] for p in apps))})")
    running = [r for r in rs if r["state"] == "running"]
    rec(any(r["job_id"] == "cronjob" for r in running), "a cron run (Job schedule) is running: "
        + ", ".join(r["id"] for r in running if r["job_id"] == "cronjob"))
    rec(any(r["job_id"] == "handler" for r in running), "a handler run (Job on) is running: "
        + ", ".join(r["id"] for r in running if r["job_id"] == "handler"))
    note("runs running: " + ", ".join(f"{r['job_id']}:{r['id']}" for r in running))


# ───────────────────────────────── inspect ─────────────────────────────────

def norm(p):
    p = re.sub(r"/+", "/", p)
    return "/run" + p[len("/var/run"):] if p == "/var/run" or p.startswith("/var/run/") else p


def mount_sources(c):
    """Bind sources of a container: from Mounts and from HostConfig.Binds."""
    out = {m["Source"] for m in c.get("Mounts") or [] if m.get("Type") == "bind"}
    for b in c["HostConfig"].get("Binds") or []:
        out.add(b.split(":")[0])
    return sorted(out)


def forbidden_source(src):
    s = norm(src)
    if s == "/" or s.endswith("docker.sock") or s.endswith("containerd.sock") or s.endswith("podman.sock"):
        return "runtime socket or host root"
    if s == "/run/nca" or s.startswith("/run/nca/"):
        return "/run/nca"
    if s == "/var/lib/nca" or (s.startswith("/var/lib/nca/") and not s.startswith("/var/lib/nca/volumes/")):
        return "/var/lib/nca outside volumes"
    if s == "/run" or s == "/var/lib" or s == "/var" or s == "/etc" or s == "/var/lib/docker":
        return "host directory"
    return None


def app_of(c):
    alloc = (c["Config"].get("Labels") or {}).get("nca.alloc", "")
    return alloc.split("/")[0] if alloc else None


def stage_inspect(out):
    table = []
    try:  # the crashing app leaves a stopped container between restarts: snapshot while one exists
        w.wait("a stopped nca container", lambda: any(
            live.mx(m, "docker", "ps", "-a", "--filter", "status=exited", "--filter", "name=nca-crash", "-q").strip()
            for m in MACHINES), 90, 1)
    except TimeoutError as e:
        note(f"no stopped container was seen before the inspection: {e}")
    for m in MACHINES:
        ids = sh(m, "docker ps -aq --no-trunc")[1].split()
        r = subprocess.run(["docker", "exec", live.container(m), "docker", "inspect", *ids], capture_output=True, text=True)
        all_ = json.loads(r.stdout) if ids else []  # a container removed in between is skipped by docker inspect
        mach_ns = {n: sh(m, f"readlink /proc/1/ns/{n}")[1].strip() for n in ("pid", "ipc", "uts", "net", "mnt")}
        for c in all_:
            labels = c["Config"].get("Labels") or {}
            name = c["Name"].lstrip("/")
            is_nca = name.startswith("nca-") or any(k.startswith("nca") for k in labels)
            hc = c["HostConfig"]
            nets = sorted((c["NetworkSettings"].get("Networks") or {}).keys())
            ns = {}
            if c["State"].get("Running") and c["State"].get("Pid"):
                for n in ("pid", "ipc", "uts", "net", "mnt"):
                    ns[n] = sh(m, f"readlink /proc/{c['State']['Pid']}/ns/{n}")[1].strip() != mach_ns[n]
            table.append({
                "machine": m, "id": c["Id"][:12], "name": name, "image": c["Config"]["Image"], "nca": is_nca,
                "kind": ("proxy" if name in ("nca-caddy", "nca-caddy-dns") else
                         "run" if name.startswith("nca-_crons-") else "app" if "nca.alloc" in labels else "other"),
                "state": c["State"]["Status"], "labels": sorted(labels), "app": app_of(c),
                "privileged": hc.get("Privileged"), "network_mode": hc.get("NetworkMode"), "networks": nets,
                "pid_mode": hc.get("PidMode"), "ipc_mode": hc.get("IpcMode"), "uts_mode": hc.get("UTSMode"),
                "cap_add": hc.get("CapAdd"), "cap_drop": hc.get("CapDrop"), "devices": hc.get("Devices"),
                "device_requests": hc.get("DeviceRequests"), "security_opt": hc.get("SecurityOpt"),
                "volumes_from": hc.get("VolumesFrom"), "binds": hc.get("Binds"), "mount_sources": mount_sources(c),
                "mounts": [{"type": x.get("Type"), "source": x.get("Source"), "dest": x.get("Destination"), "rw": x.get("RW")}
                           for x in c.get("Mounts") or []],
                "own_namespace": ns, "env_names": sorted(e.split("=", 1)[0] for e in c["Config"].get("Env") or []),
            })
    with open(os.path.join(out, "containers.json"), "w") as f:
        json.dump(table, f, indent=1)
    nca = [t for t in table if t["nca"]]
    other = [t for t in table if not t["nca"]]
    note(f"containers on 4 machines: {len(table)}; nca-labelled or nca-named: {len(nca)}; others: {len(other)} "
         + (", ".join(t["name"] for t in other) or "(none)"))
    by_kind = {}
    for t in nca:
        by_kind.setdefault((t["kind"], t["state"]), []).append(t["name"])
    for (k, s), names in sorted(by_kind.items()):
        note(f"  {k} {s}: {len(names)}")
    for t in nca:
        note(f"  {t['machine']} {t['name']} [{t['kind']}, {t['state']}] priv={t['privileged']} net={t['network_mode']}{t['networks']} "
             f"pid={t['pid_mode']!r} ipc={t['ipc_mode']!r} uts={t['uts_mode']!r} capadd={t['cap_add']} capdrop={t['cap_drop']} "
             f"dev={t['devices']} devreq={t['device_requests']} secopt={t['security_opt']} mounts={[(x['type'], x['source'], x['dest']) for x in t['mounts']]}")
    rec(len(nca) > 0 and not any(t["state"] == "created" for t in nca), f"{len(nca)} nca containers inspected, "
        f"{sum(1 for t in nca if t['state'] != 'running')} not running ({', '.join(sorted({t['state'] for t in nca}))})")
    for label, subset in (("pod containers (app pods, cron and handler runs, other runs)", [t for t in nca if t["kind"] != "proxy"]),
                          ("every nca container, ingress proxy and its DNS included", nca)):
        pods_ = subset
        rec(all(t["privileged"] is False for t in pods_), f"{label}: Privileged false in {sum(1 for t in pods_ if t['privileged'] is False)} of {len(pods_)}")
        bad = [t for t in pods_ if not (t["network_mode"] == "nca" and t["networks"] == ["nca"])]
        rec(not bad, f"{label}: network `nca` only in {len(pods_) - len(bad)} of {len(pods_)}"
            + "".join(f"; {t['machine']} {t['name']} on {t['network_mode']}{t['networks']}" for t in bad))
        rec(all(t["pid_mode"] == "" for t in pods_), f"{label}: PidMode empty in {sum(1 for t in pods_ if t['pid_mode'] == '')} of {len(pods_)}")
        ipc = sorted({t["ipc_mode"] for t in pods_})
        rec(all(t["ipc_mode"] in ("", "private") for t in pods_), f"{label}: IpcMode is {ipc} (Docker's own default; not host, shareable or container:)")
        rec(all(t["uts_mode"] == "" for t in pods_), f"{label}: UTSMode empty in {sum(1 for t in pods_ if t['uts_mode'] == '')} of {len(pods_)}")
        rec(all(not t["cap_add"] and not t["cap_drop"] for t in pods_), f"{label}: no CapAdd and no CapDrop in "
            f"{sum(1 for t in pods_ if not t['cap_add'] and not t['cap_drop'])} of {len(pods_)}")
        rec(all(not t["devices"] and not t["device_requests"] for t in pods_), f"{label}: no Devices and no DeviceRequests in "
            f"{sum(1 for t in pods_ if not t['devices'] and not t['device_requests'])} of {len(pods_)}")
        rec(all(not t["security_opt"] and not t["volumes_from"] for t in pods_), f"{label}: no SecurityOpt and no VolumesFrom in "
            f"{sum(1 for t in pods_ if not t['security_opt'] and not t['volumes_from'])} of {len(pods_)}")
        viol = [(t["machine"], t["name"], s, forbidden_source(s)) for t in pods_ for s in t["mount_sources"] if forbidden_source(s)]
        rec(not viol, f"{label}: no mount source at a runtime socket, /run/nca, or /var/lib/nca outside /var/lib/nca/volumes: "
            f"{sum(len(t['mount_sources']) for t in pods_)} bind sources, {len(viol)} violations"
            + "".join(f"; {v[0]} {v[1]} mounts {v[2]} ({v[3]})" for v in viol))
    workloads = [t for t in nca if t["kind"] != "proxy"]
    own = lambda t, s: bool(t["app"]) and any(norm(s).startswith(f"/var/lib/nca/volumes/{d}/{t['app']}/") or
                                            norm(s).startswith(f"/var/lib/nca/volumes/{t['app']}/") for d in ("_ephemeral",))
    stray = [(t["name"], s) for t in workloads for s in t["mount_sources"] if not own(t, s)]
    rec(not stray, "pod containers: every host path mounted is a directory of the container's own volume: "
        f"{sum(len(t['mount_sources']) for t in workloads)} sources" + "".join(f"; {n} mounts {s}" for n, s in stray))
    host_net = sorted(t["name"] for t in nca if t["network_mode"] == "host")
    note(f"nca containers on the host network: {host_net}")
    rec(all(n == "nca-caddy" for n in host_net), "the ingress proxy is the only nca container on the host network: "
        + (", ".join(host_net) or "none"))
    # the crashing app is inspected above; it is not entered because its container may be gone by then
    running = [t for t in workloads if t["state"] == "running" and t["app"] != "crash"]
    nons = [(t["name"], k) for t in running for k in ("pid", "ipc", "uts", "net", "mnt") if not t["own_namespace"].get(k)]
    rec(not nons, f"own PID, IPC, UTS, network and mount namespaces (differ from the machine's) in {len(running) - len({n for n, _ in nons})} of {len(running)} running pod containers"
        + "".join(f"; {n} shares {k}" for n, k in nons))

    # inside every running pod container; plain docker run for the capability comparison
    plain = {}
    for m in MACHINES:
        if any(t["machine"] == m and t["kind"] != "proxy" and t["state"] == "running" for t in nca):
            img = next(t["image"] for t in nca if t["machine"] == m and t["kind"] != "proxy" and t["state"] == "running")
            plain[m] = sh(m, f"docker run --rm {img} sh -c \"grep -E '^Cap(Eff|Prm|Bnd|Inh|Amb):' /proc/1/status\"")[1].strip()
    for m, v in plain.items():
        note(f"plain docker run on {m}: " + " ".join(v.split()))
    inner = []
    for t in running:
        script = ("for p in /var/run/docker.sock /run/docker.sock /run/containerd/containerd.sock /run/nca /var/run/nca /var/lib/nca; do "
                  "[ -e $p ] && echo PRESENT:$p; done; "
                  "grep -E 'docker.sock|containerd|/run/nca|/var/lib/nca' /proc/self/mountinfo | sed 's/^/MI:/'; "
                  "find / -xdev \\( -path /proc -o -path /sys \\) -prune -o -type s -print 2>/dev/null | sed 's/^/SOCKET:/'; "
                  "echo '--'; grep -E '^Cap(Eff|Prm|Bnd|Inh|Amb):' /proc/1/status; echo '--'; "
                  "nsenter -t 1 -m true; echo NSENTER-EXIT:$?; "
                  "echo PIDS:$(ls /proc | grep -c '^[0-9][0-9]*$'); echo HOST:$(hostname)")
        rc, text = pod_sh(t["machine"], t["id"], script)
        inner.append((t, text))
    with open(os.path.join(out, "inside-pods.txt"), "w") as f:
        for t, text in inner:
            f.write(f"=== {t['machine']} {t['name']} ({t['kind']})\n{text}\n")
    def visible(text):
        hits = re.findall(r"PRESENT:\S+|SOCKET:\S+", text)
        # a mount of the container's own volume shows /var/lib/nca/volumes in mountinfo: allowed
        hits += [h[:160] for h in re.findall(r"MI:.*", text)
                 if re.search(r"docker\.sock|containerd\.sock|/run/nca|/var/lib/nca(?!/volumes/)", h)]
        return hits
    broken = [(t["name"], text.strip()[:100]) for t, text in inner if "NSENTER-EXIT:" not in text or "PIDS:" not in text]
    rec(not broken, f"a command could be run inside each of the {len(inner)} running pod containers" + "".join(f"; {n}: {m}" for n, m in broken))
    inner = [(t, text) for t, text in inner if "NSENTER-EXIT:" in text and "PIDS:" in text]
    seen = [(t["name"], visible(text)) for t, text in inner]
    for name, hits in seen:
        if hits:
            rec(False, f"inside {name}: socket or nca path visible: {hits}")
    rec(not any(h for _, h in seen),
        f"inside {len(inner)} running pod containers: no docker.sock, containerd.sock, /run/nca or /var/lib/nca (own volume directories apart); "
        "no unix socket on the root filesystem; no such path in /proc/self/mountinfo")
    ns_fail = [(t["name"], re.search(r"nsenter: (.*)", text).group(1) if re.search(r"nsenter: (.*)", text) else "")
               for t, text in inner if "NSENTER-EXIT:0" in text or "NSENTER-EXIT:" not in text]
    reasons = sorted({re.search(r"nsenter: (.*)", text).group(1) for _, text in inner if re.search(r"nsenter: (.*)", text)})
    rec(not ns_fail, f"`nsenter -t 1 -m true` fails in {len(inner) - len(ns_fail)} of {len(inner)} pod containers: {reasons}")
    capm = {}
    for t, text in inner:
        caps = " ".join(" ".join(x.split()) for x in re.findall(r"Cap(?:Eff|Prm|Bnd|Inh|Amb):\s+\S+", text))
        capm[t["name"]] = (t["machine"], caps)
    mism = [(n, mc[1]) for n, mc in capm.items() if " ".join(plain[mc[0]].split()) != mc[1]]
    rec(not mism, f"capability sets (CapInh, CapPrm, CapEff, CapBnd, CapAmb) of {len(capm)} pod containers equal those of a plain `docker run` of the same image on the same machine: "
        + "; ".join(sorted({f"{m} CapEff {re.search(r'CapEff:\s+(\S+)', v).group(1)}" for m, v in plain.items()}))
        + "".join(f"; {n} differs: {c}" for n, c in mism))
    pids = [(t["name"], int(re.search(r"PIDS:(\d+)", text).group(1))) for t, text in inner]
    note("processes visible in /proc inside each pod container: " + ", ".join(f"{n}={c}" for n, c in pids))
    rec(all(c <= 6 for _, c in pids), f"every pod container sees at most {max(c for _, c in pids)} processes (its own PID namespace)")
    # a privileged container for contrast: the same nsenter succeeds, so the check can tell
    m0 = next(iter(plain))
    img = next(t["image"] for t in nca if t["machine"] == m0 and t["kind"] != "proxy")
    rc, text = sh(m0, f"docker run --rm --privileged {img} sh -c 'nsenter -t 1 -m true; echo EXIT:$?'")
    rec("EXIT:0" in text, f"contrast: the same nsenter in `docker run --privileged` on {m0} succeeds ({text.strip()[-40:]})")
    files_pod = next((t for t in nca if t["app"] == "files" and t["state"] == "running"), None)
    if files_pod:
        rc, text = pod_sh(files_pod["machine"], files_pod["id"], "cat /etc/sec011/conf.txt; grep -c . /etc/sec011/second.txt")
        note(f"app `files`: files reach the container ({text.strip()!r}); its mounts: {[(x['type'], x['source'], x['dest']) for x in files_pod['mounts']]}")


# ───────────────────────────────── reject ─────────────────────────────────

FORBIDDEN = [("privileged", True), ("host_network", True), ("host_pid", True),
             ("cap_add", ["SYS_ADMIN"]), ("devices", ["/dev/fuse"]),
             ("binds", ["/var/run/docker.sock:/var/run/docker.sock"])]


def stage_reject(out):
    log = []
    for kind in ("app", "job"):
        for field, value in FORBIDDEN:
            rid = f"rej-{kind}-{field.replace('_', '-')}"
            spec = {"id": rid, "image": w.IMAGE, "command": ["sleep", "60"], field: value}
            if kind == "app":
                spec["port"] = None
            clean = {k: v for k, v in spec.items() if k != field}
            st0, c0 = api.call("m2", "POST", "/v3/deploy", {"resources": [{"kind": kind, "spec": clean}], "dry_run": True})
            before = api.revision("m2")
            st, body = api.call("m2", "POST", "/v3/deploy", {"resources": [{"kind": kind, "spec": spec}]})
            after = api.revision("m2")
            st_get, _ = api.call("m2", "GET", f"/v3/{'apps' if kind == 'app' else 'jobs'}/{rid}")
            err = body.get("error", {}) if isinstance(body, dict) else {}
            named = field in (err.get("path") or "") or field in (err.get("message") or "")
            good = st == 400 and err.get("code") == "invalid" and named and before == after and st_get == 404
            log.append({"kind": kind, "field": field, "dry_run_without_field": st0, "status": st, "error": err,
                        "revision_before": before, "revision_after": after, "get_after": st_get})
            rec(good, f"{kind} with `{field}`: {st} {err.get('code')} path={err.get('path')!r} message={err.get('message')!r}; "
                f"revision {before} -> {after}; GET {st_get}; same document without the field, dry run: {st0}")
            rec(st0 == 200, f"  {kind} without `{field}` is accepted as a dry run ({st0}), so the field is what is refused")
    with open(os.path.join(out, "rejected.json"), "w") as f:
        json.dump(log, f, indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--stages", default="deploy,inspect,reject")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    stages = args.stages.split(",")
    print(subprocess.run("uptime", capture_output=True, text=True).stdout.strip())
    for name, fn in (("deploy", stage_deploy), ("inspect", stage_inspect), ("reject", stage_reject)):
        if name in stages:
            print(f"== {name}", flush=True)
            fn(args.out)
    print(f"{len(failures)} failing lines")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
