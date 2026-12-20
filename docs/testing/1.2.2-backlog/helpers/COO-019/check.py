#!/usr/bin/env python3
"""COO-019 No operation needs the init machine: 50 seeded runs and one live run on a fleet of five Docker machines.

Runs on the WSL host beside a fleet made by ``helpers/shared/fleet.sh up`` (machines m1..m5, idle, ``nca`` installed,
nothing enrolled). Standard library only; reuses ``helpers/shared/restore_lib.py``. See EXPECTATIONS.txt (fixed before
the run) for every expectation and its bound.

    export LIVE_PREFIX=nca-bl-coo019 LIVE_SUBNET_PREFIX=172.31.241
    python3 -I check.py plan                      print the plan of seeds 1..50 (nothing runs)
    python3 -I check.py seeds OUT_DIR 1 2 3 ...   run these seeds, one JSON line each in OUT_DIR/seeds.jsonl
    python3 -I check.py live OUT_DIR              the live run (seed 0): the shape of `live enroll`, real docker stop

Every seed is a fresh cluster: the init machine (m1..m5 in turn) runs ``nca init``, three machines join, the init machine
is made leader or follower (seed list), ``nca machine leave`` runs on it, a write is sent to a remaining controller, the
init machine is cut off the network, an invitation is created on a remaining controller and the fifth machine joins
through another remaining controller. The seed fixes every choice (init machine, join order, roles, which controller
invites, joins through and writes). Nothing here prints or stores a key or a token: they live in variables only; the join
token is decoded in memory and only its peer list and CA fingerprint are written down.
"""
import base64
import concurrent.futures as cf
import gzip
import hashlib
import json
import os
import random
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import restore_lib as R  # noqa: E402

M = ["m1", "m2", "m3", "m4", "m5"]
NET = f"{R.P}-net"
IMG = f"{R.REGISTRY}/live/busybox:stable"
LEADER_SEEDS = sorted(random.Random(20261220).sample(range(1, 51), 25))
SETTLE_S = 240        # a cluster of four machines is stable (all active, voters complete, one leader) within this
LEAVE_S = 300         # `nca machine leave` returns within this (no bound in the record; the harness gives up here)
LEADER_AFTER_S = 30   # E3: every remaining controller reports a leader among the remaining machines within this of the leave's end
WRITE_S = 30          # E4: a write commits within this of the leave's end
ENROL_S = 90          # E7: the fifth machine is listed active on every remaining controller within this of its join
READ_S = 30           # E5/E9: a committed write is read through every remaining controller within this


def load():
    return float(open("/proc/loadavg").read().split()[0])


def plan(seed):
    rng = random.Random(seed)
    init = M[(seed - 1) % 5]
    others = [m for m in M if m != init]
    rng.shuffle(others)
    joined, fifth = others[:3], others[3]
    topology = rng.choice(["ccw", "ccc"])
    roles = ["controller", "controller", "worker"] if topology == "ccw" else ["controller"] * 3
    rng.shuffle(roles)
    peers = []
    ctl = [init]
    for m, r in zip(joined, roles):
        peers.append(rng.choice(ctl))
        if r == "controller":
            ctl.append(m)
    rem = [m for m, r in zip(joined, roles) if r == "controller"]
    fifth_role = rng.choice(["controller", "worker"])
    return {
        "seed": seed, "init": init, "mode": "leader" if seed in LEADER_SEEDS else "follower",
        "joined": [{"machine": m, "role": r, "peer": p} for m, r, p in zip(joined, roles, peers)],
        "topology": topology, "remaining_controllers": rem, "fifth": fifth, "fifth_role": fifth_role,
        "issuer": rng.choice(rem), "join_peer": rng.choice(rem), "writer": rng.choice(rem),
    }


