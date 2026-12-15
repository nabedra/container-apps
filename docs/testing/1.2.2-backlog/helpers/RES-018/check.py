#!/usr/bin/env python3
"""RES-018 on a live cluster: retained volumes stay reported as retained while their data remains.

Runs on the WSL host against a cluster made by ``~/nca123/bin/live`` (see run.sh).

Volumes (type ``local``, 64 MiB declared, ``retain=True``), each written by its pod with 1 MiB from /dev/urandom
(``blob.bin``), the SHA-256 printed by the pod and kept:

  res018-a  volume ``data``   home m3 (a worker)                       removed with ``apps.remove``
  res018-b  volume ``data``   home X, a controller that is not leader at the start   removed with ``apps.remove``
  res018-c  volumes ``keep`` and ``drop`` on the leader L at the start; the app is redeployed without ``drop`` and
            stays up

Homes are made by machine labels (``res018=a|b|c``) and ``requires``. After both apps are removed (poll 0 follows at
once) the check polls every 5 s: through each controller that is up, with the SDK (``volumes.list(state="retained")``,
``volumes.list()``, ``volumes.get(id)``) and the CLI (``nca volumes --state retained``, ``nca volume get ID`` on the
machine), and in the home machines' data directories (file list and size; SHA-256 at the first and the last poll).
Poll 1 is followed by SIGKILL and stop of the daemon of the machine that leads at that moment (read just before);
after poll 7 the daemon of the home of a is restarted. The polls run until 120 s after that restart. Then ``volumes.remove`` on the volume of b, sampled every
0.5 s until its record and data are gone (the volume of b, or of a when b's home is the machine killed); then the
daemon killed is started again and a last poll is taken.

Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX; RES018_LABEL names the build)
Writes OUT_DIR/results.json and prints one CHECK line per judged fact. Exit status 1 when a required check fails.
The admin key is read by live.py and never printed.
"""
import concurrent.futures
import json
import os
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, NotFoundError, Volume  # noqa: E402

OUT = sys.argv[1]
LABEL = os.environ.get("RES018_LABEL", "product")
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
MACHINES = ["m1", "m2", "m3", "m4"]
CONTROLLERS = ["m1", "m2", "m4"]
SIZE = 1048576
POLL_EVERY = 5.0
AFTER_RESTART = 120.0
VROOT = "/var/lib/nca/volumes"
SLEEP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
RESULTS = {"label": LABEL, "checks": [], "timeline": [], "polls": [], "meta": {}}
T0 = time.monotonic()
_lock = threading.Lock()


def now():
    return round(time.monotonic() - T0, 2)


def say(text):
    print(f"[{now():7.1f}s] {text}", flush=True)


def note(name, **data):
    with _lock:
        RESULTS["timeline"].append({"t": now(), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:400]}")


def save():
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump(RESULTS, f, indent=1, sort_keys=True, default=str)


