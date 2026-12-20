#!/usr/bin/env python3
"""REC-009 on a live cluster: a drain resumes after a restart of the drained machine's daemon, of the leader's daemon, or
after a leader change. Expectations are in ``expectations.md`` (fixed before the first counted run).

Runs on the WSL host beside the cluster made by ``up.sh`` (SDK of this clone; the admin API reached over HTTPS with the
key of ``$LIVE_WORK/key-main``, which is never printed). One seed is: 6 pods on a worker (4 without a volume, 2 with an
external persistent disk, answered by this script's volume handler), a drain of that worker, an interruption after 2 moves, the
wait for the end, then the judgement of rules 1 to 6 of ``expectations.md`` from the raw readings. Afterwards the apps are
removed and the worker is removed and joined again (a drained machine stays ``draining`` until it is removed).

    check.py measure OUT          3 uninterrupted drains, writes OUT/bound.json (B = max(U) + W + 60 s)
    check.py seeds OUT            seeds of the interruptions in REC009_TYPES (default drained,leader,change), REC009_N each
    check.py analyze OUT          judges the raw files in OUT again (no cluster needed)

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, REC009_LABEL (product|mutant), REC009_N, REC009_FIRST, REC009_TYPES,
REC009_BOUND_FILE (default OUT/bound.json), REC009_LANES (default m3; ``m3,m5`` runs ``drained`` seeds on both
workers at once).
"""
import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
MODE = sys.argv[1]
OUT = sys.argv[2]
os.makedirs(OUT, exist_ok=True)
GI = 1 << 30
W = 10.0  # the leader wait: max(propose_timeout 10 s, 2 x election_timeout_max 2 s)
DRAIN_TIMEOUT_MS = 600_000
FREEZE_S = 12.0
MIN_MOVED, MAX_MOVED = 2, 5
C_FLOOR = 38 * GI


def say(text):
    print(f"{time.strftime('%H:%M:%S')} {text}", flush=True)


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def c_free():
    out = subprocess.run(["df", "-B1", "--output=avail", "/mnt/c"], capture_output=True, text=True).stdout
    return int(out.strip().splitlines()[-1])


# ───────────────────────────── the judgement (needs no cluster) ─────────────────────────────

def slot_of(pod_id):
    app, slot, _ = pod_id.rsplit(":", 2)
    return app, int(slot)