def log(f, msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    if f:
        f.write(line + "\n")
        f.flush()


def api_for(m, key):
    return R.Api(R.ip(m), key)


def ca_fingerprint(key):
    der = ssl.PEM_cert_to_DER_cert(R.ca_pem(key))
    return hashlib.sha256(der).hexdigest()


def status_of(m, key, timeout=3):
    try:
        return api_for(m, key).call("GET", "/v3/cluster/status", timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return None, repr(e)[:100]


def machines_of(m, key):
    return api_for(m, key).items("/v3/machines")


def settle(via, key, n_machines, n_controllers, what, timeout=SETTLE_S):
    """All machines active, voters = min(3, controllers), the others standbys, quorum, a leader that is a voter; the same
    answer in three reads two seconds apart. Returns the last snapshot or None."""
    def probe():
        st = api_for(via, key).get("/v3/cluster/status")
        ms = machines_of(via, key)
        if len(ms) != n_machines or any(x["state"] != "active" for x in ms):
            return None
        want = min(3, n_controllers)
        if len(st["voter_ids"]) != want or not st["quorum_available"] or st["leader_id"] not in st["voter_ids"]:
            return None
        learners = [x for x in ms if x["raft_role"] == "learner"]
        if len(learners) != n_controllers - want:
            return None
        return json.dumps([st["leader_id"], st["voter_ids"], [(x["id"], x["raft_role"]) for x in ms]], sort_keys=True)

    end = time.time() + timeout
    last, same = None, 0
    while time.time() < end:
        try:
            cur = probe()
        except Exception:  # noqa: BLE001
            cur = None
        if cur and cur == last:
            same += 1
            if same >= 2:
                return json.loads(cur)
        else:
            same = 0
        last = cur
        time.sleep(2)
    return None


class Sampler(threading.Thread):
    """Reads ``/v3/cluster/status`` of each machine in ``targets`` every 0.5 s until ``stop`` is set."""

    def __init__(self, targets, key):
        super().__init__(daemon=True)
        self.targets, self.key, self.stop_ev = targets, key, threading.Event()
        self.rows = []

    def run(self):
        while not self.stop_ev.is_set():
            t0 = time.time()
            for m in self.targets:
                st, body = status_of(m, self.key, timeout=2)
                ok = st == 200 and isinstance(body, dict)
                self.rows.append([round(time.time(), 3), m, 1 if ok else 0, body.get("leader_id") if ok else None,
                                  body.get("quorum_available") if ok else None,
                                  len(body.get("voter_ids", [])) if ok else None, body.get("revision") if ok else None,
                                  None if ok else (st if st else str(body)[:60])])
            time.sleep(max(0, 0.5 - (time.time() - t0)))


def gaps(rows, targets, valid_leaders, t_from):
    """Per target: samples, failed answers, and the longest stretch from ``t_from`` in which the answer was missing, had no
    leader, a leader outside ``valid_leaders`` or no quorum."""
    out = {}
    for m in targets:
        mine = [r for r in rows if r[1] == m and r[0] >= t_from]
        bad_start, longest, failed = None, 0.0, 0
        for r in mine:
            bad = not (r[2] and r[3] in valid_leaders and r[4])
            failed += 0 if r[2] else 1
            if bad and bad_start is None:
                bad_start = r[0]
            if not bad and bad_start is not None:
                longest = max(longest, r[0] - bad_start)
                bad_start = None
        if bad_start is not None and mine:
            longest = max(longest, mine[-1][0] - bad_start)
        out[m] = {"samples": len(mine), "failed_answers": failed, "longest_bad_s": round(longest, 2)}
    return out


def reset_all(logf):
    """Every machine back to idle: the init machine reconnected to the network, `nca uninstall --purge`, `nca install`."""
    for m in M:
        R.run(["docker", "network", "connect", "--ip", R.ip(m), NET, R.ctr(m)])  # an error when it is connected: ignored
        if R.run(["docker", "inspect", "-f", "{{.State.Running}}", R.ctr(m)])[1].strip() != b"true":
            R.run(["docker", "start", R.ctr(m)])
            R.wait_until(f"boot {m}", lambda m=m: R.mx(m, "docker", "version")[0] == 0, 120, 2)

    def one(m):
        a = R.mx(m, "nca", "uninstall", "--purge")
        R.mx(m, "rm", "-rf", "/root/.config/nca")   # `nca init` saves a CLI context there; `uninstall --purge` leaves it, and a stale one makes the CLI dial a cluster that is gone
        b = R.mx(m, "nca", "install")
        ok = R.wait_until("socket", lambda: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, 1)
        return m, a[0], b[0], bool(ok)

    with cf.ThreadPoolExecutor(5) as ex:
        res = list(ex.map(one, M))
    for m in M:
        rc, st = R.nca(m, "status")
        if not (rc == 0 and isinstance(st, dict) and not st.get("local", {}).get("initialised")):
            log(logf, f"reset: {m} not idle: {rc} {str(st)[:100]}")
            return False
    return True


def run_seed(p, outdir, logf, live=False):
    """One seed. Returns a dict with every observation; ``fail`` lists the expectations that did not hold."""
    seed, init = p["seed"], p["init"]
    rec = {"seed": seed, "plan": p, "load_start": load(), "t_start": time.time(), "fail": [], "obs": {}}
    obs, fail = rec["obs"], rec["fail"]

    def expect(name, cond, detail=""):
        obs[name] = {"ok": bool(cond), "detail": detail}
        if not cond:
            fail.append(f"{name}: {detail}")
        return bool(cond)

    key = None
    sampler = None
    try:
        # ---- setup: init, three joins, settle -------------------------------------------------------------------
        t = time.time()
        key = R.init_cluster(init, f"coo019-s{seed}", f"coo019-s{seed}")
        ids = {init: R.nca(init, "status")[1]["local"]["machine"]}   # machine IDs follow the order of enrolment, not the name m1..m5
        obs["init_s"] = round(time.time() - t, 1)
        join_s = []
        for j in p["joined"]:
            rc, body, secs = R.join(j["machine"], j["peer"], j["role"],
                                    ingress=live and j["machine"] == "m2")
            join_s.append([j["machine"], j["role"], j["peer"], rc, round(secs, 1)])
            if rc:
                raise RuntimeError(f"join of {j['machine']} exited {rc}: {str(body)[:150]}")
            ids[j["machine"]] = body["machine"]
            R.wait_until("joined machine active", lambda: any(x["id"] == ids[j["machine"]] and x["state"] == "active"
                                                              for x in machines_of(init, key)), 90, 1)
        obs["ids"] = ids
        obs["joins"] = join_s
        n_ctl = 1 + sum(j["role"] == "controller" for j in p["joined"])
        snap = settle(init, key, 4, n_ctl, "four machines")
        if not expect("S1 four machines active, voters complete, one leader", snap is not None,
                      "no stable state" if snap is None else ""):
            raise RuntimeError("setup did not settle")
        obs["setup_snapshot"] = {"leader": snap[0], "voters": snap[1], "raft_roles": snap[2], "load": load()}
        # E0: who holds the CA keys (the lengths of the stored values, never the values)
        held = {}
        for m in [init] + [j["machine"] for j in p["joined"]]:
            rc0, out0, _ = R.mx(m, "sqlite3", "-readonly", "/var/lib/nca/local.db",
                                "select key||'='||length(value) from identity where key in ('ca.key','worker_ca.key')")
            held[m] = {ln.split("=")[0]: int(ln.split("=")[1]) for ln in out0.decode().split() if "=" in ln} if rc0 == 0 else {"error": rc0}
        obs["ca_keys_held"] = held
        ctrl = [init] + [j["machine"] for j in p["joined"] if j["role"] == "controller"]
        expect("E0 every controller holds the cluster CA key and the worker CA key; a worker holds neither",
               all(held[m].get("ca.key", 0) > 0 and held[m].get("worker_ca.key", 0) > 0 for m in ctrl)
               and all(not held[m].get("ca.key") and not held[m].get("worker_ca.key") for m in held if m not in ctrl), json.dumps(held))

        # ---- make the init machine leader or follower (not in live mode: the natural state is taken) ----------------
        init_id, rem = ids[init], p["remaining_controllers"]
        ctrl = [init] + rem
        want_leader = p["mode"] == "leader"
        tries = []
        for attempt in range(6):
            cur = api_for(rem[0], key).get("/v3/cluster/status")["leader_id"]
            if live or (cur == init_id) == want_leader:
                break
            victim = init if cur == init_id else next(m for m in ids if ids[m] == cur)
            vid = ids[victim]
            others = [m for m in ctrl if m != victim]
            t_stop = time.time()
            R.mx(victim, "nca", "stop")
            new = R.wait_until("new leader", lambda: next((s[1]["leader_id"] for s in (status_of(m, key) for m in others)
                                                             if s[0] == 200 and s[1]["leader_id"] not in (None, vid)), None), 60, 0.5)
            R.mx(victim, "nca", "start")
            tries.append([victim, round(t_stop - rec["t_start"], 1), "new leader after %.1f s" % (time.time() - t_stop) if new else "no new leader"])
            R.wait_until("socket", lambda: R.mx(victim, "test", "-S", "/run/nca/nca.sock")[0] == 0, 60, 1)
            if settle(others[0], key, 4, n_ctl, "after stop and start", timeout=SETTLE_S) is None:
                raise RuntimeError(f"cluster did not settle after stopping and starting {victim}")
        obs["role_restarts"] = tries
        before = api_for(rem[0], key).get("/v3/cluster/status")
        ms_before = machines_of(rem[0], key)
        obs["before"] = {"leader_id": before["leader_id"], "voter_ids": before["voter_ids"], "revision": before["revision"],
                         "init_raft_role": next(x["raft_role"] for x in ms_before if x["id"] == init_id),
                         "machines": [[x["id"][-1], x["role"], x["raft_role"], x["state"]] for x in ms_before]}
        if not live:
            expect("R1 init machine is " + p["mode"] + " when the leave starts",
                   (before["leader_id"] == init_id) == want_leader,
                   f"leader {before['leader_id']} init {init_id}")
        obs["init_was_leader"] = before["leader_id"] == init_id

        # ---- the leave -----------------------------------------------------------------------------------------
        sampler = Sampler(rem, key)
        sampler.start()
        time.sleep(1.5)
        t_leave = time.time()
        rec["load_leave"] = load()
        rc, out, err = R.mx(init, "nca", "machine", "leave", timeout=LEAVE_S + 30)
        t_left = time.time()
        text = out.decode(errors="replace").strip()
        obs["leave"] = {"rc": rc, "seconds": round(t_left - t_leave, 1), "last_line": text[-160:], "stderr": err.decode(errors="replace")[-120:]}
        expect("E1 `nca machine leave` exits 0 and says left", rc == 0 and " left cluster " in text, f"rc {rc}")
        st_init = R.nca(init, "status")[1]
        obs["init_status_after"] = {"initialised": (st_init.get("local") or {}).get("initialised") if isinstance(st_init, dict) else None,
                                    "left": bool((st_init.get("local") or {}).get("left")) if isinstance(st_init, dict) else None}

        # ---- the remaining machines keep a leader (E3) --------------------------------------------------------------
        valid = {ids[m] for m in rem}
        t_ok = None
        end = t_left + LEADER_AFTER_S
        while time.time() < end:
            sts = [status_of(m, key) for m in rem]
            if all(s[0] == 200 and s[1]["leader_id"] in valid and s[1]["quorum_available"] and init_id not in s[1]["voter_ids"] for s in sts):
                t_ok = time.time() - t_left
                obs["after_leave_status"] = [{k: s[1][k] for k in ("leader_id", "voter_ids", "quorum_available", "revision", "machine_count")} for s in sts]
                break
            time.sleep(0.5)
        expect("E3 every remaining controller names a leader among the remaining machines, with quorum and without the init machine in the voters",
               t_ok is not None, "never within %d s" % LEADER_AFTER_S if t_ok is None else f"after {t_ok:.2f} s")
        obs["leader_ok_after_s"] = None if t_ok is None else round(t_ok, 2)

        # ---- the init machine is gone: cut it off the network -----------------------------------------------------------
        if live:
            R.run(["docker", "stop", "-t", "10", R.ctr(init)])
            gone = R.run(["docker", "inspect", "-f", "{{.State.Running}}", R.ctr(init)])[1].strip() == b"false"
        else:
            R.run(["docker", "network", "disconnect", NET, R.ctr(init)])
            gone = R.ip(init) not in R.run(["docker", "network", "inspect", NET, "--format", "{{range .Containers}}{{.IPv4Address}} {{end}}"])[1].decode()
        expect("E2 the init machine is unreachable from here on (" + ("container stopped" if live else "disconnected from the network") + ")", gone)

        # ---- a write commits (E4) and is read everywhere (E5) -------------------------------------------------------------
        app_id = f"coo019-s{seed}"
        w_api = api_for(p["writer"], key)
        rev_before = w_api.get("/v3/cluster/status")["revision"]
        attempts, committed, first = 0, None, None
        end = t_left + WRITE_S
        while time.time() < end and committed is None:
            attempts += 1
            t0 = time.time()
            if live and attempts == 1:
                # the live run writes with the SDK, through the client container, to the writer
                rc2, out2, err2 = R.sdk(R.ip(p["writer"]), key,
                                        f"d = cluster.deploy(App({app_id!r}, image={IMG!r}, scale=0))\nprint(d.revision, d.action)", image=IMG)
                st_w, body_w = (200, {"revision": int(out2.split()[0]), "action": out2.split()[1]}) if rc2 == 0 and out2.split() else (0, (out2 + err2)[-200:])
            else:
                st_w, body_w = w_api.call("POST", "/v3/deploy", body={"resources": [{"kind": "app", "spec": {"id": app_id, "image": IMG, "scale": 0}}],
                                                                       "refresh_images": False, "dry_run": False, "adopt": []}, timeout=20)
            if first is None:
                first = {"status": st_w, "seconds": round(time.time() - t0, 2), "at_after_leave_s": round(t0 - t_left, 2)}
            if st_w == 200 and isinstance(body_w, dict) and body_w.get("action") in ("created", "updated", "unchanged"):
                committed = body_w
            else:
                time.sleep(1)
        obs["write"] = {"attempts": attempts, "first": first, "answer_revision": (committed or {}).get("revision"),
                        "action": (committed or {}).get("action"), "revision_before": rev_before, "via": p["writer"], "sdk": live}
        expect("E4 a write sent to a remaining controller commits (first attempt " + ("200" if first and first["status"] == 200 else str(first and first["status"])) + ")",
               committed is not None and committed["action"] == "created" and committed["revision"] > rev_before,
               f"attempts {attempts}")
        seen = {}
        end = time.time() + READ_S
        while time.time() < end and len(seen) < len(rem):
            for m in rem:
                if m in seen:
                    continue
                st_a, body_a = api_for(m, key).call("GET", f"/v3/apps/{app_id}", timeout=5)
                if st_a == 200:
                    seen[m] = round(time.time() - t_left, 2)
            time.sleep(0.5)
        revs = [status_of(m, key)[1].get("revision") for m in rem]
        obs["read_back"] = {"app_seen_after_leave_s": seen, "revisions": revs}
        expect("E5 the committed app is read through every remaining controller and their revisions are equal and at least the answer's",
               len(seen) == len(rem) and len(set(revs)) == 1 and committed is not None and revs[0] >= committed["revision"], f"seen {len(seen)}/{len(rem)} revisions {revs}")

        # ---- a token created afterwards enrols the fifth machine over TLS (E6, E7, E8) ---------------------------------------
        fifth, frole = p["fifth"], p["fifth_role"]
        t = time.time()
        token = R.invite(p["issuer"], frole)
        obs["invite_s"] = round(time.time() - t, 2)
        body = token.split("_", 1)[1]
        tok = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        init_addr = f"{R.ip(init)}:7400"
        obs["token"] = {"prefix": token.split("_", 1)[0], "peers": tok.get("peers"), "ca_fingerprint": tok.get("ca_fingerprint"),
                        "fingerprint_equals_cluster_ca": tok.get("ca_fingerprint") == ca_fingerprint(key), "issued_on": p["issuer"]}
        expect("E6 the token names the cluster CA and no peer is the init machine",
               obs["token"]["fingerprint_equals_cluster_ca"] and init_addr not in (tok.get("peers") or []) and bool(tok.get("peers")),
               f"peers {tok.get('peers')} init {init_addr}")
        t = time.time()
        try:
            rc_j, body_j = R.nca(fifth, "join", "--peer", f"{R.ip(p['join_peer'])}:7400", "--token-stdin", "--advertise", f"{R.ip(fifth)}:7400",
                                 input=(token + "\n").encode(), timeout=300)
        except subprocess.TimeoutExpired:
            rc_j, body_j = "no exit within 300 s", "the command did not return"   # the first control run stopped here; E7 must record it
        del token, body
        if isinstance(body_j, dict) and body_j.get("machine"):
            ids[fifth] = body_j["machine"]
        obs["join"] = {"rc": rc_j, "seconds": round(time.time() - t, 1), "via": p["join_peer"], "role": frole,
                       "answer": ({k: v for k, v in body_j.items() if k == "machine"} if isinstance(body_j, dict) else str(body_j)[:200])}
        expect("E7 `nca join` of the fifth machine through a remaining controller exits 0", rc_j == 0, str(body_j)[:150] if rc_j else "")
        listed = {}
        end = time.time() + ENROL_S
        while time.time() < end and len(listed) < len(rem):
            for m in rem:
                if m in listed:
                    continue
                ms = machines_of(m, key)
                row = next((x for x in ms if x["id"] == ids.get(fifth)), None)
                if row and row["state"] == "active" and len(ms) == 4 and not any(x["id"] == init_id for x in ms) \
                        and (frole == "worker" or row["raft_role"] is not None):
                    listed[m] = {"after_join_s": round(time.time() - t, 1), "role": row["role"], "raft_role": row["raft_role"]}
            time.sleep(1)
        obs["fifth_listed"] = listed
        expect("E8 every remaining controller lists the fifth machine active with its role, 4 machines, the init machine absent",
               len(listed) == len(rem) and all(v["role"] == frole for v in listed.values()), f"{len(listed)}/{len(rem)}")
        st5 = R.nca(fifth, "status")[1]
        loc = st5.get("local") if isinstance(st5, dict) else {}
        obs["fifth_status"] = {"initialised": loc.get("initialised"), "role": loc.get("role"), "machine": loc.get("machine"),
                               "cluster_id_equal": loc.get("cluster_id") == api_for(rem[0], key).get("/v3/cluster/status")["id"]}
        expect("E9 the fifth machine itself says it is enrolled in this cluster", bool(loc.get("initialised")) and obs["fifth_status"]["cluster_id_equal"]
               and loc.get("machine") == ids.get(fifth), str(obs["fifth_status"]))
        if frole == "controller":
            # real TLS: the handshake verifies against the cluster CA alone; the answer is the cluster's own
            ok5, rd = False, None
            end = time.time() + READ_S
            while time.time() < end and not ok5:
                try:
                    st_a, _ = api_for(fifth, key).call("GET", f"/v3/apps/{app_id}", timeout=5)
                    st_c, cs = api_for(fifth, key).call("GET", "/v3/cluster/status", timeout=5)
                    ok5 = st_a == 200 and st_c == 200 and cs["leader_id"] in valid
                    rd = [st_a, st_c]
                except Exception as e:  # noqa: BLE001
                    rd = repr(e)[:80]
                time.sleep(1)
            expect("E10 the fifth machine (a controller) serves the cluster API over TLS verified by the cluster CA and returns the write", ok5, str(rd))
        else:
            obs["E10"] = "worker: no admin listener to verify against the controllers' CA; not judged"
        # the cluster still has its leader after the fifth machine joined
        sts = [status_of(m, key) for m in rem]
        expect("E11 after the join every remaining controller still names a remaining leader with quorum",
               all(s[0] == 200 and s[1]["leader_id"] in valid and s[1]["quorum_available"] for s in sts), str([s[1] if s[0] != 200 else s[1]["leader_id"] for s in sts]))
        obs["end_status"] = [{k: s[1][k] for k in ("leader_id", "voter_ids", "quorum_available", "revision", "machine_count")} for s in sts if s[0] == 200]
        sampler.stop_ev.set()
        sampler.join(5)
        obs["leader_gaps"] = gaps(sampler.rows, rem, valid | {init_id}, t_leave)
        obs["leader_gaps_after_leave_end"] = gaps(sampler.rows, rem, valid, t_left)
        with gzip.open(os.path.join(outdir, f"samples-seed{seed}.json.gz"), "wt") as f:
            json.dump({"columns": ["t", "machine", "answered", "leader_id", "quorum_available", "voters", "revision", "error"],
                       "t_leave_start": t_leave, "t_leave_end": t_left, "rows": sampler.rows}, f)
    except Exception as e:  # noqa: BLE001
        fail.append(f"harness/step error: {repr(e)[:300]}")
        rec["error"] = repr(e)[:300]
        diag = {}
        for m in M:
            rc_j, out_j, _ = R.mx(m, "journalctl", "-u", "nca", "--no-pager", "-o", "cat", "--since", f"-{int(time.time() - rec['t_start']) + 5}s", timeout=60)
            diag[m] = [ln[:300] for ln in out_j.decode(errors="replace").splitlines() if " WARN " in ln or " ERROR " in ln or "warn" in ln[:40].lower()][-25:]
        rec["journal_warnings"] = diag
    finally:
        if sampler:
            sampler.stop_ev.set()
        rec["load_end"] = load()
        rec["seconds"] = round(time.time() - rec["t_start"], 1)
    return rec


def main():
    cmd = sys.argv[1]
    if cmd == "plan":
        print("leader seeds:", LEADER_SEEDS)
        for s in range(1, 51):
            p = plan(s)
            print(json.dumps(p))
        return
    outdir = sys.argv[2]
    os.makedirs(outdir, exist_ok=True)
    logf = open(os.path.join(outdir, "run.log"), "a")
    if cmd == "live":
        # the shape of `live enroll`: m1 init, m2 controller (ingress) via m1, m3 worker via m2, m4 controller via m2; m5 is the fifth
        p = {"seed": 0, "init": "m1", "mode": "natural", "joined": [{"machine": "m2", "role": "controller", "peer": "m1"},
             {"machine": "m3", "role": "worker", "peer": "m2"}, {"machine": "m4", "role": "controller", "peer": "m2"}],
             "topology": "live", "remaining_controllers": ["m2", "m4"], "fifth": "m5", "fifth_role": "controller",
             "issuer": "m4", "join_peer": "m2", "writer": "m2"}
        seeds = [(p, True)]
    else:
        seeds = [(plan(int(s)), False) for s in sys.argv[3:]]
    for p, live in seeds:
        log(logf, f"seed {p['seed']} start: init {p['init']} mode {p['mode']} topology {p['topology']} fifth {p['fifth']} as {p['fifth_role']}; load {load()}")
        if not reset_all(logf):
            log(logf, f"seed {p['seed']}: the fleet could not be made idle; stop")
            sys.exit(3)
        rec = run_seed(p, outdir, logf, live)
        with open(os.path.join(outdir, "seeds.jsonl"), "a") as f:
            f.write(json.dumps(rec) + "\n")
        log(logf, f"seed {p['seed']} done in {rec['seconds']} s, load {rec['load_start']} -> {rec['load_end']}: "
                  + ("PASS all" if not rec["fail"] else "FAIL " + " | ".join(rec["fail"])[:400]))
    # leave the fleet idle
    reset_all(logf)


if __name__ == "__main__":
    main()