def check(name, ok, required=True, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), "required": required, **data})
    print("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str), flush=True)


def mid(m):
    return "%016d" % int(m[1:])


def home_cmd(payload):
    return ["sh", "-c", payload]


def writer(*mounts):
    parts = []
    for path, tag in mounts:
        parts.append(f"head -c {SIZE} /dev/urandom > {path}/blob.bin && sync && "
                     f'echo "HASH {tag} $(sha256sum {path}/blob.bin | cut -d" " -f1)"')
    return "; ".join(parts) + "; " + SLEEP


def app_decl(app_id, label, volumes, command):
    return App(app_id, image=IMAGE, port=None, command=["sh", "-c", command], reserved_cpu=0.1, reserved_memory="32Mi",
               scale=1, requires={"res018": label}, volumes=volumes)


def vol(name):
    return Volume(name, type="local", size="64Mi", retain=True)


# ---------------------------------------------------------------------------------------- files on the machines

def data_dir(app, volume):
    return f"{VROOT}/{app}/{volume}"


def listing(machine, app, volume):
    """[(path, bytes)] of the files below the volume's data directory, on that machine."""
    out = live.mx(machine, "sh", "-c", f"find {data_dir(app, volume)} -type f -printf '%p %s\\n' 2>/dev/null",
                  check=False, timeout=30)
    rows = []
    for line in out.splitlines():
        path, size = line.rsplit(" ", 1)
        rows.append((path, int(size)))
    return sorted(rows)


def sha_of(machine, path):
    out = live.mx(machine, "sha256sum", path, check=False, timeout=30).split()
    return out[0] if out else None


def state_of(client, volume_id):
    """[state, message] of ``volumes.get``, or ["NotFound", None]."""
    try:
        v = client.volumes.get(volume_id)
        return [v.state, v.message]
    except NotFoundError:
        return ["NotFound", None]


def machine_disk(c):
    return {m.id: m.resources.allocated.disk for m in c.machines.list()}


# ---------------------------------------------------------------------------------------- one poll

def sdk_poll(client, expected):
    out = {"list_retained": None, "list_all": None, "get": {}}
    try:
        out["leader_id"] = client.status().leader_id
    except Exception as e:  # noqa: BLE001
        out["leader_id"] = f"{type(e).__name__}: {e}"[:120]
    try:
        out["list_retained"] = {v.id: [v.state, v.name, v.app_id, v.machine_id, v.message]
                                for v in client.volumes.list(state="retained")}
    except Exception as e:  # noqa: BLE001
        out["list_retained"] = f"{type(e).__name__}: {e}"[:200]
    try:
        out["list_all"] = {v.id: [v.state, v.name, v.app_id, v.machine_id, v.message] for v in client.volumes.list()}
    except Exception as e:  # noqa: BLE001
        out["list_all"] = f"{type(e).__name__}: {e}"[:200]
    for key, exp in expected.items():
        try:
            v = client.volumes.get(exp["id"])
            out["get"][key] = [v.state, v.name, v.app_id, v.machine_id, v.message]
        except NotFoundError as e:
            out["get"][key] = f"NotFoundError: {e}"[:200]
        except Exception as e:  # noqa: BLE001
            out["get"][key] = f"{type(e).__name__}: {e}"[:200]
    return out


def cli_poll(machine, expected):
    out = {"list_retained": None, "get": {}}
    try:
        data = live.cli(machine, "volumes", "--state", "retained")
        out["list_retained"] = {v["volume_id"]: [v["state"], v["name"], v["app_id"], v["machine_id"], v.get("message")]
                                for v in data["items"]}
    except Exception as e:  # noqa: BLE001
        out["list_retained"] = f"{type(e).__name__}: {e}"[:200]
    for key, exp in expected.items():
        try:
            v = live.cli(machine, "volume", "get", exp["id"])
            out["get"][key] = [v["state"], v["name"], v["app_id"], v["machine_id"], v.get("message")]
        except Exception as e:  # noqa: BLE001
            out["get"][key] = f"{type(e).__name__}: {e}"[:300]
    return out


def files_poll(machine, entries):
    return {key: listing(machine, e["app"], e["name"]) for key, e in entries}


class Poller:
    def __init__(self, clients, expected, homes, main_client):
        self.clients = clients          # controller -> Cluster
        self.expected = expected        # key -> {id, name, app, machine}
        self.homes = homes              # machine -> [(key, entry)]
        self.down = set()
        self.k = 0
        self.pool = concurrent.futures.ThreadPoolExecutor(12)
        self.main = main_client

    def once(self, tag=""):
        t_start = now()
        up = [m for m in CONTROLLERS if m not in self.down]
        futs = {}
        for m in up:
            futs[("sdk", m)] = self.pool.submit(sdk_poll, self.clients[m], self.expected)
            futs[("cli", m)] = self.pool.submit(cli_poll, m, self.expected)
        for m, entries in self.homes.items():
            futs[("files", m)] = self.pool.submit(files_poll, m, entries)
        futs[("machines", "")] = self.pool.submit(self._machines, up)
        rec = {"k": self.k, "tag": tag, "t_start": t_start, "up": up, "sdk": {}, "cli": {}, "files": {}}
        for (kind, m), f in futs.items():
            try:
                r = f.result(timeout=120)
            except Exception as e:  # noqa: BLE001
                r = f"{type(e).__name__}: {e}"[:200]
            if kind == "machines":
                rec["machines"] = r
            else:
                rec[kind][m] = r
        rec["t_end"] = now()
        RESULTS["polls"].append(rec)
        self.k += 1
        return rec

    def _machines(self, up):
        out = {}
        try:
            st = self.main.status()
            out["leader_id"] = st.leader_id
            out["quorum_available"] = st.quorum_available
        except Exception as e:  # noqa: BLE001
            out["status_error"] = f"{type(e).__name__}: {e}"[:200]
        try:
            out["disk"] = machine_disk(self.main)
        except Exception as e:  # noqa: BLE001
            out["disk_error"] = f"{type(e).__name__}: {e}"[:200]
        return out


def judge_obs(obs, exp):
    """('ok'|'missing'|'wrong'|'error', detail) for one volume as one call reported it."""
    if obs is None:
        return "error", "no answer"
    if isinstance(obs, str):
        return ("missing" if obs.startswith("NotFound") else "error"), obs
    state, name, app, machine, _msg = obs
    if state == "retained" and name == exp["name"] and app == exp["app"] and machine == exp["machine"]:
        return "ok", None
    return "wrong", obs


def judge_polls(polls, expected):
    """Per volume key and call kind: counts of observations. A list that is an error string counts as error."""
    table = {}
    for rec in polls:
        for iface in ("sdk", "cli"):
            for m, r in rec[iface].items():
                if isinstance(r, str):
                    for key in expected:
                        for kind in ("list_retained", "list_all", "get"):
                            if iface == "cli" and kind == "list_all":
                                continue
                            table.setdefault((key, f"{iface}_{kind}"), []).append((rec["k"], m, "error", r))
                    continue
                for key, exp in expected.items():
                    for kind in ("list_retained", "list_all", "get"):
                        if kind not in r:
                            continue
                        if kind == "get":
                            obs = r["get"].get(key)
                        else:
                            lst = r[kind]
                            obs = lst if isinstance(lst, str) else lst.get(exp["id"], f"NotFoundError: not in {kind}")
                        verdict, detail = judge_obs(obs, exp)
                        table.setdefault((key, f"{iface}_{kind}"), []).append((rec["k"], m, verdict, detail))
    return table


# ---------------------------------------------------------------------------------------- the run

def wait_for(description, fn, timeout=120, every=1.0):
    live.wait_until(description, fn, timeout=timeout, every=every)


def reconstruct(old):
    """The state of a run whose results.json has no ``state`` (its analysis crashed after the polls)."""
    tl = {e["event"]: e for e in old["timeline"]}
    leader, homes = tl["topology"]["leader"], tl["topology"]["homes"]
    host = [c for c in old["checks"] if c["check"].startswith("every pod wrote")][0]
    names = {"a": ("res018-a", "data", "a"), "b": ("res018-b", "data", "b"), "c-drop": ("res018-c", "drop", "c"),
             "c-keep": ("res018-c", "keep", "c")}
    expected = {}
    for e in old["timeline"]:
        if e["event"] == "volume_running":
            app, name, label = names[e["key"]]
            expected[e["key"]] = {"id": e["id"], "name": name, "app": app, "machine": mid(homes[label]),
                                  "path": host["host"][e["key"]]["files"][0][0], "pod_sha256": host["pod"][e["key"]]}
    exp_ret = {k: v for k, v in expected.items() if k != "c-keep"}
    # the restart thread started right after poll 7 had been recorded
    events = {"kill_done": tl["leader_killed"]["t"], "restart_at": old["polls"][7]["t_end"],
              "restart_done": tl["home_restarted"]["t"]}
    return {"exp_ret": exp_ret, "expected": expected, "host": {k: {"machine": host["host"][k]["machine"]} for k in expected},
            "events": events, "hashes_start": tl["hash_start"]["hashes"], "hashes_end": tl["hash_end"]["hashes"],
            "leader": leader, "others": [m for m in ("m4", "m2", "m1") if m != leader], "reconstructed": True}


def resume(path):
    """Analyse the saved polls of ``path`` and do the disposal part on the cluster as that run left it."""
    with open(path) as f:
        RESULTS.update(json.load(f))
    RESULTS["meta"]["resumed_at"] = time.strftime("%H:%M:%S")
    st = RESULTS.get("state") or reconstruct(RESULTS)
    RESULTS["state"] = st
    key = live.api_key()
    clients = {m: Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=key, timeout="8s") for m in CONTROLLERS}
    poller = Poller(clients, {}, {}, clients[[m for m in CONTROLLERS if m != st["leader"]][0]])
    poller.down.add(st["leader"])
    poller.k = len(RESULTS["polls"])
    note("resumed", reconstructed=bool(st.get("reconstructed")))
    analyze(st)
    dispose(clients, st["expected"], st["host"], st["leader"], poller)
    save()
    fails = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    say(f"required checks failed: {len(fails)}")
    sys.exit(1 if fails else 0)


