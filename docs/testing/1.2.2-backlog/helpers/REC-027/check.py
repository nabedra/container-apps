#!/usr/bin/env python3
"""REC-027 on a live fleet (host side). Run after ``fleet.sh up`` and ``fleet.sh push-image rec027:1``: ``check.py OUT_DIR``.

Fleet: m1..m5, nothing enrolled. The check
  1. makes the source cluster: m1 (init) and m2 (controller), the stateless app ``web`` (4 instances, 0.8 CPU each, so
     exactly 2 fit on a machine of 1.75 allocatable CPU: 2 on m1, 2 on m2); then m3 (controller, label
     ``nca-rec027=data``) and the stateful app ``store`` (1 instance, a 64 Mi ``local`` volume, ``requires`` that label);
  2. lists ``docker ps -a`` of m1, m2, m3, takes the backup and the restore authority on m1;
  3. removes m1 and m2 with their data (``docker rm -f -v``, ``docker volume rm``), stops m3;
  4. (m4 and m5 hold no copy of the image before the restore) restores on the fresh m4, measures the first read and the first write, then lets m5 (never enrolled) join as a worker
     as soon as the restored cluster has answered a write, and watches 190 s (3 reschedule delays and more) from the
     moment ``nca init --restore`` returned: pods, machines, volumes through the API every 0.5 s, ``docker ps -a`` of m4 and
     m5 every 1.5 s, ``machines.list()`` and ``machines.get(id)`` through the SDK twice;
  5. shows the way out the specification names: label m5, remove the app ``store`` and declare it again.

Bounds, fixed before the run (the numbers come from the product's configuration as the daemons wrote it, see ``bounds()``):
  * W, the leader wait of the daemon start = max(propose_timeout, 2 * election_timeout_max) of ``/etc/nca/config.json``
    (10 s, ``daemon/src/lib.rs`` ``NodeConfig::default``, ``daemon/src/raft/mod.rs`` ``leader_wait``). Read and write are
    judged from the moment before ``nca init --restore`` was started (the stricter clock; the clock from the return of the
    command is reported too).
  * B, the Ready bound of a stateless instance = reschedule_delay (60 s) + 60 s + S, S = the start time of an instance,
    measured on the healthy source cluster as the time from the creation of its container (``docker inspect .Created``)
    to its ``pod.ready`` event; S is the largest of the four. Each instance is judged from the moment its machine had room
    (the ``machine.ready`` event of that machine); the clocks from the restore and from the join are reported.
No key or secret value is printed or written to OUT_DIR.

Second attempt (on nca-99c364ed, which holds the fix of #310). What changed in this script, and why, fixed before the run:
  * two stateful apps on m3, ``store`` and ``store2`` (a 64 Mi local volume each, both ``requires`` the label), because one
    volume cannot show both forms of the way out: ``store`` is removed (``apps.remove``) and declared again; ``store2`` is
    declared again WITHOUT its volume (the volume leaves the declaration) and then declared again WITH it. The read of the
    restored apps is therefore ["store", "store2", "web"]; the pod, volume-status and docker-ps assertions run for both.
  * the way out is judged against the fixed product's documented answer (docs/api/v3.md: the slot starts with an empty
    volume): the new pod Ready on m5, the volume with an id that is not the old one, ``/data`` holding nothing from before
    the loss (``ls -A /data`` is only ``seen``, written by the app's first start, and the state file reads ``empty``).
    The ``volumes.remove`` step of the first attempt stays only as a fallback when the app's removal does not work.
  * the old m3 (section 6, new): started again after the way out; its requests to the restored cluster, and the restored
    cluster's pods, are watched; then ``nca uninstall --purge``, ``nca install`` and ``nca join`` on it.
EXPECTATIONS written before the run (section 6): the old m3's daemon starts with its own cluster's state (three voters, two
gone), so it has no leader and writes nothing; a request signed by its old CA or its old admin key to the restored cluster
(m4) is refused (TLS verification fails or 401/403, never 2xx), and the restored cluster's new admin key is refused by
m3's own API; ``machines.list()`` of the restored cluster stays [m4, m5] and ``machines.get(m3)`` stays not_found; the
restored cluster's pods keep their ids, machines and Ready flags and its events show nothing of m3; the pods the old m3
goes on running (its store and store2 containers) belong to its own cluster and are only recorded. After the documented
local steps (``nca uninstall --purge``, ``nca install``) ``nca join`` with a new token is accepted and ``machines.list()``
shows a NEW machine id (not 01 to 03) at the address of m3, active, while ``machines.get`` of the old m3 id is still
not_found.
PREDICTIONS for the two negative controls, written before any run of them (both on 99c364ed):
  * ``keep-old-machines.patch`` (the restore does not fence or release the old machines; first attempt's control, rebuilt):
    fails the listing, the not_found, the SDK, the pending-with-no-machine and the pod-message sentences as in the first
    attempt, and now also the volume status (the volume is not marked gone: no "gone" in its message), the way out of both
    forms, and the section 6 sentence that the old m3 is not listed. It does not discriminate the stateless Ready sentence.
  * ``restore-gone-disks.patch`` (``forget_gone_disks`` no longer called by ``volume_removed``, and the volume's message for
    a machine that is gone is the old ``data pinned to unavailable machine ID``): fails the "(wording) ... says the machine is
    gone" assertions of store and store2, and the way out of both forms (declaring again is refused with 409 ``retained host was
    removed``; no new pod, no new volume id, no empty-volume reading). Everything else holds as on the product.
"""
import datetime
import gzip
import json
import os
import secrets as pysecrets
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

P = R.P
OUT = os.path.abspath(sys.argv[1])
os.makedirs(OUT, exist_ok=True)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
RESULTS = []
IMG = f"{R.REGISTRY}/live/rec027:1"
OLD = ["0000000000000001", "0000000000000002", "0000000000000003"]
ID4, ID5 = "0000000000000004", "0000000000000005"
LABEL = ("nca-rec027", "data")
DIAG = bool(os.environ.get("REC027_DIAG"))  # diagnosis of the way out only (see diag_wayout); the check proper runs without it
WATCH = 190.0  # seconds after `nca init --restore` returned: more than 3 reschedule delays (3 x 60 s = 180 s)
SERVE = "mkdir -p /www; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www"
STORE_CMD = ("mkdir -p /www; if [ -f /data/seen ]; then echo had-data > /www/state; else echo empty > /www/state; "
             "touch /data/seen; fi; echo ok > /www/index.html; exec httpd -f -p 8080 -h /www")
WEB = (f'App("web", image={IMG!r}, port=8080, health="/", scale=4, reserved_cpu=0.8, reserved_memory="64Mi", '
       f'stop_timeout="1s", command=["sh", "-c", {SERVE!r}])')
STORE0 = (f'App("store0", image={IMG!r}, port=8080, health="/", scale=1, reserved_cpu=0.02, reserved_memory="64Mi", '
          f'stop_timeout="1s", requires={{{LABEL[0]!r}: {LABEL[1]!r}}}, volumes={{"/data": Volume("data", type="local", size="64Mi", retain=False)}}, '
          f'command=["sh", "-c", {STORE_CMD!r}])')