def analyze_seed(rec, bound):
    """Rules 1 to 6 of expectations.md from one seed's raw record. Returns {rule: (ok, detail)}."""
    res = {}
    kind = rec["kind"]
    t_call = rec["t_call"]
    apps = set(rec["apps"])
    drained = rec["drained_id"]
    rd = rec["readings"]
    orig = {pid: tuple(v) for pid, v in rec["orig"].items()}
    ev = [e for e in rec["events"] if e["id"] > rec["cursor_call"] and e.get("app_id") in apps]
    t_complete = rec.get("t_complete")
    # 1: completion in the bound
    if t_complete is None:
        res["1 completes"] = (False, f"drain not completed {rec['t_end'] - t_call:.1f} s after the call (bound {bound:.1f} s)")
    else:
        took = t_complete - t_call
        res["1 completes"] = (took <= bound and took < DRAIN_TIMEOUT_MS / 1000,
                              f"{took:.1f} s (bound {bound:.1f} s, drain timeout {DRAIN_TIMEOUT_MS / 1000:.0f} s)")
    # 2: nothing left, still draining, machine.drained, no disk attached
    after = [r for r in rd if t_complete is not None and r["t"] >= t_complete]
    pods_left = [r["pods"] for r in after if r.get("pods")]
    drained_ev = [e for e in rec["events"] if e["type"] == "machine.drained" and e.get("machine_id") == drained and e["id"] > rec["cursor_call"]]
    vol_attached = [(r["t"], v) for r in after for v in r.get("vols", []) if v[4] == drained and v[3] not in ("detached", "deleting")]
    ok2 = t_complete is not None and not pods_left and bool(after) and bool(drained_ev) and not vol_attached
    res["2 empty"] = (ok2, f"pods left in {len(pods_left)} of {len(after)} readings after the end; machine.drained events {len(drained_ev)}; "
                           f"disk rows still on the machine {len(vol_attached)}")
    # 3: draining never reverts
    seen = [(r["t"], r["mstate"]) for r in rd if "mstate" in r and r["t"] >= t_call and (t_complete is None or r["t"] <= t_complete + 10)]
    bad = [x for x in seen if x[1] != "draining"]
    # the first reading after the call may be taken before it is applied: allow "active" only before the first "draining"
    first_drain = next((i for i, x in enumerate(seen) if x[1] == "draining"), None)
    bad = [x for x in bad if first_drain is None or seen.index(x) > first_drain]
    deadlines = {r["drain"]["deadline"] for r in rd if r.get("drain") and r["drain"].get("deadline") and r["t"] >= t_call}
    fails = sum(1 for r in rd if r["t"] >= t_call and ("err_m" in r or "err_d" in r))
    ready_ev = [e for e in rec["events"] if e["type"] == "machine.ready" and e.get("machine_id") == drained and e["id"] > rec["cursor_call"]]
    res["3 never reverts"] = (bool(seen) and not bad and len(deadlines) == 1 and not ready_ev,
                              f"{len(seen)} state readings, {len(bad)} not draining, {len(deadlines)} distinct deadlines, "
                              f"machine.ready events {len(ready_ev)}, failed reads {fails}")
    # 4: each pod moved once
    sched = [e for e in ev if e["type"] == "pod.scheduled"]
    stopped = [e for e in ev if e["type"] == "pod.stopped"]
    problems = []
    if len(sched) != len(orig):
        problems.append(f"{len(sched)} pods scheduled after the call, {len(orig)} expected")
    for pid, (app, slot) in orig.items():
        rs = [e for e in sched if slot_of(e["data"]["pod_id"]) == (app, slot)]
        if len(rs) != 1 or rs[0]["data"]["machine_id"] == drained:
            problems.append(f"{pid}: replacements scheduled {[e['data']['pod_id'] + '@' + e['data']['machine_id'] for e in rs]}")
        st = [e for e in stopped if e["data"]["pod_id"] == pid]
        if len(st) != 1:
            problems.append(f"{pid}: {len(st)} pod.stopped events")
    new_ids = {e["data"]["pod_id"] for e in sched}
    if [e for e in stopped if e["data"]["pod_id"] in new_ids]:
        problems.append("a replacement was stopped")
    if [e for e in sched if e["data"]["machine_id"] == drained]:
        problems.append("a pod was scheduled on the drained machine")
    ids_by_slot = {}
    for r in rd:
        for app, plist in r.get("apps", {}).items():
            for p in plist:
                if p[1] is None:  # a pod with no machine yet is listed as <app>:<slot>:pending: a placeholder, not a pod
                    continue
                ids_by_slot.setdefault(slot_of(p[0]), set()).add(p[0])
    over = {k: sorted(v) for k, v in ids_by_slot.items() if len(v) > 2}
    if over:
        problems.append(f"slots with more than 2 pod ids in the polls: {over}")
    res["4 moved once"] = (not problems, "; ".join(problems) if problems else
                           f"6 originals, 6 replacements scheduled once on {sorted({e['data']['machine_id'] for e in sched})}, 6 pod.stopped, "
                           f"max pod ids per slot {max((len(v) for v in ids_by_slot.values()), default=0)}")
    # 5: the order for the disk pods, in the disk's zone
    probs5, shown = [], []
    mzone = rec["zones"]
    for pid, (app, slot) in orig.items():
        if not app.startswith(rec["tag_prefix"] + "k"):
            continue
        vol = next((v for v in rec["volumes_start"] if v["app_id"] == app and v["slot"] == slot), None)
        st = next((e for e in stopped if e["data"]["pod_id"] == pid), None)
        rep = next((e for e in sched if slot_of(e["data"]["pod_id"]) == (app, slot)), None)
        started = next((e for e in ev if e["type"] == "pod.started" and rep and e["data"]["pod_id"] == rep["data"]["pod_id"]), None)
        det = [h for h in rec["handler"] if h.get("op") == "detaching" and vol and h["volume"] == vol["id"] and h["t_seen"] >= t_call - 1]
        att = [h for h in rec["handler"] if h.get("op") == "attaching" and vol and h["volume"] == vol["id"] and h["t_seen"] >= t_call - 1]
        if not (vol and st and rep and started and len(det) == 1 and len(att) == 1):
            probs5.append(f"{pid}: missing data (volume {bool(vol)}, stopped {bool(st)}, replacement {bool(rep)}, started {bool(started)}, detach {len(det)}, attach {len(att)})")
            continue
        t_stop, t_det, t_att, t_start = st["timestamp"], det[0]["t_done_ms"], att[0]["t_done_ms"], started["timestamp"]
        zone_ok = vol["zone"] == mzone.get(rep["data"]["machine_id"]) == att[0].get("zone") and att[0].get("machine") == rep["data"]["machine_id"]
        if not (t_stop <= t_det <= t_start and t_det <= t_att <= t_start and zone_ok):
            probs5.append(f"{pid}: stopped {t_stop}, detach confirmed {t_det}, attach confirmed {t_att}, replacement started {t_start}, "
                          f"disk zone {vol['zone']}, replacement on {rep['data']['machine_id']} zone {mzone.get(rep['data']['machine_id'])}")
        shown.append(f"{pid}: stopped +{t_stop - t_call * 1000:.0f} ms, detach confirmed +{t_det - t_call * 1000:.0f}, attach confirmed +{t_att - t_call * 1000:.0f}, "
                     f"started +{t_start - t_call * 1000:.0f}, zone {vol['zone']} on {rep['data']['machine_id']}")
    res["5 disk order"] = (not probs5 and len(shown) == 2, "; ".join(probs5 or shown))
    # 6: issued once, interruption inside the drain
    if kind == "u":
        res["6 interruption"] = (rec["drain_calls"] == 1, f"uninterrupted, drain calls {rec['drain_calls']}")
    else:
        i = rec.get("interrupt") or {}
        low = 0 if kind.endswith("_early") else MIN_MOVED
        ok6 = rec["drain_calls"] == 1 and i and low <= i.get("moved", -1) <= MAX_MOVED and i.get("drain_state") == "running"
        if kind.startswith("change"):
            ok6 = ok6 and i.get("leader_after") not in (None, i.get("leader_before"))
        res["6 interruption"] = (bool(ok6), f"drain calls {rec['drain_calls']}, interruption {json.dumps(i)}")
    return res