def main():
    if os.environ.get("RES018_RESUME"):
        return resume(os.environ["RES018_RESUME"])
    os.makedirs(OUT, exist_ok=True)
    RESULTS["meta"] = {"prefix": live.PREFIX, "nca_bin": os.environ.get("NCA_BIN", ""), "image": IMAGE,
                       "load_start": open("/proc/loadavg").read().strip(), "kernel": os.uname().release}
    key = live.api_key()
    clients = {m: Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=key, timeout="8s") for m in CONTROLLERS}
    RESULTS["meta"]["binary_sha256"] = {m: live.mx(m, "sha256sum", "/usr/local/bin/nca", check=False).split()[:1]
                                         for m in MACHINES}
    RESULTS["meta"]["version"] = live.mx("m1", "nca", "--version", check=False).strip()

    # ---- topology: the leader and the three homes
    st = clients["m2"].status()
    leader = "m" + str(int(st.leader_id))
    others = [m for m in ("m4", "m2", "m1") if m != leader]
    # the admin client talks to a controller that is never killed
    admin = Cluster(f"https://{live.ip_of(others[1])}:{live.ADMIN_PORT}", api_key=key, timeout="60s")
    home = {"a": "m3", "b": others[0], "c": leader}
    note("topology", leader=leader, voters=st.voter_ids, homes=home,
         leader_is_home_of=[k for k, v in home.items() if v == leader])
    base = machine_disk(admin)
    note("reservation_baseline", disk=base)
    check("no volume before the run", admin.volumes.list() == [], required=False)
    for label, m in home.items():
        admin.machines.label(mid(m), {"res018": label})

    # ---- deploy
    decl_a = app_decl("res018-a", "a", {"/data": vol("data")}, writer(("/data", "data")))
    decl_b = app_decl("res018-b", "b", {"/data": vol("data")}, writer(("/data", "data")))
    decl_c = app_decl("res018-c", "c", {"/keep": vol("keep"), "/drop": vol("drop")},
                      writer(("/keep", "keep"), ("/drop", "drop")))
    dep = admin.deploy(decl_a, decl_b, decl_c)
    dep.wait_ready(timeout="5m")
    note("deployed", revision=admin.status().revision)
    expected = {}
    time.sleep(3)
    vols = {(v.app_id, v.name): v for v in admin.volumes.list()}
    for key_, app_id, vname, label in (("a", "res018-a", "data", "a"), ("b", "res018-b", "data", "b"),
                                       ("c-drop", "res018-c", "drop", "c"), ("c-keep", "res018-c", "keep", "c")):
        v = vols[(app_id, vname)]
        expected[key_] = {"id": v.id, "name": vname, "app": app_id, "machine": mid(home[label])}
        note("volume_running", key=key_, id=v.id, state=v.state, machine=v.machine_id, size_bytes=v.size_bytes,
             type=v.type, backing=v.backing, slot=v.slot)
    pods = {a: admin.apps.pods(a)[0] for a in ("res018-a", "res018-b", "res018-c")}
    check("pods run on their homes, volumes available on the pod's machine",
          all(pods[a].machine_id == mid(home[l]) and pods[a].ready for a, l in
              (("res018-a", "a"), ("res018-b", "b"), ("res018-c", "c")))
          and all(vols[(a, n)].machine_id == mid(home[l]) and vols[(a, n)].state == "available" for a, n, l in
                  (("res018-a", "data", "a"), ("res018-b", "data", "b"), ("res018-c", "keep", "c"),
                   ("res018-c", "drop", "c"))),
          pods={a: [p.machine_id, p.ready] for a, p in pods.items()})

    # ---- hashes: kept from the pods' output and read from the home directories
    logged = {}

    def got_hashes():
        for app_id in ("res018-a", "res018-b", "res018-c"):
            for line in admin.apps.logs(app_id):
                if line.message.startswith("HASH "):
                    _, tag, digest = line.message.split()
                    logged[(app_id, tag)] = digest
        return len(logged) == 4

    wait_for("the four HASH lines", got_hashes, 60, 2)
    host = {}
    for key_, exp in expected.items():
        m = [m for m in MACHINES if mid(m) == exp["machine"]][0]
        files = listing(m, exp["app"], exp["name"])
        host[key_] = {"machine": m, "files": files, "sha256": sha_of(m, files[0][0]) if files else None}
        exp["path"] = files[0][0] if files else None
        exp["pod_sha256"] = logged.get((exp["app"], exp["name"] if exp["app"] == "res018-c" else "data"))
    check("every pod wrote 1 MiB and the host file has the hash the pod printed",
          all(len(h["files"]) == 1 and h["files"][0][1] == SIZE and h["sha256"] == expected[k]["pod_sha256"]
              for k, h in host.items()), host=host, pod={k: e["pod_sha256"] for k, e in expected.items()})
    base_run = machine_disk(admin)
    note("reservation_running", disk=base_run)

    # ---- declaration dropped from an app that stays
    pre = machine_disk(admin)
    dep = admin.deploy(app_decl("res018-c", "c", {"/keep": vol("keep")}, SLEEP))
    dep.wait_ready(timeout="5m")
    t_drop = now()
    seen = []
    for _ in range(6):
        d = {v.name: [v.state, v.machine_id] for v in admin.volumes.list(app_id="res018-c")}
        seen.append({"t": now(), "volumes": d, "disk": machine_disk(admin)})
        time.sleep(2)
    note("declaration_dropped", at=t_drop, before_disk=pre, samples=seen)
    c_drop = state_of(admin, expected["c-drop"]["id"])
    check("dropped declaration: the volume is reported retained, the app stays ready",
          c_drop[0] == "retained" and admin.apps.status("res018-c").ready_pods == 1, state=c_drop[0])

    # ---- remove both apps
    disk_before_removal = machine_disk(admin)
    t_rm = now()
    admin.apps.remove("res018-a")
    admin.apps.remove("res018-b")
    note("apps_removed", at=t_rm, took=round(now() - t_rm, 2), disk_before=disk_before_removal)

    homes = {}
    for key_, exp in expected.items():
        m = [m for m in MACHINES if mid(m) == exp["machine"]][0]
        homes.setdefault(m, []).append((key_, {"app": exp["app"], "name": exp["name"]}))
    # the keep volume is declared and not part of the retained set; only a, b and c-drop are polled for retention
    exp_ret = {k: e for k, e in expected.items() if k != "c-keep"}
    homes_ret = {}
    for m, ents in homes.items():
        ents = [e for e in ents if e[0] != "c-keep"]
        if ents:
            homes_ret[m] = ents
    poller = Poller(clients, exp_ret, homes_ret, clients[others[1]])
    hashes_start = {k: sha_of(host[k]["machine"], expected[k]["path"]) for k in exp_ret}
    note("hash_start", hashes=hashes_start)

    # ---- the polling loop with the two disturbances
    plan = {"kill_after_poll": 1, "restart_after_poll": 7}
    events = {}
    threads = []

    def kill_leader():
        events["kill_at"] = now()
        try:
            lid = poller.main.status().leader_id
        except Exception as e:  # noqa: BLE001
            lid = None
            events["leader_read_error"] = f"{type(e).__name__}: {e}"[:120]
        target = "m" + str(int(lid)) if lid else leader
        events["leader_before_kill"] = lid
        events["killed"] = target
        poller.down.add(target)
        poller.main = clients[[m for m in CONTROLLERS if m not in poller.down][0]]
        live.mx(target, "systemctl", "kill", "-s", "KILL", "nca", check=False)
        live.mx(target, "systemctl", "stop", "nca", check=False)
        active = live.mx(target, "systemctl", "is-active", "nca", check=False).strip()
        events["kill_done"] = now()
        note("leader_killed", machine=target, leader_before_kill=lid, leader_at_start=leader, is_active=active,
             is_home_of=[k_ for k_, m_ in home.items() if m_ == target])

    def restart_home_a():
        events["restart_at"] = now()
        before = live.mx("m3", "systemctl", "show", "-p", "MainPID", "nca", check=False).strip()
        live.mx("m3", "systemctl", "restart", "nca", check=False, timeout=120)
        after = live.mx("m3", "systemctl", "show", "-p", "MainPID", "nca", check=False).strip()
        events["restart_done"] = now()
        note("home_restarted", machine="m3", pid_before=before, pid_after=after)

    t_poll0 = now()
    k = 0
    while True:
        target = t_poll0 + k * POLL_EVERY
        wait = target - now()
        if wait > 0:
            time.sleep(wait)
        rec = poller.once()
        rec["late_s"] = round(rec["t_start"] - target, 2)
        say(f"poll {k} up={rec['up']} took {rec['t_end'] - rec['t_start']:.1f}s late {rec['late_s']}s")
        if k == plan["kill_after_poll"]:
            t = threading.Thread(target=kill_leader)
            t.start()
            threads.append(t)
        if k == plan["restart_after_poll"]:
            t = threading.Thread(target=restart_home_a)
            t.start()
            threads.append(t)
        k += 1
        if "restart_at" in events and rec["t_start"] >= events["restart_at"] + AFTER_RESTART and "restart_done" in events:
            break
    for t in threads:
        t.join()
    hashes_end = {kk: sha_of(host[kk]["machine"], expected[kk]["path"]) for kk in exp_ret}
    note("hash_end", hashes=hashes_end)
    RESULTS["meta"]["load_after_polls"] = open("/proc/loadavg").read().strip()
    save()

    killed = events.get("killed", leader)
    RESULTS["state"] = {"exp_ret": exp_ret, "expected": expected, "host": host, "events": events,
                        "hashes_start": hashes_start, "hashes_end": hashes_end, "leader": killed,
                        "leader_at_start": leader, "others": others}
    save()
    analyze(RESULTS["state"])

    # ---- disposal of one volume whose home is up
    dispose(clients, expected, host, killed, poller)
    save()
    fails = [c for c in RESULTS["checks"] if c["required"] and not c["ok"]]
    say(f"required checks failed: {len(fails)}")
    sys.exit(1 if fails else 0)