STORE = (f'App("store", image={IMG!r}, port=8080, health="/", scale=1, reserved_cpu=0.1, reserved_memory="64Mi", '
         f'stop_timeout="1s", requires={{{LABEL[0]!r}: {LABEL[1]!r}}}, volumes={{"/data": Volume("data", type="local", size="64Mi")}}, '
         f'command=["sh", "-c", {STORE_CMD!r}])')


STORE2 = (f'App("store2", image={IMG!r}, port=8080, health="/", scale=1, reserved_cpu=0.02, reserved_memory="64Mi", '
          f'stop_timeout="1s", requires={{{LABEL[0]!r}: {LABEL[1]!r}}}, volumes={{"/data": Volume("data", type="local", size="64Mi")}}, '
          f'command=["sh", "-c", {STORE_CMD!r}])')
STORE2_NOVOL = (f'App("store2", image={IMG!r}, port=8080, health="/", scale=1, reserved_cpu=0.02, reserved_memory="64Mi", '
                f'stop_timeout="1s", requires={{{LABEL[0]!r}: {LABEL[1]!r}}}, command=["sh", "-c", {SERVE!r}])')
APPS = ("store", "store2")


def say(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    say(("PASS " if ok else "FAIL ") + name + (": " + str(detail) if detail != "" else ""))
    return ok


def rel(t, t0):
    return round(t - t0, 2)


def created_epoch(s):
    return datetime.datetime.fromisoformat(s[:26] + "+00:00").timestamp()


def dur(d):
    return d["secs"] + d["nanos"] / 1e9


# ---- the bounds -------------------------------------------------------------------------------------------------

def bounds():
    """W and the reschedule delay, as the daemon of the fresh machine m4 wrote them to /etc/nca/config.json."""
    rc, out, _ = R.mx("m4", "cat", "/etc/nca/config.json")
    cfg = json.loads(out)
    propose, election_max, resched = dur(cfg["propose_timeout"]), dur(cfg["election_timeout_max"]), dur(cfg["reschedule_delay"])
    w = max(propose, 2 * election_max)
    say(f"BOUNDS config of m4: propose_timeout {propose} s, election_timeout_max {election_max} s, reschedule_delay {resched} s "
        f"-> leader wait W = max(propose_timeout, 2 x election_timeout_max) = {w} s; Ready bound B = {resched} + 60 + S (S measured below)")
    return w, resched


# ---- the source cluster -------------------------------------------------------------------------------------------

def ps_table(machines):
    lines = []
    for m in machines:
        for r in R.inner_ps(m):
            lines.append(f"{m}\t{r['name']}\t{r['status']}\t{r['image'][:60]}\t{r['alloc'] or '-'}")
    return "\n".join(lines)


def source():
    key = R.init_cluster("m1", P, "src")
    api = R.Api(R.ip("m1"), key)
    rc, body, t = R.join("m2", "m1", "controller")
    check("m2 joined m1 as a controller", rc == 0, f"{t:.1f} s")
    check("two active machines", R.wait_until("2 active", lambda: R.machines_active(api, 2), 120, 2, say))
    rc, out, err = R.sdk(R.ip("m1"), key, f"d = cluster.deploy({WEB})\nd.wait_ready(timeout='240s')\nprint('ready', d.id)", IMG)
    check("web (4 instances) deployed and ready on m1 and m2", rc == 0 and "ready" in out, (out + err).strip()[-200:])
    rc, body, t = R.join("m3", "m1", "controller")
    check("m3 joined m1 as a controller", rc == 0, f"{t:.1f} s")
    check("three active machines", R.wait_until("3 active", lambda: R.machines_active(api, 3), 120, 2, say))
    voters = lambda: (lambda cs: len(cs["voter_ids"]) == 3 and cs["voter_ids"])(R.nca("m1", "cluster", "status")[1])  # noqa: E731
    check("three voters (the joined controllers are promoted to voters)", R.wait_until("3 voters", voters, 180, 2, say), voters())
    rc, body = R.nca("m1", "machine", "label", OLD[2], f"{LABEL[0]}={LABEL[1]}")
    check(f"m3 labelled {LABEL[0]}={LABEL[1]} (nca machine label)", rc == 0, str(body.get("labels") if isinstance(body, dict) else body))
    rc, out, err = R.sdk(R.ip("m1"), key, f"d = cluster.deploy({STORE})\nd.wait_ready(timeout='240s')\nprint('ready', d.id)", IMG)
    check("store (local volume) deployed and ready", rc == 0 and "ready" in out, (out + err).strip()[-200:])
    rc, out, err = R.sdk(R.ip("m1"), key, f"d = cluster.deploy({STORE2})\nd.wait_ready(timeout='240s')\nprint('ready', d.id)", IMG)
    check("store2 (local volume) deployed and ready", rc == 0 and "ready" in out, (out + err).strip()[-200:])
    if DIAG:
        rc, out, err = R.sdk(R.ip("m1"), key, f"d = cluster.deploy({STORE0})\nd.wait_ready(timeout='240s')\nprint('ready', d.id)", IMG)
        check("DIAG: store0 (a local volume with retain=False) deployed and ready", rc == 0 and "ready" in out, (out + err).strip()[-200:])
    return key, api


def start_times(api):
    """S: per web instance, time from the creation of its container to its pod.ready event (healthy source cluster)."""
    pods = api.items("/v3/apps/web/pods")
    events = api.items("/v3/events")
    ready_ms = {e["data"]["pod_id"]: e["timestamp"] for e in events if e["type"] == "pod.ready" and e.get("app_id") == "web"}
    res = {}
    for p in pods:
        m = "m" + str(int(p["machine_id"]))
        name = f"nca-web-main-{p['slot']}-g{p['generation']}"
        row = [r for r in R.inner_ps(m) if r["name"] == name]
        if not row:
            res[p["id"]] = {"machine": m, "error": f"no container {name}"}
            continue
        created = created_epoch(R.inner(m, "inspect", "-f", "{{.Created}}", row[0]["id"]).strip())
        res[p["id"]] = {"machine": m, "container": name, "created_ms": int(created * 1000), "ready_ms": ready_ms.get(p["id"]),
                        "start_s": round(ready_ms[p["id"]] / 1000 - created, 3) if p["id"] in ready_ms else None}
    return res


# ---- watching ---------------------------------------------------------------------------------------------------

class Loop(threading.Thread):
    """Calls fn() every ``every`` seconds until stop is set; keeps (time, result or {'error': ...}) in .samples."""

    def __init__(self, fn, every):
        super().__init__(daemon=True)
        self.fn, self.every, self.samples, self.stop_ev = fn, every, [], threading.Event()

    def run(self):
        while not self.stop_ev.is_set():
            t = time.time()
            try:
                self.samples.append((t, self.fn()))
            except Exception as e:  # noqa: BLE001
                self.samples.append((t, {"error": repr(e)[:160]}))
            self.stop_ev.wait(self.every)

    def stop(self):
        self.stop_ev.set()
        self.join(10)


def pod_row(p):
    return [p["id"], p.get("machine_id"), p.get("state"), bool(p.get("ready")), p.get("message")]


def main():
    say(f"START {time.strftime('%Y-%m-%d %H:%M:%S')} load {R.load()} commit {os.popen('git rev-parse HEAD').read().strip()}")
    rc, out, _ = R.mx("m1", "sh", "-c", "sha256sum /usr/local/bin/nca; nca --version")
    say("BINARY", out.decode().strip().replace("\n", " | "))
    W, resched = bounds()

    # ---- 1. source
    key_src, api_src = source()
    st = start_times(api_src)
    say("START TIMES (healthy cluster, container created -> pod.ready event):", json.dumps(st, sort_keys=True))
    starts = [v["start_s"] for v in st.values() if v.get("start_s") is not None]
    check("start time measured for the 4 instances", len(starts) == 4, f"{sorted(starts)} s")
    S = max(starts) if starts else 5.0
    B = resched + 60 + S
    say(f"BOUND Ready: B = {resched} + 60 + S = {B:.2f} s (S = {S:.3f} s, the largest of the four); leader wait W = {W} s")

    # ---- 2. docker ps before the backup
    table = ps_table(["m1", "m2", "m3"])
    open(os.path.join(OUT, "docker-ps-before-backup.txt"), "w").write("machine\tname\tstatus\timage\tnca.alloc\n" + table + "\n")
    say("DOCKER PS before the backup (docker ps -a in the inner Docker of each machine):\n" + table)
    rows = {m: R.inner_ps(m) for m in ("m1", "m2", "m3")}
    on = lambda m, app: [r for r in rows[m] if r["alloc"].startswith(app + "/")]  # noqa: E731
    check("docker ps: 2 web containers on m1, 2 on m2, none on m3", len(on("m1", "web")) == 2 and len(on("m2", "web")) == 2 and not on("m3", "web"),
          {m: len(on(m, "web")) for m in rows})
    check("docker ps: the store and store2 containers on m3, not on m1 or m2", len(on("m3", "store")) == 1 and len(on("m3", "store2")) == 1
          and not on("m1", "store") and not on("m2", "store") and not on("m1", "store2") and not on("m2", "store2"))
    for app in APPS:
        R.inner("m3", "exec", f"nca-{app}-main-0-g1", "sh", "-c", "echo before-loss > /data/marker")
        state = R.inner("m3", "exec", f"nca-{app}-main-0-g1", "cat", "/www/state").strip()
        ls = R.inner("m3", "exec", f"nca-{app}-main-0-g1", "ls", "-A", "/data").split()
        check(f"{app}'s first start sees an empty volume; /data now holds marker and seen", state == "empty" and sorted(ls) == ["marker", "seen"], f"{state} {ls}")
    vol_before = {app: [v["volume_id"] for v in api_src.items("/v3/volumes") if v.get("app_id") == app] for app in APPS}
    say("VOLUME IDS on the source cluster:", vol_before)
    rc, out, err = R.sdk(R.ip("m1"), key_src, "print(json.dumps([m.id for m in cluster.machines.list()]))")
    say("SOURCE machines.list():", out.strip())
    rcs, cs = R.nca("m1", "cluster", "status")
    check("three voters at the backup", isinstance(cs, dict) and len(cs.get("voter_ids", [])) == 3, cs.get("voter_ids") if isinstance(cs, dict) else cs)
    img_src = {p["image"] for p in api_src.items("/v3/apps/web/pods")}
    pre_images = {m: R.inner(m, "images", "--format", "{{.Repository}}:{{.Tag}}").split() for m in ("m4", "m5")}
    say("IMAGES on m4 and m5 before the restore:", pre_images, "| the web image of the source:", sorted(img_src))
    check("m4 and m5 hold no copy of the rec027 image before the restore (only the old machines pulled it)",
          not any("rec027" in i for v in pre_images.values() for i in v))
    b = R.backup("m1", "src")
    say(f"BACKUP rc {b['rc_backup']}/{b['rc_authority']}, {b['took']:.1f} s, backup {b['db']['bytes']} bytes, authority {b['authority']['bytes']} bytes sha256 {b['authority']['sha256']}")
    check("backup and restore authority taken, printed authority sha256 equals the file's",
          b["rc_backup"] == 0 and b["rc_authority"] == 0 and b["authority_printed_ok"])
    # a write after the backup is not needed by this record; none is made.

    # ---- 3. the loss
    t_loss = time.time()
    for m in ("m1", "m2"):
        R.run(["docker", "rm", "-f", "-v", R.ctr(m)])
        R.run(["docker", "volume", "rm", "-f", f"{R.ctr(m)}-docker"])
    R.run(["docker", "stop", "-t", "30", R.ctr("m3")])
    left = R.run(["docker", "ps", "-a", "--format", "{{.Names}} {{.Status}}", "--filter", f"name={P}-m"])[1].decode()
    vols = R.run(["docker", "volume", "ls", "-q", "--filter", f"name={P}-m"])[1].decode().split()
    say(f"LOSS m1, m2 removed with their volumes, m3 stopped ({time.time() - t_loss:.1f} s). containers now:\n{left.strip()}\nvolumes now: {vols}")
    check("m1 and m2 are gone with their data, m3 is stopped",
          not any(f"{P}-m1" in l.split()[0] or f"{P}-m2" in l.split()[0] for l in left.splitlines() if l.strip())
          and not any(v in (f"{P}-m1-docker", f"{P}-m2-docker") for v in vols)
          and any(l.startswith(f"{P}-m3 ") and "Exited" in l for l in left.splitlines()), left.strip().replace("\n", " | "))

    # ---- 4. restore on m4, with the watchers already running
    ps_loop = Loop(lambda: {m: [[r["name"], r["status"], r["alloc"], r["image"][-20:]] for r in R.inner_ps(m)] for m in ("m4", "m5")}, 1.5)
    ps_loop.start()
    say(f"RESTORE start, load {R.load()}")
    r = R.restore("m4", b, f"{P}-restored", "restored")
    t0, t_end = r["t_start"], r["t_end"]
    say(f"RESTORE nca init --restore rc {r['rc']}, {t_end - t0:.2f} s; result keys {sorted(r['body']) if isinstance(r['body'], dict) else r['body']}; new key received: {bool(r['key'])}")
    if not check("nca init --restore on the fresh m4 exits 0 and prints a new admin key", r["rc"] == 0 and bool(r["key"]), r["stderr"][-200:] if r["rc"] else f"{t_end - t0:.2f} s"):
        return finish(ps_loop)
    new = R.Api(R.ip("m4"), r["key"])
    probe = pysecrets.token_hex(16)

    def read():
        apps = new.get("/v3/apps", timeout=5)
        return sorted(a["id"] for a in apps["items"])

    def write():
        st, body = new.call("PUT", "/v3/secrets/rec027-probe", body={"value": probe}, timeout=10)
        if st not in (200, 201):
            raise RuntimeError(f"PUT -> {st} {str(body)[:80]}")
        return st

    def first(fn):
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                res = fn()
                return time.time(), res
            except Exception as e:  # noqa: BLE001
                last = repr(e)[:100]
                time.sleep(0.05)
        say("TIMEOUT first success:", last)
        return None, None
    t_read, apps_listed = first(read)
    t_write, _ = first(write)
    if t_read:
        say(f"FIRST READ  {rel(t_read, t0)} s after the start of nca init --restore, {rel(t_read, t_end)} s after it returned; apps listed {apps_listed}")
    if t_write:
        say(f"FIRST WRITE {rel(t_write, t0)} s after the start of nca init --restore, {rel(t_write, t_end)} s after it returned")
    check(f"first successful read within the leader wait W = {W} s of the start of the restored daemon",
          bool(t_read) and t_read - t0 <= W, f"{rel(t_read, t0)} s from the start of init --restore, {rel(t_read, t_end)} s from its return" if t_read else "no read")
    check("the read lists the restored apps web, store and store2", apps_listed == ["store", "store2", "web"], apps_listed)
    check(f"first successful write within the leader wait W = {W} s of the start of the restored daemon",
          bool(t_write) and t_write - t0 <= W, f"{rel(t_write, t0)} s from the start of init --restore, {rel(t_write, t_end)} s from its return" if t_write else "no write")

    def poll():
        d = {"web": [pod_row(p) for p in new.items("/v3/apps/web/pods")], "store": [pod_row(p) for p in new.items("/v3/apps/store/pods")],
             "store2": [pod_row(p) for p in new.items("/v3/apps/store2/pods")],
             "machines": sorted(m["id"] + ":" + m["state"] for m in new.items("/v3/machines")),
             "volumes": [[v.get("volume_id"), v.get("app_id"), v.get("state"), v.get("machine_id"), v.get("message")] for v in new.items("/v3/volumes")]}
        return d
    poll_loop = Loop(poll, 0.5)
    poll_loop.start()
    get_loop = Loop(lambda: {i: new.call("GET", f"/v3/machines/{i}")[0:2] for i in OLD}, 2.0)
    get_loop.start()
    # m5 joins when the restore is done: the restored cluster has answered a read and a write
    t_join0 = time.time()
    rc, body, took = R.join("m5", "m4", "worker")
    t_join1 = time.time()
    say(f"JOIN m5 as a worker of the restored cluster rc {rc}, {took:.1f} s, started {rel(t_join0, t0)} s after the start of the restore; load {R.load()}")
    check("m5 joined the restored cluster with a new join token", rc == 0, str(body)[:100])

    # wait for the 4 web instances (or the watch window)
    def web_ready():
        s = poll_loop.samples[-1][1] if poll_loop.samples else None
        return s and "web" in s and len([p for p in s["web"] if p[3] and p[1] in (ID4, ID5)]) == 4
    R.wait_until("4 web instances ready on m4 and m5", web_ready, WATCH, 0.5)
    say(f"WEB READY? {web_ready() is True} at {rel(time.time(), t_end)} s after the restore returned, load {R.load()}")
    key_new = r["key"]
    code_sdk = ("out = {'list': [m.id for m in cluster.machines.list()], 'get': {}}\n"
                f"for i in {OLD!r}:\n"
                "    try:\n        cluster.machines.get(i)\n        out['get'][i] = 'found'\n"
                "    except nca_sdk.NotFoundError as e:\n        out['get'][i] = 'not_found'\n"
                "    except Exception as e:\n        out['get'][i] = type(e).__name__\n"
                "print(json.dumps(out))")
    sdk_runs = []
    rc, out, err = R.sdk(R.ip("m4"), key_new, code_sdk)
    sdk_runs.append((time.time(), out.strip() or err.strip()[-200:]))
    say(f"SDK at +{rel(time.time(), t_end)} s:", sdk_runs[-1][1])
    # keep watching until WATCH seconds after the restore returned
    while time.time() < t_end + WATCH:
        time.sleep(0.5)
    rc, out, err = R.sdk(R.ip("m4"), key_new, code_sdk)
    sdk_runs.append((time.time(), out.strip() or err.strip()[-200:]))
    say(f"SDK at +{rel(time.time(), t_end)} s:", sdk_runs[-1][1])
    t_watch_end = time.time()
    for lp in (poll_loop, get_loop, ps_loop):
        lp.stop()
    say(f"WATCH ended {rel(t_watch_end, t_end)} s after the restore returned ({(t_watch_end - t_end) / resched:.2f} reschedule delays); load {R.load()}")

    # ---- judge
    events = new.items("/v3/events")
    json.dump(events, open(os.path.join(OUT, "events.json"), "w"), indent=0)
    ev = lambda typ, **kw: [e for e in events if e["type"] == typ and all(e.get(k) == v for k, v in kw.items())]  # noqa: E731
    room = {}
    for mid in (ID4, ID5):
        e = ev("machine.ready", machine_id=mid) or ev("machine.joined", machine_id=mid)
        room[mid] = e[0]["timestamp"] / 1000 if e else None
    say("ROOM (machine.ready events):", {k: (rel(v, t0) if v else None) for k, v in room.items()}, "seconds after the start of the restore")
    sched = {e["data"]["pod_id"]: e for e in events if e["type"] == "pod.scheduled" and e.get("app_id") == "web"}
    readyev = {e["data"]["pod_id"]: e for e in events if e["type"] == "pod.ready" and e.get("app_id") == "web" and e["timestamp"] / 1000 >= t0}
    final = poll_loop.samples[-1][1]
    web_final = final["web"] if "web" in final else []
    per = {}
    for pid, e in sorted(readyev.items()):
        mach = e["machine_id"]
        t_ready = e["timestamp"] / 1000
        per[pid] = {"machine": mach, "scheduled_s": rel(sched[pid]["timestamp"] / 1000, t0) if pid in sched else None,
                    "ready_s_from_restore_start": rel(t_ready, t0), "ready_s_from_restore_return": rel(t_ready, t_end),
                    "ready_s_from_room": rel(t_ready, room[mach]) if room.get(mach) else None,
                    "ready_s_from_join_return": rel(t_ready, t_join1) if mach == ID5 else None}
    say("INSTANCES (pod.ready events after the restore):", json.dumps(per, sort_keys=True))
    first_seen = {}
    for t, s in poll_loop.samples:
        for p in s.get("web", []):
            if p[3] and p[0] not in first_seen:
                first_seen[p[0]] = rel(t, t_end)
    say("POLL first sample with ready=true, seconds after the restore returned:", json.dumps(first_seen, sort_keys=True))
    ready_final = [p for p in web_final if p[3] and p[1] in (ID4, ID5)]
    check("the 4 stateless instances are Ready on m4 and m5 (none on m1 to m3)", len(ready_final) == 4 and len(web_final) == 4,
          [(p[0], p[1], p[2]) for p in web_final])
    check("the 4 instances use both m4 and m5 (2 and 2: m4 had room for 2 only, the other 2 waited for m5)",
          sorted(p[1] for p in ready_final) == [ID4, ID4, ID5, ID5], sorted(p[1] for p in ready_final))
    worst = max((v["ready_s_from_room"] for v in per.values() if v["ready_s_from_room"] is not None), default=None)
    check(f"each instance Ready within B = {B:.1f} s of the moment its machine had room", len(per) == 4 and all(
        v["ready_s_from_room"] is not None and v["ready_s_from_room"] <= B for v in per.values()), f"slowest {worst} s")
    never = [p for p in poll_loop.samples if "web" in p[1] and any(x[1] in OLD for x in p[1]["web"])]
    check("no web instance was ever assigned to m1, m2 or m3 in the restored cluster", not never, f"{len(poll_loop.samples)} samples")

    listed = set()
    n_ok = 0
    for t, s in poll_loop.samples:
        if "machines" in s:
            n_ok += 1
            listed |= {x.split(":")[0] for x in s["machines"]}
    say(f"MACHINES listed in {n_ok} polls (every 0.5 s from the first read):", sorted(listed))
    check("machines.list() (raw /v3/machines, every poll) shows none of m1 to m3", n_ok > 100 and not (listed & set(OLD)), f"{n_ok} samples, ids seen {sorted(listed)}")
    gets = {i: set() for i in OLD}
    for t, s in get_loop.samples:
        for i, v in s.items():
            if i in gets:
                gets[i].add((v[0], (v[1].get("error", {}) or {}).get("code") if isinstance(v[1], dict) else str(v[1])[:30]))
    say("GET /v3/machines/ID:", {i: sorted(map(str, v)) for i, v in gets.items()})
    check("GET /v3/machines/{id} of each of m1 to m3 is 404 not_found at every sample", all(v == {(404, "not_found")} for v in gets.values()) and len(get_loop.samples) > 50,
          f"{len(get_loop.samples)} samples")
    for t, txt in sdk_runs:
        try:
            d = json.loads(txt)
        except ValueError:
            d = None
        check(f"SDK at +{rel(t, t_end)} s: machines.list() has none of m1 to m3 and machines.get(id) raises NotFoundError for each",
              bool(d) and not (set(d["list"]) & set(OLD)) and all(v == "not_found" for v in d["get"].values()) and len(d["get"]) == 3, txt[:200])

    # stateful
    for app in APPS:
        store_msgs, store_states, vol_states = {}, set(), {}
        for t, s in poll_loop.samples:
            for p in s.get(app, []):
                store_states.add((p[1], p[2], p[3]))
                store_msgs[p[4]] = store_msgs.get(p[4], 0) + 1
            for v in s.get("volumes", []):
                if v[1] == app:
                    vol_states[(v[2], v[3], v[4])] = vol_states.get((v[2], v[3], v[4]), 0) + 1
        say(f"{app.upper()} pod (machine_id, state, ready) seen:", sorted(map(str, store_states)))
        say(f"{app.upper()} pod messages:", json.dumps(store_msgs, indent=1))
        say(f"{app.upper()} volume status (state, machine_id, message):", json.dumps({str(k): v for k, v in vol_states.items()}, indent=1))
        n_store = len([1 for t, s in poll_loop.samples if s.get(app)])
        check(f"{app}: the stateful instance reads pending with no machine at every poll", n_store > 100 and store_states == {(None, "pending", False)}, f"{n_store} polls, {sorted(map(str, store_states))}")
        msgs = " ".join(str(m) for m in store_msgs)
        check(f"{app}: the pod's message says that the data of its volume was on machine 0000000000000003, which is gone", OLD[2] in msgs and "gone" in msgs, list(store_msgs)[:2])
        vk = list(vol_states)
        check(f"{app}: the volume's status names the machine that is gone (machine_id and message hold 0000000000000003)", bool(vk) and all(k[1] == OLD[2] and OLD[2] in str(k[2]) for k in vk),
              [list(k) for k in vk])
        check(f"{app}: (wording) the volume's message says the machine is gone", bool(vk) and all("gone" in str(k[2]) for k in vk), [k[2] for k in vk])
    vol_gone = {}
    for t, s in reversed(poll_loop.samples):
        if "volumes" in s:
            vol_gone = {app: [v[0] for v in s["volumes"] if v[1] == app] for app in APPS}
            break
    say("VOLUME IDS at the end of the watch (the data of m3):", vol_gone)
    pre = [(t, s) for t, s in ps_loop.samples if "error" not in s]
    store_rows = [(m, row) for t, s in pre for m, rows in s.items() for row in rows if row[2].startswith("store/") or "store" in row[0]]
    web_rows = {row[0] for t, s in pre for m, rows in s.items() for row in rows if row[2].startswith("web/")}
    say(f"DOCKER PS -a on m4 and m5: {len(pre)} samples ({len(ps_loop.samples) - len(pre)} failed) from {rel(pre[0][0], t0)} s to {rel(pre[-1][0], t0)} s after the start of the restore; web containers seen {sorted(web_rows)}")
    check("no container of the stateful app on m4 or m5 at any of the docker ps -a samples", len(pre) > 100 and not store_rows, f"{len(pre)} samples, {len(store_rows)} rows")
    now_img = {m: sorted({row["image"] for row in R.inner_ps(m) if row["alloc"].startswith("web/")}) for m in ("m4", "m5")}
    say("IMAGES of the web containers now on m4 and m5:", now_img)
    check("the web containers of m4 and m5 run the image digest the old machines pulled (pulled by m4 and m5 from the fixture registry)",
          all(v and set(v) == img_src for v in now_img.values()), now_img)
    json.dump({"ps": [(round(t - t0, 2), s) for t, s in ps_loop.samples], "t0": t0}, gzip.open(os.path.join(OUT, "docker-ps-m4-m5.json.gz"), "wt"))
    json.dump({"polls": [(round(t - t0, 2), s) for t, s in poll_loop.samples], "gets": [(round(t - t0, 2), s) for t, s in get_loop.samples]},
              gzip.open(os.path.join(OUT, "polls.json.gz"), "wt"))

    # ---- 5. the way out
    old_ids = {app: sorted(set(vol_before.get(app, [])) | set(vol_gone.get(app, []))) for app in APPS}
    check("the volume ids of the slots are the same before the loss and after the restore", all(vol_before[a] == vol_gone[a] and len(vol_gone[a]) == 1 for a in APPS), [vol_before, vol_gone])
    wayout(new, key_new, old_ids)
    if DIAG:
        diag_wayout(new, key_new)
    try:
        old_m3(new, key_new, key_src)
    except Exception:  # noqa: BLE001
        import traceback
        say("EXCEPTION in section 6 " + traceback.format_exc()[-1500:])
        check("section 6 (old m3) ran to its end without an exception", False, "see EXCEPTION above")
    results = {"W": W, "B": B, "S": S, "t_read_from_start": rel(t_read, t0) if t_read else None, "t_write_from_start": rel(t_write, t0) if t_write else None,
               "t_read_from_return": rel(t_read, t_end) if t_read else None, "t_write_from_return": rel(t_write, t_end) if t_write else None,
               "restore_command_s": round(t_end - t0, 2), "instances": per, "room_s_from_start": {k: (rel(v, t0) if v else None) for k, v in room.items()},
               "join_s_from_start": [rel(t_join0, t0), rel(t_join1, t0)], "start_times": st}
    json.dump(results, open(os.path.join(OUT, "numbers.json"), "w"), indent=1, sort_keys=True)
    return finish(None)


def up():
    return R.run(["uptime"])[1].decode().strip()


def current_container(m, app):
    """The newest running container of ``app`` on machine ``m``."""
    rows = sorted((r for r in R.inner_ps(m) if r["alloc"].startswith(app + "/") and r["status"].startswith("Up")), key=lambda r: r["name"])
    return rows[-1] if rows else None


def verify_fresh(new, app, old_vols, form):
    """After the way out: the app's pod is Ready on m5 (a machine of the restored cluster) with an EMPTY volume and a NEW volume id."""
    pods = new.items(f"/v3/apps/{app}/pods") if [a for a in new.items("/v3/apps") if a["id"] == app] else []
    vols = [v for v in new.items("/v3/volumes") if v.get("app_id") == app]
    say(f"{app.upper()} after the way out ({form}): pods", [pod_row(p) for p in pods], "volumes", [[v["volume_id"], v["state"], v["machine_id"], v.get("message")] for v in vols])
    check(f"{app}: after the way out the pod is ready on m5, a machine of the restored cluster", len(pods) == 1 and pods[0].get("machine_id") == ID5 and bool(pods[0].get("ready")),
          [pod_row(p) for p in pods])
    check(f"{app}: the volume has a new id (not the one of the lost data) and lives on m5, not pending, retained or deleting",
          len(vols) == 1 and vols[0]["volume_id"] not in old_vols and vols[0]["machine_id"] == ID5 and vols[0]["state"] not in ("pending", "retained", "deleting"),
          [[v["volume_id"], v["state"], v["machine_id"]] for v in vols] + ["old", old_vols])
    row = current_container("m5", app)
    if row:
        state = R.inner("m5", "exec", row["id"], "cat", "/www/state").strip()
        ls = R.inner("m5", "exec", row["id"], "ls", "-A", "/data").split()
        say(f"{app.upper()} on m5: container {row['name']} {row['status']}; /www/state {state!r}; ls -A /data {ls}")
        check(f"{app}: the volume is EMPTY: first-start marker `empty`, and /data holds only `seen` (no `marker` from before the loss)", state == "empty" and ls == ["seen"], f"state {state}, /data {ls}")
    else:
        check(f"{app}: the volume is EMPTY", False, "no running container of the app on m5")


def wayout_b(new, key_new, old_ids):
    """Second form: the volume leaves the declaration of store2 (the app is declared again without it), then the app is declared again with it."""
    say(f"WAY OUT, second form: store2 declared again without its volume, then with it; {up()}")
    t = time.time()
    rc, out, err = R.sdk(R.ip("m4"), key_new, f"d = cluster.deploy({STORE2_NOVOL})\nd.wait_ready(timeout='120s')\nprint('ready', d.id)", IMG)
    last = (out + err).strip().splitlines()[-1][:230] if (out + err).strip() else ""
    check("store2 declared again without its volume is accepted and Ready", rc == 0 and "ready" in out, f"{time.time() - t:.1f} s; {last}")
    say("STORE2 volumes after the declaration without the volume:", [[v["volume_id"], v["state"], v["machine_id"], v.get("message")] for v in new.items("/v3/volumes") if v.get("app_id") == "store2"])
    t = time.time()
    rc, out, err = R.sdk(R.ip("m4"), key_new, f"d = cluster.deploy({STORE2})\nd.wait_ready(timeout='120s')\nprint('ready', d.id)", IMG)
    last = (out + err).strip().splitlines()[-1][:230] if (out + err).strip() else ""
    check("way out, second form: declaring store2 again with its volume is accepted and starts it (Ready within 120 s)", rc == 0 and "ready" in out, f"{time.time() - t:.1f} s; {last}")
    verify_fresh(new, "store2", old_ids["store2"], "second form")


def wayout(new, key_new, old_ids):
    say(f"WAY OUT: label m5, remove the app store, declare it again; {up()}")
    rc, out, err = R.sdk(R.ip("m4"), key_new, f"cluster.machines.label({ID5!r}, {{{LABEL[0]!r}: {LABEL[1]!r}}})\nprint('labelled')")
    check("m5 labelled nca-rec027=data (machines.label)", rc == 0 and "labelled" in out, (out + err).strip()[-150:])
    rc, out, err = R.sdk(R.ip("m4"), key_new, "cluster.apps.remove('store')\nprint('removed')")
    check("the app store removed (apps.remove)", rc == 0 and "removed" in out, (out + err).strip()[-150:])

    time.sleep(3)
    vols = [v for v in new.items("/v3/volumes") if v.get("app_id") == "store"]
    say("STORE volume right after the app was removed:", [[v["volume_id"], v["state"], v["machine_id"], v.get("message")] for v in vols])
    # W2, the way out as the specification words it: the app is removed, now declare it again.
    t = time.time()
    code = f"d = cluster.deploy({STORE})\nd.wait_ready(timeout='120s')\nprint('ready', d.id)"
    rc, out, err = R.sdk(R.ip("m4"), key_new, code, IMG)
    last = (out + err).strip().splitlines()[-1][:230] if (out + err).strip() else ""
    ok2 = rc == 0 and "ready" in out
    check("way out as worded: after the removal of the app, declaring it again starts it (Ready within 120 s)", ok2, f"{time.time() - t:.1f} s; {last}")
    if not ok2:
        # W3: remove the volume (the retained volume the app removal left), then declare again.
        ids = [v["volume_id"] for v in vols]
        rc, out, err = R.sdk(R.ip("m4"), key_new, f"for v in {ids!r}:\n    cluster.volumes.remove(v)\nprint('volume removed')")
        check("the stale volume removed (volumes.remove)", rc == 0 and "volume removed" in out, (out + err).strip()[-200:])
        time.sleep(3)
        say("STORE volumes after volumes.remove:", [[v["volume_id"], v["state"], v["machine_id"]] for v in new.items("/v3/volumes") if v.get("app_id") == "store"])
        t = time.time()
        rc, out, err = R.sdk(R.ip("m4"), key_new, code.replace("120s", "240s"), IMG)
        last = (out + err).strip().splitlines()[-1][:230] if (out + err).strip() else ""
        check("after the volume was removed, declaring the app again starts it (Ready)", rc == 0 and "ready" in out, f"{time.time() - t:.1f} s; {last}")
    verify_fresh(new, "store", old_ids["store"], "first form: app removed, declared again")
    wayout_b(new, key_new, old_ids)


def snap(new):
    """The restored cluster as m4 and m5 show it: machines, the pods of every app, the containers of the inner Dockers, the events."""
    present = {a["id"] for a in new.items("/v3/apps")}  # an app that is not declared (a control whose way out failed) has no pods to read
    pods = {app: sorted((p["id"], str(p.get("machine_id")), p.get("state"), bool(p.get("ready"))) for p in (new.items(f"/v3/apps/{app}/pods") if app in present else []))
            for app in ("web", "store", "store2")}
    ps = {m: sorted((r["name"], r["status"].split()[0]) for r in R.inner_ps(m)) for m in ("m4", "m5")}
    return {"machines": sorted(m["id"] + ":" + m["state"] for m in new.items("/v3/machines")), "pods": pods, "ps": ps,
            "events": {json.dumps(e, sort_keys=True) for e in new.items("/v3/events")}}


def probe_outcome(fn):
    try:
        st, body = fn()
        return f"http {st}", st
    except Exception as e:  # noqa: BLE001
        return "error " + type(e).__name__ + ": " + str(e)[:110], None


def curl_probe(url, tls, with_ca, insecure=False):
    cmd = ["curl", "-sS", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "10", "--cert", f"{tls}/cert.pem", "--key", f"{tls}/key.pem"]
    cmd += ["-k"] if insecure else ["--cacert", with_ca]
    rc, out, err = R.run(cmd + [url], timeout=30)
    code = out.decode().strip()
    return f"curl exit {rc}, http {code}" + (f", {err.decode().strip()[:110]}" if err else ""), rc, code


def old_m3(new, key_new, key_old):
    """Section 6: the old m3 started again after the restore, then enrolled again by the documented local steps."""
    say(f"SECTION 6: the old m3 is started again; {up()}")
    tls = os.path.join(R.WORK, "m3-tls")
    R.run(["rm", "-rf", tls])
    rc, _, err = R.run(["docker", "cp", f"{R.ctr('m3')}:/var/lib/nca/tls", tls])
    files = sorted(os.listdir(tls)) if rc == 0 else []
    say(f"m3 tls dir copied (rc {rc}), files: {files}")
    os.system(f"chmod -R go-rwx '{tls}' 2>/dev/null")
    tls_ok = all(f in files for f in ("ca.pem", "cert.pem", "key.pem"))
    before = snap(new)
    say("BEFORE the start of m3: machines", before["machines"], "| pods", json.dumps(before["pods"]), f"| {up()}")
    t_start = time.time()
    rc, out, err = R.run(["docker", "start", R.ctr("m3")])
    sock = R.wait_until("socket of the old m3", lambda: R.mx("m3", "test", "-S", "/run/nca/nca.sock")[0] == 0, 120, 1, say)
    say(f"m3 started: docker start rc {rc}; socket {bool(sock)} {time.time() - t_start:.1f} s after the start; {up()}")
    check("the old m3 starts again (docker start, its daemon's socket answers)", rc == 0 and bool(sock))
    # what the old daemon says about itself, a few times; what it goes on running
    for i in range(3):
        rcs, st = R.nca("m3", "status")
        say(f"m3 `nca status` +{time.time() - t_start:.0f} s: rc {rcs} {json.dumps(st)[:300] if isinstance(st, dict) else str(st)[:300]}")
        time.sleep(5)
    # requests of the old m3 to the restored cluster, and requests to the old m3 with the restored cluster's key
    probes = []
    if tls_ok:
        for label, url, ca, insecure in (
                ("m3's certificate, m3's own CA -> m4 /v3/machines", f"https://{R.ip('m4')}:7400/v3/machines", f"{tls}/ca.pem", False),
                ("m3's certificate, no server check -> m4 /v3/machines", f"https://{R.ip('m4')}:7400/v3/machines", None, True),
                ("m3's certificate, no server check -> m5 /v3/machines", f"https://{R.ip('m5')}:7400/v3/machines", None, True)):
            txt, rc_c, code = curl_probe(url, tls, ca, insecure)
            probes.append((label, txt, not (rc_c == 0 and code.startswith("2"))))
    else:
        say("m3's tls files not available: its certificate was not used to probe")
    for label, fn in (
            ("old admin key -> m4 (restored CA)", lambda: R.Api(R.ip("m4"), key_old, ca_from=key_new).call("GET", "/v3/machines", timeout=10)),
            ("old admin key -> m5 (restored CA)", lambda: R.Api(R.ip("m5"), key_old, ca_from=key_new).call("GET", "/v3/machines", timeout=10)),
            ("restored admin key -> old m3 API (restored CA)", lambda: R.Api(R.ip("m3"), key_new).call("GET", "/v3/machines", timeout=10)),
            ("restored admin key -> old m3 API (old CA)", lambda: R.Api(R.ip("m3"), key_new, ca_from=key_old).call("GET", "/v3/machines", timeout=10)),
            ("old admin key -> old m3 API (old CA), for reference", lambda: R.Api(R.ip("m3"), key_old).call("GET", "/v3/machines", timeout=10))):
        txt, st = probe_outcome(fn)
        probes.append((label, txt, not (st is not None and 200 <= st < 300)))
    for label, txt, refused in probes:
        say(f"PROBE {label}: {txt}")
    refused_all = [p for p in probes if "for reference" not in p[0]]
    check("every request between the old m3 and the restored cluster is refused (no 2xx)", bool(refused_all) and all(p[2] for p in refused_all),
          "; ".join(f"{p[0]}: {p[1]}" for p in refused_all)[:600])
    # watch the restored cluster while the old m3 runs
    time.sleep(35)
    after = snap(new)
    say(f"AFTER {time.time() - t_start:.0f} s of the old m3 running: machines", after["machines"], "| pods", json.dumps(after["pods"]), f"| {up()}")
    check("the restored cluster still lists only m4 and m5 (the old m3 is not listed)", after["machines"] == before["machines"] and not any(i[:16] in OLD for i in after["machines"]), after["machines"])
    gets = {i: new.call("GET", f"/v3/machines/{i}")[0] for i in OLD}
    check("machines.get(id) of the old m3 (and m1, m2) is still 404", all(v == 404 for v in gets.values()), gets)
    check("the pods of the restored cluster are unaffected by the old m3 (same ids, machines, states, Ready flags)", after["pods"] == before["pods"],
          "unchanged" if after["pods"] == before["pods"] else {"before": before["pods"], "after": after["pods"]})
    check("the containers of m4 and m5 are unaffected", after["ps"] == before["ps"], "unchanged" if after["ps"] == before["ps"] else {"before": before["ps"], "after": after["ps"]})
    newev = [json.loads(e) for e in after["events"] - before["events"]]
    say("EVENTS of the restored cluster during the old m3's run:", sorted({e["type"] for e in newev}), f"({len(newev)} events)")
    check("the events of the restored cluster written while the old m3 ran do not mention it", not any(OLD[2] in json.dumps(e) for e in newev), sorted({e["type"] for e in newev}))
    m3ps = [(r["name"], r["status"], r["alloc"]) for r in R.inner_ps("m3")]
    say("WHAT THE OLD m3 RUNS (docker ps -a of its inner Docker; its own cluster's pods):", m3ps)
    rcj, out, _ = R.mx("m3", "journalctl", "-u", "nca", "--no-pager", "-n", "600")
    lines = [l for l in out.decode(errors="replace").splitlines() if any(k in l.lower() for k in (R.ip("m4"), R.ip("m5"), "refus", "reject", "certificate", "no leader", "leader", "unknown"))]
    open(os.path.join(OUT, "m3-journal-filtered.txt"), "w").write("\n".join(l[:240] for l in lines[-80:]) + "\n")
    rcj, out, _ = R.mx("m4", "journalctl", "-u", "nca", "--no-pager", "--since", f"@{int(t_start)}")
    lines4 = [l for l in out.decode(errors="replace").splitlines() if R.ip("m3") in l or OLD[2] in l]
    open(os.path.join(OUT, "m4-journal-m3.txt"), "w").write("\n".join(l[:240] for l in lines4[-80:]) + "\n")
    say(f"JOURNALS: old m3 {len(lines)} matching lines (m3-journal-filtered.txt); m4 {len(lines4)} lines naming m3 since its start (m4-journal-m3.txt)")

    # the documented local steps, then nca join with a new token
    say(f"RE-ENROL: nca uninstall --purge, nca install on the old m3; {up()}")
    t = time.time()
    rc, out, err = R.mx("m3", "nca", "uninstall", "--purge", timeout=300)
    say(f"nca uninstall --purge rc {rc}, {time.time() - t:.1f} s: {(out + err).decode(errors='replace').strip()[-200:]}")
    check("nca uninstall --purge on the old m3 succeeds", rc == 0)
    rc, out, err = R.mx("m3", "nca", "install", timeout=300)
    sock = R.wait_until("socket of m3 after install", lambda: R.mx("m3", "test", "-S", "/run/nca/nca.sock")[0] == 0, 90, 1, say)
    check("nca install on the old m3 succeeds (idle, uninitialised)", rc == 0 and bool(sock), (out + err).decode(errors="replace").strip()[-150:])
    t = time.time()
    rc, body, took = R.join("m3", "m4", "worker")
    say(f"nca join of the old m3 to the restored cluster: rc {rc}, {took:.1f} s; {up()}; {str(body)[:200]}")
    check("nca join of the old m3 with a new token is accepted", rc == 0, str(body)[:150])
    fresh = R.wait_until("a third machine listed", lambda: [m for m in new.items("/v3/machines") if m["id"] not in (ID4, ID5)], 60, 1, say)
    say("MACHINES of the restored cluster after the join:", [(m["id"], m["state"], m.get("address") or m.get("advertise")) for m in new.items("/v3/machines")])
    check("the restored cluster lists the enrolled machine as a NEW machine: an id of none of m1 to m3, active, and m4 and m5 remain",
          bool(fresh) and len(fresh) == 1 and fresh[0]["id"] not in OLD and fresh[0]["state"] == "active" and len(new.items("/v3/machines")) == 3, [(m["id"], m["state"]) for m in fresh or []])
    code_sdk = ("out = {'list': [m.id for m in cluster.machines.list()], 'get': {}}\n"
                f"for i in {OLD!r}:\n"
                "    try:\n        cluster.machines.get(i)\n        out['get'][i] = 'found'\n"
                "    except nca_sdk.NotFoundError as e:\n        out['get'][i] = 'not_found'\n"
                "print(json.dumps(out))")
    rc, out, err = R.sdk(R.ip("m4"), key_new, code_sdk)
    try:
        d = json.loads(out)
    except ValueError:
        d = None
    check("SDK after the join: machines.list() has the new id and none of m1 to m3; machines.get(m1, m2, m3) is not_found",
          bool(d) and not (set(d["list"]) & set(OLD)) and len(d["list"]) == 3 and all(v == "not_found" for v in d["get"].values()), out.strip()[:200] or err.strip()[-200:])
    end = snap(new)
    check("the pods of the restored cluster are still unaffected after the join", end["pods"] == before["pods"], "unchanged" if end["pods"] == before["pods"] else {"before": before["pods"], "after": end["pods"]})


def diag_wayout(new, key_new):
    """Diagnosis after the way out failed in the first full run (not part of the check): D1, the same way out for an app whose
    volume is declared with retain=False; D2, the app `store` declared again every 10 s for up to 150 s after volumes.remove."""
    say("DIAG D1: store0 (retain=False): remove the app, declare it again")
    say("DIAG store0 volume before:", [[v["volume_id"], v["state"], v["machine_id"], v.get("message")] for v in new.items("/v3/volumes") if v.get("app_id") == "store0"])
    rc, out, err = R.sdk(R.ip("m4"), key_new, "cluster.apps.remove('store0')\nprint('removed')")
    time.sleep(3)
    say("DIAG store0 volume after the app removal:", [[v["volume_id"], v["state"], v["machine_id"], v.get("message")] for v in new.items("/v3/volumes") if v.get("app_id") == "store0"])
    rc, out, err = R.sdk(R.ip("m4"), key_new, f"d = cluster.deploy({STORE0})\nd.wait_ready(timeout='120s')\nprint('ready', d.id)", IMG)
    last = (out + err).strip().splitlines()[-1][:230] if (out + err).strip() else ""
    check("DIAG D1: store0 (retain=False) removed and declared again starts", rc == 0 and "ready" in out, last)
    rows = [r for r in R.inner_ps("m5") if r["alloc"].startswith("store0/")]
    if rows:
        state = R.inner("m5", "exec", rows[0]["id"], "cat", "/www/state").strip()
        ls = R.inner("m5", "exec", rows[0]["id"], "ls", "/data").split()
        check("DIAG D1: the redeclared store0 slot starts with an empty volume", state == "empty" and "marker" not in ls, f"state {state}, /data {ls}")
    say("DIAG D2: store declared again every 10 s after volumes.remove, up to 150 s")
    t = time.time()
    ok = False
    while time.time() - t < 150 and not ok:
        vols = [[v["volume_id"], v["state"], v["machine_id"], v.get("message")] for v in new.items("/v3/volumes") if v.get("app_id") == "store"]
        rc, out, err = R.sdk(R.ip("m4"), key_new, f"d = cluster.deploy({STORE})\nd.wait_ready(timeout='60s')\nprint('ready', d.id)", IMG)
        last = (out + err).strip().splitlines()[-1][:160] if (out + err).strip() else ""
        say(f"DIAG D2 at +{time.time() - t:.0f} s: volumes {vols}; redeclare rc {rc} {last}")
        ok = rc == 0 and "ready" in out
        if not ok:
            time.sleep(10)
    check("DIAG D2: store declared again after volumes.remove starts within 150 s", ok, f"{time.time() - t:.0f} s")


def finish(ps_loop):
    if ps_loop:
        ps_loop.stop()
    ok = sum(1 for _, o, _ in RESULTS if o)
    say(f"{ok} of {len(RESULTS)} assertions hold, {len(RESULTS) - ok} fail; END {time.strftime('%H:%M:%S')} load {R.load()}")
    json.dump([{"name": n, "ok": o, "detail": str(d)[:400]} for n, o, d in RESULTS], open(os.path.join(OUT, "results.json"), "w"), indent=1)
    return 0 if ok == len(RESULTS) else 1


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # noqa: BLE001 - the log must keep what was seen up to here
        import traceback
        say("EXCEPTION " + traceback.format_exc()[-1500:])
        check("the check ran to its end without an exception", False, "see EXCEPTION above")
        rc = finish(None)
    sys.exit(rc)