def verdict(results):
    return all(ok for ok, _ in results.values())


# ───────────────────────────── the cluster side ─────────────────────────────
if MODE in ("measure", "seeds"):
    import restore_lib as R
    from nabedra_container_apps import App, Cluster, Job, Volume

    KEY = R.read_key("main")
    IMG = f"{R.SUBNET}.29:5000/live/busybox:stable"
    CONTROLLERS = ["m1", "m2", "m4"]
    APIS = {m: R.Api(R.ip(m), KEY) for m in CONTROLLERS}
    SDK = {m: Cluster(f"https://{R.ip(m)}:7400", api_key=KEY) for m in CONTROLLERS}
    T0 = time.time()

    def machines(api=None):
        return (api or APIS["m2"]).items("/v3/machines")

    def machine_named(name):
        addr = f"{R.ip(name)}:7400"
        return next((m for m in machines() if m["address"] == addr), None)

    def name_of(machine_id, ms=None):
        for m in ms or machines():
            if m["id"] == machine_id:
                return "m" + m["address"].split(":")[0].rsplit(".", 1)[1][1:]
        return None

    def leader_now(exclude=()):
        for c in CONTROLLERS:
            if c in exclude:
                continue
            try:
                return name_of(APIS[c].get("/v3/cluster/status", timeout=8)["leader_id"])
            except Exception:
                continue
        return None

    def events_after(cursor):
        items, cur = [], cursor
        while True:
            rc, out = R.nca("m2", "events", "--cursor", str(cur), "--limit", "1000")
            page = out["items"] if rc == 0 and isinstance(out, dict) else None
            if page is None:
                raise RuntimeError(f"events: rc {rc} {str(out)[:100]}")
            if not page:
                return items
            items += page
            cur = max(e["id"] for e in page)

    def last_event_id():
        ev = events_after(0)
        return max((e["id"] for e in ev), default=0)

    # ── the volume handler (a script with an infrastructure key; loop devices of the machine containers) ──
    class Handler(threading.Thread):
        def __init__(self, infra):
            super().__init__(daemon=True)
            self.infra = infra  # one Cluster per controller: a call that fails is tried on the next controller
            self.n = 0
            self.stop = threading.Event()
            self.answered = set()
            self.log = []  # one dict per answered request
            self.errors = []
            self.device = {}  # volume id -> (machine name, image, loop device)
            self.created = set()  # (machine name, backing file) made by this handler: removed at the end by exact name

        def attach(self, vid, m):
            img = f"/var/lib/nca/rec009-{vid}.img"
            if vid in self.device:
                return self.device[vid][2]
            rc, out, err = R.mx(m, "sh", "-ec", f"test -f {img} || truncate -s 64M {img}; losetup --find --show {img}")
            node = out.decode().strip()
            if rc or not node.startswith("/dev/loop"):
                raise RuntimeError(f"loop device on {m}: rc {rc} {err[:100]} {node}")
            self.device[vid] = (m, img, node)
            self.created.add((m, img))
            return node

        def done(self, rid, **kw):
            last = None
            for i in range(3):
                try:
                    self.n += 1
                    return self.infra[CONTROLLERS[(self.n) % 3]].volumes.done(rid, **kw)
                except Exception as exc:  # noqa: BLE001
                    last = exc
            raise last

        def answer(self, row, t_seen):
            m = name_of(row.machine_id) if row.machine_id else None
            entry = {"t_seen": t_seen, "volume": row.id, "app_id": row.app_id, "slot": row.slot, "op": row.state, "request_id": row.request_id,
                     "machine": row.machine_id, "machine_name": m, "zone": row.zone}
            if row.state in ("creating", "attaching"):
                node = self.attach(row.id, m)
                self.done(row.request_id, external_id=f"rec009-{row.id}", device=node)
            elif row.state == "detaching":
                if row.id in self.device:
                    mm, img, node = self.device.pop(row.id)
                    R.mx(mm, "losetup", "-d", node)
                self.done(row.request_id)
            elif row.state == "deleting":
                for mm, img in [c for c in self.created if c[1].endswith(f"rec009-{row.id}.img")]:
                    R.mx(mm, "rm", "-f", img)
                    self.created.discard((mm, img))
                self.done(row.request_id)
            entry["t_done_ms"] = int(time.time() * 1000)
            self.log.append(entry)

        def run(self):
            while not self.stop.is_set():
                try:
                    self.n += 1
                    for row in self.infra[CONTROLLERS[self.n % 3]].volumes.list():
                        if row.state in ("creating", "attaching", "detaching", "deleting") and row.request_id and row.request_id not in self.answered:
                            self.answered.add(row.request_id)
                            t = time.time() * 1000
                            try:
                                self.answer(row, int(t) / 1000)
                            except Exception:  # noqa: BLE001 - not answered: ask again in the next round
                                self.answered.discard(row.request_id)
                                raise
                except Exception as exc:  # noqa: BLE001 - a controller may be down; the next round asks another
                    self.errors.append({"t": time.time(), "error": repr(exc)[:200]})
                time.sleep(0.4)

        def detach_all(self):
            for vid, (mm, img, node) in list(self.device.items()):
                R.mx(mm, "losetup", "-d", node)
                self.device.pop(vid)
            for mm, img in list(self.created):
                R.mx(mm, "rm", "-f", img)
                self.created.discard((mm, img))

    # ── the poller: raw readings of the drained machine on a controller that is not interrupted ──
    class Poller(threading.Thread):
        def __init__(self, ctl, drained_id, apps):
            super().__init__(daemon=True)
            self.ctl, self.drained_id, self.apps = ctl, drained_id, apps
            self.rd = []
            self.stop = threading.Event()

        def run(self):
            n = 0
            while not self.stop.is_set():
                t0 = time.time()
                via = self.ctl
                api = APIS[via]
                rec = {"t": t0, "via": via}
                try:
                    rec["mstate"] = api.get(f"/v3/machines/{self.drained_id}", timeout=8)["state"]
                except Exception as exc:  # noqa: BLE001
                    rec["err_m"] = repr(exc)[:80]
                try:
                    rec["pods"] = [p["id"] for p in api.get(f"/v3/machines/{self.drained_id}/pods", timeout=8)["items"]]
                except Exception as exc:  # noqa: BLE001
                    rec["err_p"] = repr(exc)[:80]
                try:
                    d = api.get(f"/v3/machines/{self.drained_id}/drain", timeout=8)
                    rec["drain"] = {k: d.get(k) for k in ("state", "deadline", "reason", "message")}
                except Exception as exc:  # noqa: BLE001
                    rec["err_d"] = repr(exc)[:80]
                if n % 4 == 0:
                    try:
                        rec["apps"] = {a: [(p["id"], p["machine_id"], p["state"], p["ready"]) for p in api.get(f"/v3/apps/{a}/pods", timeout=8)["items"]]
                                       for a in self.apps}
                        rec["vols"] = [(v["volume_id"], v["app_id"], v["slot"], v["state"], v["machine_id"], v["zone"])
                                       for v in api.items("/v3/volumes") if v["app_id"] in self.apps]
                    except Exception as exc:  # noqa: BLE001
                        rec["err_a"] = repr(exc)[:80]
                self.rd.append(rec)
                n += 1
                time.sleep(max(0.0, 0.25 - (time.time() - t0)))

        def last(self, key):
            for r in reversed(self.rd):
                if key in r:
                    return r
            return None

    HANDLER = None
    LANES = os.environ.get("REC009_LANES", "m3").split(",")
    SEEDS_LOCK = threading.Lock()  # one leader-side interruption at a time

    def drain_state(poller):
        r = poller.last("drain")
        return r["drain"]["state"] if r else None

    def moved_count(poller, orig):
        rp, ra = poller.last("pods"), poller.last("apps")
        if not rp or not ra:
            return 0
        on = set(rp["pods"])
        n = 0
        for pid, (app, slot) in orig.items():
            if pid in on:
                continue
            if any(p[0] != pid and slot_of(p[0]) == (app, slot) and p[2] == "ready" for p in ra["apps"].get(app, [])):
                n += 1
        return n

    def wait_for(predicate, timeout, every=1.0):
        end = time.time() + timeout
        while time.time() < end:
            try:
                v = predicate()
                if v:
                    return v
            except Exception:  # noqa: BLE001
                pass
            time.sleep(every)
        return None

    def healthy():
        ms = machines()
        st = APIS["m2"].get("/v3/cluster/status")
        return len(ms) == 5 and all(m["state"] in ("active", "draining") for m in ms) and st["quorum_available"] and len(st["voter_ids"]) == 3 and st["leader_id"]

    def pod_app(app_id, scale, disk, label):
        kw = dict(image=IMG, port=None, scale=scale, command=["sh", "-c", "sleep 3600"], reserved_cpu=0.05, reserved_memory="16Mi",
                  stop_timeout="1s", requires={label: "1"})
        if disk:
            kw["volumes"] = {"/data": Volume("d", type="persistent", size="64Mi", retain=False)}
        return App(app_id, **kw)

    def rejoin(lane, label):
        """Remove the drained lane machine (drained and empty), join it again with its label. Returns seconds."""
        t0 = time.time()
        m = machine_named(lane)
        if m:
            wait_for(lambda: SDK["m2"].machines.remove(m["id"]) or True, 90, 3)
            wait_for(lambda: machine_named(lane) is None, 60, 2)
        ok = wait_for(lambda: R.join(lane, "m2", "worker", {label: "1"})[0] == 0, 90, 4)
        if not ok:
            raise RuntimeError(f"{lane} did not join again")
        wait_for(lambda: (machine_named(lane) or {}).get("state") == "active", 60, 1)
        return time.time() - t0

    def run_seed(kind, idx, lane, bound):
        early = kind.endswith("_early")  # interrupted 0.3 to 4 s after the call, whatever has moved
        base = kind.replace("_early", "")
        tagc = {"u": "u", "drained": "d", "leader": "l", "change": "c"}[base] if not early else {"drained": "x", "leader": "y", "change": "z"}[base]
        tag = f"{tagc}{idx:02d}{lane[1:]}"
        label = "l" + lane[1:]
        prefix = f"r9{tag}"
        rng = random.Random(f"rec009-{kind}-{idx}")
        split = rng.choice([[4], [2, 2], [3, 1], [1, 1, 1, 1]])
        dsplit = rng.choice([[2], [1, 1]])
        delta = rng.uniform(0, 6)
        if kind == "u":
            split, dsplit = [[4], [2, 2], [1, 1, 1, 1]][idx % 3], [[2], [1, 1], [2]][idx % 3]
        rec = {"kind": kind[0] if kind == "u" else kind, "idx": idx, "lane": lane, "tag": tag, "tag_prefix": prefix, "split": split, "dsplit": dsplit,
               "delta": delta, "load_start": loadavg(), "t_start": time.time()}
        rec["kind"] = "u" if kind == "u" else kind
        apps = [(f"{prefix}s{i}", n, False) for i, n in enumerate(split)] + [(f"{prefix}k{i}", n, True) for i, n in enumerate(dsplit)]
        rec["apps"] = [a for a, _, _ in apps]
        holder = machine_named(lane)
        drained = holder["id"]
        rec["drained_id"] = drained
        api = APIS["m2"]
        for m in machines():  # only the holder carries this lane's label while the pods are placed
            if m["id"] != drained and label in m["labels"]:
                SDK["m2"].machines.label(m["id"], {label: None})
        SDK["m2"].deploy(*[pod_app(a, n, d, label) for a, n, d in apps])
        want = sum(n for _, n, _ in apps)

        def all_ready():
            pods = []
            for a, _, _ in apps:
                pods += api.get(f"/v3/apps/{a}/pods")["items"]
            return len(pods) == want and all(p["ready"] and p["machine_id"] == drained for p in pods) and pods
        pods = wait_for(all_ready, 180, 1.5)
        if not pods:
            raise RuntimeError("the 6 pods were not ready on the drained machine in 180 s")
        rec["t_ready"] = time.time()
        skip = {machine_named(o)["id"] for o in LANES if o != lane and machine_named(o)}  # another lane's drained machine takes none of this lane's pods
        for m in machines():  # now the others may take pods
            if m["id"] != drained and m["id"] not in skip:
                SDK["m2"].machines.label(m["id"], {label: "1"})
        orig = {p["id"]: [p["app_id"], p["slot"]] for p in pods}
        rec["orig"] = orig
        ms = machines()
        rec["zones"] = {m["id"]: m.get("zone") for m in ms}
        rec["volumes_start"] = [{"id": v["volume_id"], "app_id": v["app_id"], "slot": v["slot"], "zone": v["zone"], "machine_id": v["machine_id"], "state": v["state"]}
                                for v in api.items("/v3/volumes") if v["app_id"] in rec["apps"]]
        assert len(rec["volumes_start"]) == 2, rec["volumes_start"]
        ctl0 = "m2" if base in ("u", "drained") else None
        leader0 = leader_now()
        ctl = ctl0 or next(c for c in CONTROLLERS if c != leader0)
        poller = Poller(ctl, drained, rec["apps"])
        poller.start()
        time.sleep(2.0)
        cursor = last_event_id()
        rec["cursor_call"] = cursor
        h0 = len(HANDLER.log)
        t_call = time.time()
        st, body = api.call("POST", f"/v3/machines/{drained}:drain", body={"timeout": DRAIN_TIMEOUT_MS})
        rec["t_call"], rec["t_ack"], rec["drain_calls"], rec["call_status"] = t_call, time.time(), 1, st
        if st not in (200, 202):
            raise RuntimeError(f"drain call answered {st} {body}")
        rec["interrupt"] = None
        end = t_call + min(bound + 120, 900)
        # wait for 2 moves
        if kind != "u":
            if early:
                delta = rng.uniform(0.3, 4.0)
                rec["delta"] = delta
                ok = True
            else:
                ok = wait_for(lambda: moved_count(poller, orig) >= MIN_MOVED or drain_state(poller) == "completed", 240, 0.15)
            time.sleep(delta)
            moved = moved_count(poller, orig)
            dstate = drain_state(poller)
            i = {"moved": moved, "drain_state": dstate, "delta": round(delta, 2), "at": time.time() - t_call,
                 "pods_left": len((poller.last("pods") or {}).get("pods", []))}
            rec["interrupt"] = i
            if ok and (0 if early else MIN_MOVED) <= moved <= MAX_MOVED and dstate == "running":
                if base == "drained":
                    t_i = time.time()
                    R.mx(lane, "systemctl", "restart", "nca", timeout=120)
                    i["restart_s"] = round(time.time() - t_i, 2)
                else:
                    L = leader_now()
                    i["leader_before"] = L
                    poller.ctl = next(c for c in CONTROLLERS if c != L)
                    time.sleep(0.5)
                    if base == "leader":
                        t_i = time.time()
                        R.mx(L, "systemctl", "restart", "nca", timeout=120)
                        i["restart_s"] = round(time.time() - t_i, 2)
                    else:
                        rc, out, _ = R.mx(L, "systemctl", "show", "-p", "MainPID", "--value", "nca")
                        pid = out.decode().strip()
                        R.mx(L, "kill", "-STOP", pid)
                        time.sleep(FREEZE_S)
                        R.mx(L, "kill", "-CONT", pid)
                        i["frozen_s"] = FREEZE_S
                    i["t_interrupt_end"] = time.time() - t_call
                    time.sleep(2.0)
                    i["leader_after"] = leader_now(exclude=())
                i["done"] = True
        # wait for the end of the drain
        ok = wait_for(lambda: drain_state(poller) == "completed", max(5.0, end - time.time()), 0.25)
        if ok:
            r = next(r for r in poller.rd if r.get("drain", {}).get("state") == "completed")
            rec["t_complete"] = r["t"]
        time.sleep(10.5)
        rec["t_end"] = time.time()
        poller.stop.set()
        poller.join(5)
        rec["readings"] = poller.rd
        rec["events"] = events_after(cursor - 5 if cursor > 5 else 0)
        rec["handler"] = [h for h in HANDLER.log[h0:]]
        rec["handler_errors"] = HANDLER.errors[-5:]
        rec["load_end"] = loadavg()
        # clean up
        t_c = time.time()
        for a, _, _ in apps:
            try:
                SDK["m2"].apps.remove(a)
            except Exception as exc:  # noqa: BLE001
                rec.setdefault("cleanup_errors", []).append(repr(exc)[:150])
        wait_for(lambda: not [v for v in api.items("/v3/volumes") if v["app_id"] in rec["apps"]], 120, 2)
        rec["rejoin_s"] = round(rejoin(lane, label), 1)
        wait_for(healthy, 90, 2)
        rec["cleanup_s"] = round(time.time() - t_c, 1)
        rec["t_total"] = time.time() - rec["t_start"]
        return rec

    def save_seed(rec):
        name = f"seed-{rec['tag']}.json.gz"
        with gzip.open(os.path.join(OUT, name), "wt") as f:
            json.dump(rec, f, default=str)

    def run_one(kind, idx, lane, bound, results, lock):
        for attempt in (1, 2):
            if c_free() < C_FLOOR:
                raise SystemExit("C: below the floor")
            try:
                rec = run_seed(kind, idx, lane, bound)
            except Exception:  # noqa: BLE001
                tb = traceback.format_exc()
                say(f"{kind} {idx} {lane}: harness error: {tb[-400:]}")
                with lock:
                    results.append({"kind": kind, "idx": idx, "lane": lane, "harness_error": tb[-600:], "attempt": attempt})
                try:
                    for a in [a for a in APIS["m2"].items("/v3/apps") if a["id"].startswith("r9")]:
                        SDK["m2"].apps.remove(a["id"])
                    wait_for(lambda: not [v for v in APIS["m2"].items("/v3/volumes") if v["app_id"].startswith("r9")], 90, 2)
                    healthy()
                    if machine_named(lane) is None or (machine_named(lane) or {}).get("state") == "draining":
                        rejoin(lane, "l" + lane[1:])
                except Exception:  # noqa: BLE001
                    pass
                continue
            rec["attempt"] = attempt
            save_seed(rec)
            res = analyze_seed(rec, bound)
            void = kind != "u" and not (rec["interrupt"] or {}).get("done")
            say(f"{kind} {idx} {lane}: {'VOID ' if void else ''}{'PASS' if verdict(res) else 'FAIL'} "
                f"drain {(rec.get('t_complete') or rec['t_end']) - rec['t_call']:.1f} s, seed {rec['t_total']:.0f} s, load {rec['load_start']} to {rec['load_end']}, "
                f"interrupt {json.dumps(rec['interrupt'])}")
            for k, (ok, d) in res.items():
                if not ok:
                    say(f"    FAIL {k}: {d[:300]}")
            with lock:
                results.append({"kind": kind, "idx": idx, "lane": lane, "void": void, "pass": verdict(res), "attempt": attempt,
                                "rules": {k: [ok, d] for k, (ok, d) in res.items()}, "t_drain": (rec.get("t_complete") or rec["t_end"]) - rec["t_call"],
                                "t_total": rec["t_total"], "load": [rec["load_start"], rec["load_end"]], "interrupt": rec["interrupt"]})
            if void and attempt == 1:
                continue
            return

    def main():
        global HANDLER
        if c_free() < C_FLOOR:
            raise SystemExit("C: below the floor")
        lanes = os.environ.get("REC009_LANES", "m3").split(",")
        C = SDK["m2"]
        token = C.tokens.create(scope="infrastructure", expires_in="4h")
        infra = {m: Cluster(f"https://{R.ip(m)}:7400", api_key=token.value) for m in CONTROLLERS}
        for mname in ("m1", "m2", "m3", "m4", "m5"):  # loop device nodes: a machine container has only those that existed when it started
            R.mx(mname, "sh", "-c", "for i in $(seq 0 127); do [ -e /dev/loop$i ] || mknod /dev/loop$i b 7 $i; done")
        HANDLER = Handler(infra)
        HANDLER.start()
        C.deploy(Job("r9-vh", image=IMG, on=[f"volume.{o}" for o in ("create", "resize", "detach", "attach", "delete")], infrastructure=True,
                     command=["sh", "-c", "printf '%s\\n' \"$NCA_EVENT\"; sleep 1"], reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", timeout="30s"))
        for a in [a for a in APIS["m2"].items("/v3/apps") if a["id"].startswith("r9")]:
            C.apps.remove(a["id"])
        wait_for(lambda: not [v for v in APIS["m2"].items("/v3/volumes") if v["app_id"].startswith("r9")], 60, 2)
        for lane in lanes:  # a machine left draining by an earlier run is removed and joined again
            if (machine_named(lane) or {}).get("state") != "active":
                rejoin(lane, "l" + lane[1:])
        for lane in lanes:  # the lane's own machine carries the label
            m = machine_named(lane)
            if m and "l" + lane[1:] not in m["labels"]:
                C.machines.label(m["id"], {"l" + lane[1:]: "1"})
        meta = {"label": os.environ.get("REC009_LABEL", "product"), "prefix": R.P, "loadavg_start": open("/proc/loadavg").read().strip(),
                "uptime_start": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(),
                "binary": subprocess.run(["docker", "exec", R.ctr("m1"), "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-16"], capture_output=True, text=True).stdout.strip(),
                "mode": MODE, "c_free_start": c_free(), "t_start": time.time()}
        results, lock = [], threading.Lock()
        try:
            if MODE == "measure":
                for idx in range(3):
                    run_one("u", idx, lanes[0], 1e9, results, lock)
                us = [r["t_drain"] for r in results if r.get("pass") is not None and "t_drain" in r and r["kind"] == "u"]
                bound = {"U": us, "W": W, "B": max(us) + W + 60 if len(us) == 3 else None, "t": time.time(), "uptime": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
                with open(os.path.join(OUT, "bound.json"), "w") as f:
                    json.dump(bound, f)
                say(f"U = {us}  B = {bound['B']}")
            else:
                bf = os.environ.get("REC009_BOUND_FILE", os.path.join(OUT, "bound.json"))
                bound = json.load(open(bf))["B"]
                say(f"bound B = {bound:.1f} s from {bf}")
                n, first = int(os.environ.get("REC009_N", "10")), int(os.environ.get("REC009_FIRST", "0"))
                for kind in os.environ.get("REC009_TYPES", "drained,leader,change").split(","):
                    idxs = list(range(first, first + n))
                    if kind.startswith("drained") and len(lanes) > 1:  # separate drained machines: seeds in parallel
                        todo = list(idxs)

                        def lane_worker(ln):
                            while True:
                                with lock:
                                    if not todo:
                                        return
                                    i = todo.pop(0)
                                run_one(kind, i, ln, bound, results, lock)
                        ts = [threading.Thread(target=lane_worker, args=(ln,)) for ln in lanes]
                        [t.start() for t in ts]
                        [t.join() for t in ts]
                    else:
                        for i in idxs:
                            run_one(kind, i, lanes[0], bound, results, lock)
                    with open(os.path.join(OUT, "results.json"), "w") as f:
                        json.dump({"meta": meta, "bound": bound, "results": results}, f, indent=1, default=str)
        finally:
            meta.update(loadavg_end=open("/proc/loadavg").read().strip(), uptime_end=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(),
                        c_free_end=c_free(), t_end=time.time())
            with open(os.path.join(OUT, "results.json"), "w") as f:
                json.dump({"meta": meta, "results": results}, f, indent=1, default=str)
            HANDLER.stop.set()
            HANDLER.join(10)
            with open(os.path.join(OUT, "handler.json"), "w") as f:
                json.dump({"log": HANDLER.log, "errors": HANDLER.errors[-50:]}, f, default=str)
            try:
                for j in ("r9-vh",):
                    C.jobs.remove(j)
                C.tokens.revoke(token.id)
            except Exception:  # noqa: BLE001
                pass
            HANDLER.detach_all()
        bad = [r for r in results if not r.get("void") and not r.get("pass") and "rules" in r]
        counted = [r for r in results if "rules" in r and not r["void"]]
        say(f"{len(counted) - len(bad)} of {len(counted)} counted seeds pass; harness errors {sum(1 for r in results if 'harness_error' in r)}; "
            f"void {sum(1 for r in results if r.get('void'))}")
        sys.exit(1 if bad else 0)

    if __name__ == "__main__":
        main()

elif MODE == "analyze":
    bound = json.load(open(os.path.join(OUT, "bound.json")))["B"]
    for fn in sorted(os.listdir(OUT)):
        if fn.startswith("seed-") and fn.endswith(".json.gz"):
            rec = json.load(gzip.open(os.path.join(OUT, fn), "rt"))
            res = analyze_seed(rec, bound)
            print(fn, "PASS" if verdict(res) else "FAIL")
            for k, (ok, d) in res.items():
                print("   ", "ok  " if ok else "FAIL", k, d[:400])