def analyze(st):
    """Judge the saved polls. ``st`` is the state kept in results.json."""
    exp_ret, expected, host, events = st["exp_ret"], st["expected"], st["host"], st["events"]
    hashes_start, hashes_end, leader = st["hashes_start"], st["hashes_end"], st["leader"]
    # ---- judge the polls
    table = judge_polls(RESULTS["polls"], exp_ret)
    summary = {}
    for (key_, kind), rows in sorted(table.items()):
        counts = {}
        for _k, _m, verdict, _d in rows:
            counts[verdict] = counts.get(verdict, 0) + 1
        summary[f"{key_}/{kind}"] = counts
    RESULTS["summary"] = summary
    bad = {f"{key_}/{kind}": [r for r in rows if r[2] != "ok"][:6] for (key_, kind), rows in table.items()
           if any(r[2] != "ok" for r in rows)}
    RESULTS["not_ok"] = bad
    for key_ in exp_ret:
        wrong = {kind: [r for r in table.get((key_, kind), []) if r[2] in ("missing", "wrong")]
                 for kind in ("sdk_list_retained", "sdk_list_all", "sdk_get", "cli_list_retained", "cli_get")}
        total = {kind: len(table.get((key_, kind), [])) for kind in wrong}
        check(f"{key_}: reported retained with name, app and home machine in every answer",
              all(not v for v in wrong.values()), required=key_ != "c-drop", observations=total,
              missing_or_wrong={k2: v[:5] for k2, v in wrong.items() if v})
        errors = {kind: len([r for r in table.get((key_, kind), []) if r[2] == "error"]) for kind in wrong}
        check(f"{key_}: calls that answered with an error (not a verdict on the volume)", True, required=False,
              errors=errors)
    n_files_ok = {}
    for key_, exp in exp_ret.items():
        m = host[key_]["machine"]
        n = ok = 0
        for rec in RESULTS["polls"]:
            rows = rec["files"].get(m)
            if isinstance(rows, dict):
                n += 1
                ok += rows.get(key_) == [[exp["path"], SIZE]] or rows.get(key_) == [(exp["path"], SIZE)]
        n_files_ok[key_] = [ok, n]
        check(f"{key_}: the 1 MiB file is in the home machine's data directory at every poll", ok == n and n > 0,
              files_ok=ok, polls=n)
    check("SHA-256 of every file equal at the first and the last poll and to what the pod printed",
          all(hashes_start[k_] == hashes_end[k_] == expected[k_]["pod_sha256"] for k_ in exp_ret),
          start=hashes_start, end=hashes_end, pod={k_: expected[k_]["pod_sha256"] for k_ in exp_ret})
    leaders = []
    for rec in RESULTS["polls"]:
        lid = (rec.get("machines") or {}).get("leader_id")
        if not leaders or leaders[-1][1] != lid:
            leaders.append((rec["k"], lid))
    check("the machine killed was the leader at that moment", events.get("leader_before_kill") == mid(leader),
          leader_before_kill=events.get("leader_before_kill"), killed=mid(leader), leader_at_start=st.get("leader_at_start"))
    settled = [(rec["k"], (rec.get("machines") or {}).get("leader_id")) for rec in RESULTS["polls"] if rec["k"] >= 3]
    check("the leader changed: from the third poll on (15 s) another machine leads",
          bool(settled) and all(l and l != mid(leader) for _, l in settled), leaders=leaders, killed=mid(leader))
    check("the home of a was restarted", "restart_done" in events and events["restart_at"] > events["kill_done"] - 1,
          events=events)
    span = RESULTS["polls"][-1]["t_start"] - events.get("restart_at", 0)
    check("polls cover at least 120 s after the restart", span >= AFTER_RESTART, span=round(span, 1),
          polls=len(RESULTS["polls"]))
    check("poll 5 s apart (latest poll late by less than 2 s)",
          max(r["late_s"] for r in RESULTS["polls"]) < 2.0, required=False,
          max_late=max(r["late_s"] for r in RESULTS["polls"]))
    disk_series = [(r["k"], r["t_start"], (r.get("machines") or {}).get("disk")) for r in RESULTS["polls"]]
    note("reservation_during_polls", first=disk_series[0], last=disk_series[-1])
    save()



def dispose(clients, expected, host, killed, poller):
    """``volumes.remove`` on one retained volume whose home machine is up; sampled every 0.5 s until record and data
    are gone; then the killed leader's daemon is started and a last poll is taken on all three controllers."""
    exp_ret = {k_: e for k_, e in expected.items() if k_ != "c-keep"}
    tkey = "b" if host["b"]["machine"] != killed else "a"
    tgt = expected[tkey]
    t_home = host[tkey]["machine"]
    up = [m for m in CONTROLLERS if m not in poller.down]
    reader = clients[up[0]]
    admin = Cluster(f"https://{live.ip_of(up[1] if len(up) > 1 else up[0])}:{live.ADMIN_PORT}", api_key=live.api_key(),
                    timeout="60s")
    disk_before = machine_disk(admin)
    pre = {"report": state_of(reader, tgt["id"]), "files": len(listing(t_home, tgt["app"], tgt["name"]))}
    samples = []
    t0 = now()
    try:
        admin.volumes.remove(tgt["id"])
        removed_ok, err = True, None
    except Exception as e:  # noqa: BLE001
        removed_ok, err = False, f"{type(e).__name__}: {e}"[:300]
    note("dispose_called", key=tkey, home=t_home, ok=removed_ok, error=err, took=round(now() - t0, 2), before=pre)
    t_record_gone = t_data_gone = None
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        s = {"t": round(now() - t0, 2)}
        try:
            v = reader.volumes.get(tgt["id"])
            s["report"] = [v.state, v.message]
        except NotFoundError:
            s["report"] = "NotFound"
            t_record_gone = t_record_gone if t_record_gone is not None else s["t"]
        except Exception as e:  # noqa: BLE001
            s["report"] = f"{type(e).__name__}: {e}"[:120]
        files = listing(t_home, tgt["app"], tgt["name"])
        s["files"] = len(files)
        if not files and t_data_gone is None:
            t_data_gone = s["t"]
        samples.append(s)
        if t_record_gone is not None and t_data_gone is not None:
            break
        time.sleep(0.5)
    states = []
    for s in samples:
        rep = json.dumps(s["report"])
        if not states or states[-1][0] != (rep, s["files"]):
            states.append(((rep, s["files"]), s["t"]))
    note("dispose_samples", record_gone=t_record_gone, data_gone=t_data_gone, transitions=[[list(a), t] for a, t in states])
    RESULTS["dispose_samples"] = samples
    left = live.mx(t_home, "sh", "-c", f"find {VROOT}/{tgt['app']} 2>&1", check=False).split()
    after_list = {v.id: [v.state, v.app_id, v.name] for v in reader.volumes.list()}
    note("after_dispose", disk_before=disk_before, disk_after=machine_disk(admin), list=after_list, leftover=left)
    rest = [k_ for k_ in exp_ret if k_ != tkey]
    others_ok = {}
    for k_ in rest:
        e = expected[k_]
        st_ = state_of(reader, e["id"])
        files = listing(host[k_]["machine"], e["app"], e["name"])
        others_ok[k_] = [st_[0], len(files), sha_of(host[k_]["machine"], e["path"]) == e["pod_sha256"]]
    check(f"disposal of {tkey}: the call returned, record and data both gone within 120 s",
          removed_ok and t_record_gone is not None and t_data_gone is not None,
          record_gone_s=t_record_gone, data_gone_s=t_data_gone, error=err)
    check(f"disposal of {tkey}: the other two stay retained with their data and hash", all(
        o == ["retained", 1, True] for o in others_ok.values()), others=others_ok)
    # the killed leader's daemon comes back; a last poll on all three controllers
    live.mx(killed, "systemctl", "start", "nca", check=False)
    try:
        live.wait_until("leader daemon back", lambda: clients[killed].status().quorum_available, timeout=120, every=3)
    except Exception as e:  # noqa: BLE001
        note("leader_back_failed", error=str(e)[:200])
    poller.down.discard(killed)
    poller.expected = {k_: expected[k_] for k_ in rest}
    poller.homes = {}
    for k_ in rest:
        poller.homes.setdefault(host[k_]["machine"], []).append((k_, {"app": expected[k_]["app"], "name": expected[k_]["name"]}))
    time.sleep(10)
    rec = poller.once("after leader restarted")
    table = judge_polls([rec], poller.expected)
    check("after the old leader is back: the two others retained through all three controllers, SDK and CLI",
          all(r[2] == "ok" for rows in table.values() for r in rows) and len(rec["up"]) == 3,
          verdicts={f"{a}/{b_}": [r[2] for r in rows] for (a, b_), rows in table.items()})


if __name__ == "__main__":
    main()
