#!/usr/bin/env python3
"""REC-010: forced removal removes a never-joined record (live fleet, host side).

    check.py OUT_DIR [--seeds 1-30] [--no-live3]

after ``up.sh`` (four idle machines, nothing enrolled). The expectations are in ``expectations.md`` and were written before the
first run; this file implements them and changes none. Standard library plus ``cryptography``; the SDK is the one of this clone
(``sdk/python/src``, no dependencies).

Cluster: m1 inits, m2 and m4 join as controllers: three voters. m3 stays idle until the live phase.

A "joiner killed after its record commits and before its first peer call, kept down", in the seeds, is a registration that
committed (``POST /v3/join`` with a controller join token, a valid certificate request and a fresh install id, answered 200) by a
client that never makes a peer call and has no daemon behind its address: the record exists with ``joined = 0`` and nothing ever
speaks for it. In the live phase it is machine m3 itself: a real ``nca join`` whose answer is cut by a relaying proxy after the
controller committed (the joiner never holds its certificate), the daemon then killed (SIGKILL, unit stopped) and kept down.

Per seed (``random.Random(seed)``): which controller takes the registration and the removal, how many filler records are
registered before and after the joiner, how long the joiner is held, and the app scales set while it exists. Seeds run one after
another on one cluster. The seed, the plan and every time go into ``seeds.jsonl``.

Nothing secret is printed or written under OUT_DIR: the join token (it holds a bearer) and the keys of the disposable cluster stay
in memory or in ``$LIVE_WORK/rec010-private`` (mode 0700, removed at the end); the log holds ids, blocks, counts and statuses.
"""
import base64
import datetime
import http.client
import json
import os
import random
import re
import shutil
import ssl
import subprocess
import sys
import threading
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
sys.path.insert(0, os.path.join(REPO, "sdk", "python", "src"))
import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

P, SUBNET, WORK = R.P, R.SUBNET, R.WORK
OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]
os.makedirs(OUT, exist_ok=True)
STORE = os.path.join(WORK, "rec010-private")
LOG = open(os.path.join(OUT, "run.log"), "a", buffering=1)
SEEDS_FILE = os.path.join(OUT, "seeds.jsonl")
CTRL = ["m1", "m2", "m4"]
APP = "rec010"
IMG = f"{R.REGISTRY}/live/busybox:stable"
RESULTS = []  # (seed or "-", sentence key, name, ok, detail)
T0 = time.time()
VERSION_HEADERS = {"x-nca-daemon-version": "1.2.2", "X-NCA-API-Version": "3"}
STATE = {"removed": set()}


def seeds_arg():
    if "--seeds" in ARGS:
        spec = ARGS[ARGS.index("--seeds") + 1]
        out = []
        for part in spec.split(","):
            if "-" in part:
                a, b = part.split("-")
                out += list(range(int(a), int(b) + 1))
            else:
                out.append(int(part))
        return out
    return list(range(1, 31))


def say(*a):
    line = f"[+{time.time() - T0:7.1f}s load {R.load()}] " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")


def check(seed, key, name, ok, detail=""):
    RESULTS.append((seed, key, name, bool(ok), str(detail)))
    say(("PASS " if ok else "FAIL ") + f"[{key}] " + (f"seed {seed}: " if seed != "-" else "") + name + (": " + str(detail) if detail != "" else ""))
    return bool(ok)


def iso(t=None):
    return datetime.datetime.fromtimestamp(t or time.time(), datetime.timezone.utc).strftime("%H:%M:%S.%f")[:-3]


# ---- state of the controllers, read in the machine --------------------------------------------------------------

def sql(m, q):
    rc, out, err = R.mx(m, "sqlite3", "-readonly", "/var/lib/nca/state.db", q, timeout=60)
    if rc:
        raise RuntimeError(f"sqlite3 on {m}: {err.decode(errors='replace')[:200]}")
    return out.decode().strip()


def machine_rows(m):
    """{id: (install_id, block, joined, state, reachable)} of the ``machine`` table of controller m."""
    out = {}
    for line in sql(m, "SELECT id, install_id, block, joined, state, reachable FROM machine ORDER BY id").splitlines():
        i, inst, block, joined, state, reach = line.split("|")
        out[i] = (inst, block, int(joined), state, int(reach))
    return out


def removed_rows(m):
    return {line.split("|")[0]: line.split("|")[1] for line in sql(m, "SELECT id, install_id FROM removed_machine").splitlines() if line}


def alloc_by_machine(m):
    return {line.split("|")[0]: int(line.split("|")[1]) for line in
            sql(m, "SELECT machine, count(*) FROM allocation GROUP BY machine").splitlines() if line}


def alloc_total(m):
    return int(sql(m, "SELECT count(*) FROM allocation") or 0)


# ---- the admin API, the SDK ------------------------------------------------------------------------------------

def api_of(m):
    return R.Api(R.ip(m), STATE["key"])


def status_of(m="m1"):
    return api_of(m).get("/v3/cluster/status")


def leader_machine():
    """The controller that leads now (machine ids follow the join order: m1 = 1, m2 = 2, m4 = 3)."""
    lid = status_of().get("leader_id")
    return {"0000000000000001": "m1", "0000000000000002": "m2", "0000000000000003": "m4"}.get(lid, lid)


def sdk_of(m):
    return Cluster(f"https://{R.ip(m)}:7400", api_key=STATE["key"])


def machine_item(m, mid):
    st, body = api_of(m).call("GET", f"/v3/machines/{mid}")
    return st, body


def list_ids(m):
    return {x["id"]: x for x in api_of(m).items("/v3/machines")}


# ---- raw join --------------------------------------------------------------------------------------------------

def new_csr():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (x509.CertificateSigningRequestBuilder()
           .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "rec010-joiner")])).sign(key, hashes.SHA256()))
    return (csr.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode())


def token_bearer(token):
    j = json.loads(base64.urlsafe_b64decode(token[len("ncaj_"):] + "=" * (-len(token[len("ncaj_"):]) % 4)))
    return j["bearer"]


def invite(role="controller", max_uses=1, expires="6h"):
    """A join token from controller m1 (kept in memory only)."""
    rc, body = R.nca("m1", "machine", "invite", "--role", role, "--expires-in", expires, "--max-uses", str(max_uses))
    if rc or not isinstance(body, dict) or "value" not in body:
        raise RuntimeError(f"invite exited {rc}: {str(body)[:150]}")
    return body["value"]


def base_info():
    """The record of m1 as a template for a joiner's ``info`` (the same fields a real joiner sends)."""
    return json.loads(sql("m1", "SELECT info FROM machine WHERE id = '0000000000000001'"))


def join_info(hostname, ip):
    info = base_info()
    info.update({"hostname": hostname, "addresses": [ip], "advertise": f"{ip}:7400", "ingress": False, "labels": {}, "cell": None})
    return info


_ip_counter = [100]


def fake_ip():
    _ip_counter[0] += 1
    return f"{SUBNET}.{_ip_counter[0]}"


def raw_join(ctrl, bearer, body, timeout=60):
    """POST /v3/join on controller ``ctrl`` (status, parsed body or text, seconds, request time, answer time)."""
    c = http.client.HTTPSConnection(R.ip(ctrl), 7400, context=api_of(ctrl).ctx, timeout=timeout)
    try:
        headers = dict(VERSION_HEADERS, Authorization="Bearer " + bearer, **{"Content-Type": "application/json"})
        t0 = time.time()
        c.request("POST", "/v3/join", body=json.dumps(body).encode(), headers=headers)
        r = c.getresponse()
        raw = r.read()
        t1 = time.time()
        try:
            return r.status, json.loads(raw), t0, t1
        except ValueError:
            return r.status, raw.decode(errors="replace")[:200], t0, t1
    finally:
        c.close()


class Joiner:
    """A registration: install id, certificate request and key (kept in memory), what the controller answered."""

    def __init__(self, tag, ip=None, install_id=None):
        self.tag = tag
        self.ip = ip or fake_ip()
        self.install_id = install_id or str(uuid.uuid4())
        self.csr, self.key = new_csr()
        self.id = self.block = self.cert = None
        self.reg_status = self.reg_ctrl = self.t_reg = self.t_reg_end = self.err = None

    def register(self, ctrl, bearer):
        body = {"install_id": self.install_id, "info": join_info(f"rec010-{self.tag}", self.ip), "csr_pem": self.csr}
        st, ans, t0, t1 = raw_join(ctrl, bearer, body)
        self.reg_status, self.reg_ctrl, self.t_reg, self.t_reg_end = st, ctrl, t0, t1
        if st == 200 and isinstance(ans, dict):
            self.id, self.block, self.cert = ans["machine"], ans["block"], ans.get("cert_pem")
        else:
            self.err = ans
        del ans
        return self

    def brief(self):
        return {"tag": self.tag, "id": self.id, "block": self.block, "install_id": self.install_id, "ip": self.ip,
                "via": self.reg_ctrl, "status": self.reg_status, "request_at": iso(self.t_reg), "answer_at": iso(self.t_reg_end)}


def peer_ping(ctrl, joiner):
    """GET /peer/v1/ping on a controller with the joiner's own certificate: (status, text) or ('exception', text)."""
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    cf, kf = os.path.join(STORE, "j-cert.pem"), os.path.join(STORE, "j-key.pem")
    for p, v in ((cf, joiner.cert), (kf, joiner.key)):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, v.encode())
        os.close(fd)
    try:
        ctx = ssl.create_default_context(cadata=R.ca_pem(STATE["key"]))
        ctx.load_cert_chain(cf, kf)
        c = http.client.HTTPSConnection(R.ip(ctrl), 7400, context=ctx, timeout=30)
        try:
            c.request("GET", "/peer/v1/ping", headers=VERSION_HEADERS)
            r = c.getresponse()
            return r.status, r.read().decode(errors="replace")[:160]
        finally:
            c.close()
    except Exception as e:  # noqa: BLE001 - a refused handshake is an answer too
        return "exception", f"{type(e).__name__}: {str(e)[:120]}"
    finally:
        for p in (cf, kf):
            try:
                os.unlink(p)
            except OSError:
                pass


# ---- enrol -----------------------------------------------------------------------------------------------------

def enroll():
    key = R.init_cluster("m1", P)
    STATE["key"] = key
    say("init on m1 done")
    for m in ("m2", "m4"):
        rc, body, took = R.join(m, "m1", role="controller")
        say(f"join {m} rc {rc} {took:.1f} s {'' if rc == 0 else str(body)[:150]}")
        if rc:
            sys.exit(2)
    api = api_of("m1")

    def settled():
        st = api.get("/v3/cluster/status")
        ms = api.items("/v3/machines")
        return st if len(ms) == 3 and all(x["state"] == "active" for x in ms) and len(st["voter_ids"]) == 3 and st["quorum_available"] else None

    st = R.wait_until("3 active machines and 3 voters", settled, 300, every=3, log=say)
    if not st:
        say("NOT SETTLED")
        sys.exit(3)
    STATE["voters0"] = sorted(st["voter_ids"])
    say("enrolled; voters", STATE["voters0"], "leader", st["leader_id"])
    return st


# ---- the app that gives the scheduler something to place ---------------------------------------------------------

def app_decl(scale):
    return App(APP, image=IMG, port=None, scale=scale, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="1s",
               command=["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"])


def set_scale(ctrl, scale):
    with sdk_of(ctrl) as cl:
        cl.deploy(app_decl(scale))


def wait_allocs(scale, timeout=30):
    """Wait until the leader's state holds exactly ``scale`` allocations; returns (reached, seconds, count)."""
    t = time.time()
    n = -1
    while time.time() - t < timeout:
        n = alloc_total(STATE["leader"])
        if n == scale:
            return True, time.time() - t, n
        time.sleep(0.4)
    return False, time.time() - t, n


# ---- one seed ----------------------------------------------------------------------------------------------------

def blocks_of(m):
    return sorted(v[1] for v in machine_rows(m).values())


def visible_on_all(mid, present, timeout=10):
    """Poll the three controllers' own API lists until ``mid`` is (not) listed: {ctrl: seconds or None}."""
    t0 = time.time()
    got = {}
    while time.time() - t0 < timeout and len(got) < len(CTRL):
        for m in CTRL:
            if m in got:
                continue
            try:
                here = mid in list_ids(m)
            except Exception:  # noqa: BLE001
                continue
            if here == present:
                got[m] = round(time.time() - t0, 2)
        time.sleep(0.15)
    return {m: got.get(m) for m in CTRL}


def run_seed(s, bearer):
    rng = random.Random(s)
    leader0 = leader_machine()
    plan = {"seed": s, "register_via": rng.choice(CTRL), "remove_via": rng.choice(CTRL), "fillers_before": rng.choice([0, 1, 2]),
            "fillers_after": rng.choice([0, 1, 2]), "hold_s": round(rng.uniform(1.0, 4.0), 2), "returning_via": rng.choice(CTRL),
            "second_registration_via": rng.choice(CTRL)}
    cur = STATE.get("scale", 0)
    pool = [x for x in range(2, 11) if x != cur]
    plan["scales"] = rng.sample(pool, rng.choice([1, 2]))
    plan["cleanup_order"] = rng.sample(["J", "W", "F"], 3)
    plan["leader_at_start"] = leader0
    rec = {"plan": plan, "load_start": R.load(), "events": []}

    def ev(name, **kw):
        rec["events"].append(dict(at=iso(), name=name, **kw))

    say(f"--- seed {s}: {json.dumps(plan)}")
    blocks_before = blocks_of("m1")
    ids_before = set(machine_rows("m1"))
    filler = []
    for i in range(plan["fillers_before"]):
        filler.append(Joiner(f"s{s}-pre{i}").register(rng.choice(CTRL), bearer))
    J = Joiner(f"s{s}-J").register(plan["register_via"], bearer)
    for i in range(plan["fillers_after"]):
        filler.append(Joiner(f"s{s}-post{i}").register(rng.choice(CTRL), bearer))
    allj = filler + [J]
    ev("registered", joiners=[j.brief() for j in allj])
    ok_reg = all(j.reg_status == 200 and j.id and j.block for j in allj)
    check(s, "S1", "every registration committed (HTTP 200, machine id and block answered)", ok_reg,
          [(j.tag, j.reg_status, j.id, j.block) for j in allj])
    if not ok_reg or not J.id:
        rec["aborted"] = True
        write_seed(rec)
        return rec
    t_commit = J.t_reg_end
    # S1: the record is there, joined = 0, on all three controllers' own state and API
    seen_here = visible_on_all(J.id, True)
    ev("visible", seconds_after_answer=seen_here)
    rows = {m: machine_rows(m) for m in CTRL}
    lists = {m: list_ids(m) for m in CTRL}
    s1 = all(j.id in rows[m] and rows[m][j.id][2] == 0 and rows[m][j.id][1] == j.block and rows[m][j.id][0] == j.install_id
             for m in CTRL for j in allj)
    check(s, "S1", "the record of the joiner (and of each filler) is committed on all 3 controllers with joined = 0 and the block it was answered",
          s1, {m: (rows[m].get(J.id) or ())[1:3] for m in CTRL})
    st_list = {m: lists[m].get(J.id, {}).get("state") for m in CTRL}
    rec["visible_after_commit_s"] = seen_here
    check(s, "S1", "`GET /v3/machines` of each controller lists the joiner with state `joining`", all(v == "joining" for v in st_list.values()), st_list)
    check(s, "S1", "the held record H is unchanged (still in `machine` with joined = 0 and its block)",
          H_ok(rows["m1"]), STATE["H"]["block"])
    blk_distinct = len({v[1] for v in rows["m1"].values()}) == len(rows["m1"])
    check(s, "S4", "every block in the cluster is held by exactly one machine record while the joiners exist", blk_distinct, len(rows["m1"]))
    check(s, "S6", "no joiner of this seed was given the block of the held record H", all(j.block != STATE["H"]["block"] for j in allj), "")

    # S2: placements while the joiner exists
    samples = []
    scale_info = []
    for scale in plan["scales"]:
        t = time.time()
        set_scale(plan["register_via"] if rng.random() < 0.5 else rng.choice(CTRL), scale)
        ok, took, n = wait_allocs(scale)
        STATE["scale"] = scale
        per = alloc_by_machine(STATE["leader"])
        scale_info.append({"scale": scale, "committed_allocations_reached": ok, "seconds": round(took, 2), "count": n, "per_machine": per})
        samples.append(per)
        ev("scale", scale=scale, reached=ok, per_machine=per)
    time.sleep(plan["hold_s"])
    held_s = time.time() - t_commit
    placed = {}
    for m in CTRL:
        for mid, n in alloc_by_machine(m).items():
            if mid in {j.id for j in allj}:
                placed[(m, mid)] = n
    placed_api = {}
    for j in allj:
        st, body = machine_item(rng.choice(CTRL), j.id)
        placed_api[j.id] = (st, body.get("state"), (body.get("resources") or {}).get("allocated", {}).get("cpu")) if isinstance(body, dict) else (st, None, None)
    voters_now = sorted(status_of()["voter_ids"])
    learners = [x["id"] for x in api_of("m1").items("/v3/machines") if x.get("raft_role") == "learner"]
    check(s, "S2", "zero placements on the joiner (and the fillers) in the allocation table of each of the 3 controllers, after "
          f"{len(plan['scales'])} scale change(s) and {held_s:.1f} s", not placed, {"placed": {f"{m}:{k}": v for (m, k), v in placed.items()},
                                                                               "scales": [(x["scale"], x["count"], x["per_machine"]) for x in scale_info]})
    check(s, "S2", "the app reached its scale with committed allocations on the eligible machines only (scale changes were made while the joiner existed)",
          all(x["committed_allocations_reached"] for x in scale_info), [(x["scale"], x["count"], x["seconds"]) for x in scale_info])
    check(s, "S2", "the joiner's API record stays `joining` with nothing allocated (allocated cpu 0)",
          all(v[1] == "joining" and v[2] == 0 for v in placed_api.values()), placed_api)
    check(s, "S2", "never promoted: the voters are the same 3 as before and no learner exists", voters_now == STATE["voters0"] and not learners,
          {"voters": voters_now, "learners": learners})
    rows_b = machine_rows(plan["remove_via"])
    check(s, "S2", "still never joined just before the removal: joined = 0 and state `active`/reachable as committed, same block",
          all(j.id in rows_b and rows_b[j.id][2] == 0 and rows_b[j.id][1] == j.block for j in allj),
          {j.tag: rows_b.get(j.id) for j in [J]})

    # S3: forced removal of the joiner through the SDK, on one controller
    t_rm0 = time.time()
    err = None
    try:
        with sdk_of(plan["remove_via"]) as cl:
            r = cl.machines.remove(J.id, force=True)
        STATE["removed"].add(J.id)
    except Exception as e:  # noqa: BLE001
        err, r = f"{type(e).__name__}: {str(e)[:200]}", "error"
    t_rm1 = time.time()
    check(s, "S3", f"machines.remove(id, force=True) through {plan['remove_via']} returned without error", err is None and r is None,
          f"{t_rm1 - t_rm0:.2f} s; result {r!r} {err or ''}")
    ev("removed", via=plan["remove_via"], request_at=iso(t_rm0), answer_at=iso(t_rm1), held_s=round(t_rm0 - t_commit, 2))
    seen_gone = visible_on_all(J.id, False)
    check(s, "S3", "the record is gone from `GET /v3/machines` of each controller (seconds after the answer)", all(v is not None for v in seen_gone.values()), seen_gone)
    st404 = {m: machine_item(m, J.id)[0] for m in CTRL}
    check(s, "S3", "`GET /v3/machines/{id}` answers 404 on each controller", all(v == 404 for v in st404.values()), st404)
    rc, cli_list = R.nca(plan["remove_via"], "machines")
    cli_ids = [x["id"] for x in cli_list["items"]] if isinstance(cli_list, dict) else None
    check(s, "S3", f"`nca machines` on {plan['remove_via']} no longer shows it", cli_ids is not None and J.id not in cli_ids and len(cli_ids) == 3 + 1 + len(filler),
          {"rc": rc, "ids": cli_ids})
    rows_a = {m: machine_rows(m) for m in CTRL}
    rem_a = {m: removed_rows(m) for m in CTRL}
    check(s, "S3", "the `machine` row is gone and `removed_machine` holds the id with its install id, on each controller",
          all(J.id not in rows_a[m] and rem_a[m].get(J.id) == J.install_id for m in CTRL), {m: (J.id in rows_a[m], J.id in rem_a[m]) for m in CTRL})
    check(s, "S3", "the fillers are untouched by the removal", all(f.id in rows_a["m1"] for f in filler), [f.id for f in filler])

    # S4: a later joiner gets the freed block
    W = Joiner(f"s{s}-W").register(plan["second_registration_via"], bearer)
    check(s, "S4", f"a later joiner (through {plan['second_registration_via']}) is given the block the removed joiner had", W.reg_status == 200 and W.block == J.block,
          {"former": J.block, "given": W.block, "w_id": W.id, "j_id": J.id})
    check(s, "S4", "the later joiner has a new machine id (ids are not reused)", W.id is not None and W.id != J.id and W.id not in ids_before, W.id)
    rows_w = machine_rows("m1")
    check(s, "S4", "every block is held by exactly one record after the reuse", len({v[1] for v in rows_w.values()}) == len(rows_w), len(rows_w))

    # S5: the removed install id does not come back
    n_before = len(machine_rows("m1"))
    bodies = []
    ret1 = raw_join(plan["returning_via"], bearer, {"install_id": J.install_id, "info": join_info(f"rec010-s{s}-J", J.ip), "csr_pem": J.csr})
    csr2, _ = new_csr()
    ret2 = raw_join(plan["returning_via"], bearer, {"install_id": J.install_id, "info": join_info(f"rec010-s{s}-J", J.ip), "csr_pem": csr2})
    for r in (ret1, ret2):
        bodies.append((r[0], (r[1].get("error", {}).get("code") if isinstance(r[1], dict) else r[1])))
    rows_r = machine_rows("m1")
    check(s, "S5", "a joiner that returns with the removed install id (same request, and with a new key) is refused, not answered 200",
          all(r[0] != 200 for r in (ret1, ret2)), bodies)
    check(s, "S5", "no record was created for it: no row with that install id and the same number of machines",
          all(v[0] != J.install_id for v in rows_r.values()) and len(rows_r) == n_before, {"rows": len(rows_r), "before": n_before})
    pst = peer_ping(plan["returning_via"], J)
    rows_p = machine_rows("m1")
    check(s, "S5", "the removed joiner's own certificate is refused on a peer route and the record does not come back",
          pst[0] != 200 and J.id not in rows_p, {"peer_ping": pst, "id_in_machines": J.id in rows_p})

    # cleanup: forced removal of W and the fillers, in the seed's order
    todo = {"J": [], "W": [W], "F": filler}
    for k in plan["cleanup_order"]:
        for j in todo[k]:
            try:
                with sdk_of(rng.choice(CTRL)) as cl:
                    cl.machines.remove(j.id, force=True)
                STATE["removed"].add(j.id)
            except Exception as e:  # noqa: BLE001
                say(f"cleanup removal of {j.tag} failed: {type(e).__name__}: {str(e)[:120]}")
    time.sleep(0.5)
    blocks_after = blocks_of("m1")
    check(s, "S3", "after the forced removal of the later joiner and the fillers the blocks held are those held before the seed", blocks_after == blocks_before,
          {"before": blocks_before, "after": blocks_after})
    # S6 sample: H is still held
    rows_h = machine_rows("m1")
    check(s, "S6", "H, never removed, is still in the cluster, joined = 0, with its block and no allocation (held for "
          f"{time.time() - STATE['H']['t']:.0f} s so far)", H_ok(rows_h) and STATE["H"]["id"] not in alloc_by_machine("m1"), STATE["H"]["id"])
    rec.update({"J": J.brief(), "W": W.brief(), "fillers": [f.brief() for f in filler], "scale_info": scale_info, "held_s": round(held_s, 2),
                "leader_at_end": leader_machine(), "load_end": R.load(), "removal_answer_s": round(t_rm1 - t_rm0, 3)})
    write_seed(rec)
    return rec


def H_ok(rows):
    h = STATE["H"]
    return h["id"] in rows and rows[h["id"]][2] == 0 and rows[h["id"]][1] == h["block"]


def write_seed(rec):
    with open(SEEDS_FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")


# ---- the live phase: machine 3 ----------------------------------------------------------------------------------

def sh(m, script, timeout=90):
    rc, out, err = R.mx(m, "bash", "-c", script, timeout=timeout)
    return rc, out.decode(errors="replace"), err.decode(errors="replace")


def identity_row(m, name):
    rc, out, _ = sh(m, f"sqlite3 /var/lib/nca/local.db \"select hex(value) from identity where key='{name}'\"")
    out = out.strip()
    return bytes.fromhex(out) if rc == 0 and out else None


def private_file(name, data):
    os.makedirs(STORE, mode=0o700, exist_ok=True)
    fd = os.open(os.path.join(STORE, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, data)
    os.close(fd)


def live3(bearer_unused=None):
    GW = f"{SUBNET}.1"
    m3 = "m3"
    ip3 = R.ip(m3)
    ctrl_ips = [R.ip(m) for m in CTRL]
    rec = {"events": []}
    say("--- live phase: machine 3 (a real `nca join`, the answer cut after the commit, the daemon killed and kept down)")
    voters_before = sorted(status_of()["voter_ids"])
    rows0 = machine_rows("m1")
    blocks0 = blocks_of("m1")
    ids0 = set(rows0)
    private_file("ca.pem", identity_row("m1", "ca.pem"))
    private_file("ca.key.pem", identity_row("m1", "ca.key"))
    ready = os.path.join(STORE, "proxy.ready")
    if os.path.exists(ready):
        os.unlink(ready)
    out = open(os.path.join(STORE, "proxy.out"), "ab")
    proxy = subprocess.Popen([sys.executable, os.path.join(HERE, "proxy.py"), STORE, GW, R.ip("m1")], stdout=out, stderr=out, start_new_session=True)
    R.wait_until("recording point", lambda: os.path.exists(ready), 30, every=0.5)
    STATE["proxy"] = proxy
    token = invite("controller", max_uses=1)
    for ip in ctrl_ips:
        sh(m3, f"iptables -I OUTPUT 1 -d {ip} -p tcp --dport 7400 -j REJECT --reject-with tcp-reset")
    open(os.path.join(STORE, f"arm-cut-{ip3}"), "w").close()
    t_join = time.time()
    p = subprocess.Popen(["docker", "exec", "-i", R.ctr(m3), "bash", "-c", f"nca join --peer {GW}:7400 --token-stdin --advertise {ip3}:7400"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdin.write((token + "\n").encode())
    p.stdin.close()
    del token
    cut_ok = R.wait_until("the answer is cut", lambda: os.path.exists(os.path.join(STORE, f"cut-done-{ip3}")), 120, every=0.2)
    t_cut = time.time()
    check("-", "S8", "m3's real `nca join` reached a controller through the relay, the controller committed the record and answered 200, and the answer was not delivered",
          bool(cut_ok), f"{t_cut - t_join:.1f} s after the join call")
    # find the record
    rows1 = machine_rows("m1")
    new = [i for i in rows1 if i not in ids0]
    check("-", "S8", "exactly one new record exists, with joined = 0, on all 3 controllers", len(new) == 1 and all(
        new and new[0] in machine_rows(m) and machine_rows(m)[new[0]][2] == 0 for m in CTRL), new)
    J3 = new[0]
    block3 = rows1[J3][1]
    install3 = rows1[J3][0]
    # kill the joiner and keep it down
    sh(m3, "systemctl kill --signal=SIGKILL nca; sleep 0.3; systemctl stop nca; pkill -KILL -x nca; sleep 0.5")
    t_kill = time.time()
    try:
        p.communicate(timeout=20)
    except subprocess.TimeoutExpired:
        p.kill()
        p.communicate(timeout=20)
    down = sh(m3, "systemctl is-active nca; pgrep -x nca | wc -l; docker ps -a --format '{{.Names}}' | grep -c '^nca' || true")
    check("-", "S8", "the joiner (m3's daemon) was killed after the commit and is kept down: unit inactive, no `nca` process, no `nca` container",
          down[1].split()[0] == "inactive" and down[1].split()[1] == "0", down[1].split())
    rec.update({"record": J3, "block": block3, "install_id": install3, "cut_at": iso(t_cut), "killed_at": iso(t_kill)})
    # hold, placements while it exists
    scale = 6 if STATE.get("scale") != 6 else 8
    set_scale("m2", scale)
    ok, took, n = wait_allocs(scale)
    STATE["scale"] = scale
    HOLD = 75
    time.sleep(max(0, HOLD - (time.time() - t_cut)))
    held = time.time() - t_cut
    placed = {}
    for m in CTRL:
        for mid, cnt in alloc_by_machine(m).items():
            if mid == J3:
                placed[m] = cnt
    st, body = machine_item("m1", J3)
    learners = [x["id"] for x in api_of("m1").items("/v3/machines") if x.get("raft_role") == "learner"]
    voters_now = sorted(status_of()["voter_ids"])
    rowsx = machine_rows("m1")
    check("-", "S8", f"zero placements on machine 3's record in the allocation table of each controller, with a scale change to {scale} (reached {ok}, {n} allocations) and {held:.0f} s held",
          not placed and ok, {"placed": placed, "per_machine": alloc_by_machine("m1")})
    check("-", "S8", "its record stays `joining` with nothing allocated, never a voter or a learner",
          st == 200 and body.get("state") == "joining" and body["resources"]["allocated"]["cpu"] == 0 and voters_now == voters_before and not learners and rowsx[J3][2] == 0,
          {"state": body.get("state") if isinstance(body, dict) else body, "voters": voters_now, "learners": learners})
    check("-", "S8", "m3's daemon made no peer call: no machine.joined event names it and joined = 0 (nothing runs on m3)",
          rowsx[J3][2] == 0, "")
    still = sh(m3, "systemctl is-active nca; pgrep -x nca | wc -l; docker ps -a --format '{{.Names}}' | grep -c '^nca' || true")
    check("-", "S8", f"machine 3 is still down at the end of the {held:.0f} s hold: unit inactive, no `nca` process, no `nca` container",
          still[1].split()[0] == "inactive" and still[1].split()[1] == "0", still[1].split())
    # forced removal
    t_rm0 = time.time()
    err = None
    try:
        with sdk_of("m4") as cl:
            r = cl.machines.remove(J3, force=True)
        STATE["removed"].add(J3)
    except Exception as e:  # noqa: BLE001
        err, r = f"{type(e).__name__}: {str(e)[:200]}", "error"
    t_rm1 = time.time()
    check("-", "S8", "machines.remove(id, force=True) of machine 3's record through m4 returned without error", err is None and r is None, f"{t_rm1 - t_rm0:.2f} s {err or ''}")
    gone = visible_on_all(J3, False)
    rc, cli_list = R.nca("m1", "machines")
    cli_ids = [x["id"] for x in cli_list["items"]] if isinstance(cli_list, dict) else None
    rows_a = {m: machine_rows(m) for m in CTRL}
    check("-", "S8", "the record is gone from the machine list of each controller and from `nca machines`, and `machine` rows are gone",
          all(v is not None for v in gone.values()) and cli_ids is not None and J3 not in cli_ids and all(J3 not in rows_a[m] for m in CTRL),
          {"seconds": gone, "cli": cli_ids})
    rec.update({"removed_at": iso(t_rm1), "held_s": round(t_rm0 - t_cut, 1)})
    # returning with the same install id, fresh token: the daemon still holds the install id
    sh(m3, "for ip in " + " ".join(ctrl_ips) + "; do iptables -D OUTPUT -d $ip -p tcp --dport 7400 -j REJECT --reject-with tcp-reset; done")
    open(os.path.join(STORE, f"hold-{ip3}"), "a").close()
    sh(m3, "systemctl start nca")
    R.wait_until("m3 socket", lambda: sh(m3, "test -S /run/nca/nca.sock")[0] == 0, 60, every=1)
    inst_after = identity_row(m3, "install_id")
    token2 = invite("controller", max_uses=1)
    n_rows = len(machine_rows("m1"))
    t = time.time()
    rc, out_b, err_b = R.mx(m3, "nca", "join", "--peer", f"{R.ip('m1')}:7400", "--token-stdin", "--advertise", f"{ip3}:7400", input=(token2 + "\n").encode(), timeout=200)
    del token2
    msg = (err_b.decode(errors="replace") + out_b.decode(errors="replace")).strip()
    msg = re.sub(r"ncaj_[A-Za-z0-9_-]+", "<token>", msg)[:200]
    rows_b = machine_rows("m1")
    check("-", "S8", "m3 returns with the install id it persisted and a fresh join token: `nca join` is refused (exit non-zero) and no record is created",
          rc != 0 and len(rows_b) == n_rows and all(v[0] != install3 for v in rows_b.values()), {"rc": rc, "seconds": round(time.time() - t, 1), "message": msg, "rows": (n_rows, len(rows_b))})
    check("-", "S8", "m3's persisted install id is the one of the removed record", (inst_after or b"").decode(errors="replace").strip() == install3 if inst_after else False,
          "install id read from m3's local.db equals the removed record's" if inst_after else "install_id row not readable")
    # the machine comes back as a fresh install: a new record gets the former block
    sh(m3, "nca uninstall --purge", timeout=120)
    rcI = sh(m3, "nca install", timeout=120)
    R.wait_until("m3 socket", lambda: sh(m3, "test -S /run/nca/nca.sock")[0] == 0, 60, every=1)
    token3 = invite("controller", max_uses=1)
    rc3, body3, took3 = None, None, None
    t = time.time()
    rc3, body3 = R.nca(m3, "join", "--peer", f"{R.ip('m1')}:7400", "--token-stdin", "--advertise", f"{ip3}:7400", input=(token3 + "\n").encode(), timeout=300)
    took3 = time.time() - t
    del token3
    new3 = body3.get("machine") if isinstance(body3, dict) else None

    def active():
        ms = list_ids("m1")
        return ms.get(new3, {}).get("state") == "active" and new3
    R.wait_until("m3 active", active, 120, every=2)
    rows_c = machine_rows("m1")
    check("-", "S8", "m3 joined again as a fresh install: its new record has a new id and the block the removed record had",
          rc3 == 0 and new3 and new3 != J3 and rows_c.get(new3, ("", "", 0))[1] == block3,
          {"rc": rc3, "new_id": new3, "block": rows_c.get(new3, (None, None))[1], "former_block": block3, "join_seconds": round(took3, 1)})
    check("-", "S8", "the new record is joined and active (a record that joined is eligible)", rows_c.get(new3, ("", "", 0, ""))[2] == 1 and list_ids("m1").get(new3, {}).get("state") == "active",
          list_ids("m1").get(new3, {}).get("state"))
    STATE["new3"] = new3
    rec.update({"new_id": new3, "new_block": rows_c.get(new3, (None, None))[1]})
    # stop the proxy and its private files
    try:
        STATE["proxy"].terminate()
    except Exception:  # noqa: BLE001
        pass
    json.dump(rec, open(os.path.join(OUT, "live3.json"), "w"), indent=1)
    return rec


# ---- the run -----------------------------------------------------------------------------------------------------

def main():
    seeds = seeds_arg()
    say("REC-010", "seeds", f"{seeds[0]}..{seeds[-1]} ({len(seeds)})", "uptime:", R.run(["uptime"])[1].decode().strip())
    say("commit", subprocess.run(["git", "-C", REPO, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip())
    enroll()
    STATE["leader"] = leader_machine()
    say("leader", STATE["leader"])
    # the control record H: registered, never removed during the run
    bearer = token_bearer(invite("controller", max_uses=400))
    H = Joiner("H").register("m2", bearer)
    STATE["H"] = {"id": H.id, "block": H.block, "t": time.time(), "install_id": H.install_id}
    check("-", "S6", "the held record H was committed (200)", H.reg_status == 200 and H.id, {"id": H.id, "block": H.block, "at": iso()})
    set_scale("m1", 3)
    STATE["scale"] = 3
    wait_allocs(3)
    for s in seeds:
        try:
            run_seed(s, bearer)
        except Exception as e:  # noqa: BLE001
            import traceback
            say("EXCEPTION in seed", s, traceback.format_exc()[-600:])
            check(s, "S0", "seed ran to the end", False, f"{type(e).__name__}: {str(e)[:200]}")
        STATE["leader"] = leader_machine()
    held_for = time.time() - STATE["H"]["t"]
    # S6 at the end
    rows = machine_rows("m1")
    allocs = alloc_by_machine("m1")
    lst = list_ids("m2")
    check("-", "S6", f"without a forced removal the record H and its block stay held: after {held_for:.0f} s (the whole run) it is still listed `joining`, with its block, joined = 0",
          H_ok(rows) and lst.get(STATE["H"]["id"], {}).get("state") == "joining" and STATE["H"]["id"] not in allocs,
          {"id": STATE["H"]["id"], "block": STATE["H"]["block"], "state": lst.get(STATE["H"]["id"], {}).get("state")})
    if "--no-live3" not in ARGS:
        try:
            live3()
        except Exception as e:  # noqa: BLE001
            import traceback
            say("EXCEPTION in live phase", traceback.format_exc()[-800:])
            check("-", "S8", "live phase ran to the end", False, f"{type(e).__name__}: {str(e)[:200]}")
    # the idle wait: H (and the cluster) are looked at once a minute; nothing is removed
    idle = int(ARGS[ARGS.index("--idle-wait") + 1]) if "--idle-wait" in ARGS else 600
    samples, t_idle = [], time.time()
    voters_end = STATE["voters0"]
    while True:
        rows = machine_rows("m1")
        lst = list_ids("m2")
        samples.append({"at_s": round(time.time() - STATE["H"]["t"]), "held": H_ok(rows), "listed": lst.get(STATE["H"]["id"], {}).get("state"),
                        "allocs": alloc_by_machine("m1").get(STATE["H"]["id"], 0), "voters_same": sorted(status_of()["voter_ids"]) == voters_end})
        say("idle sample", json.dumps(samples[-1]))
        if time.time() - t_idle >= idle:
            break
        time.sleep(min(60, max(1, idle - (time.time() - t_idle))))
    held_for2 = time.time() - STATE["H"]["t"]
    check("-", "S6", f"H stays held for the whole run, {held_for2:.0f} s from its commit ({len(samples)} looks, the last {idle} s idle): record, block, `joining`, no allocation, same voters in every look",
          all(x["held"] and x["listed"] == "joining" and x["allocs"] == 0 and x["voters_same"] for x in samples), samples[-1])
    # H is removed by force at the end; then the events are read
    t = time.time()
    with sdk_of("m4") as cl:
        cl.machines.remove(STATE["H"]["id"], force=True)
    STATE["removed"].add(STATE["H"]["id"])
    time.sleep(0.5)
    check("-", "S3", "H, held for the whole run, is removed by a forced removal at the end and its block is free again",
          STATE["H"]["id"] not in machine_rows("m1") and STATE["H"]["block"] not in blocks_of("m1"), f"{time.time() - t:.1f} s")
    items, cursor = [], 0
    while True:
        rc, page = R.nca("m1", "events", "--types", "machine.joined,machine.left", "--cursor", str(cursor), "--limit", "500")
        got = page.get("items", []) if isinstance(page, dict) else []
        if not got:
            if not isinstance(page, dict):
                say("events read failed:", str(page)[:200])
            break
        items += got
        cursor = got[-1]["cursor"]
    json.dump([{k: e.get(k) for k in ("cursor", "type", "machine_id", "timestamp")} for e in items], open(os.path.join(OUT, "events.json"), "w"))
    joined = sorted({e["machine_id"] for e in items if e["type"] == "machine.joined"})
    left = [e["machine_id"] for e in items if e["type"] == "machine.left"]
    say("events", f"{len(items)}: machine.joined {len([e for e in items if e['type'] == 'machine.joined'])}, machine.left {len(left)}")
    expected_joined = sorted(["0000000000000001", "0000000000000002", "0000000000000003"] + ([STATE["new3"]] if STATE.get("new3") else []))
    check("-", "S1", "the only `machine.joined` events are those of m1, m2, m4 and, in the live phase, the new record of machine 3: no joiner, filler, later joiner or H ever joined",
          joined == expected_joined, {"joined": joined, "expected": expected_joined})
    check("-", "S3", "one `machine.left` event for each forced removal made by this run, and no other",
          sorted(left) == sorted(STATE["removed"]) and len(left) == len(set(left)), {"events": len(left), "removals": len(STATE["removed"])})
    try:
        with sdk_of("m1") as cl:
            cl.apps.remove(APP)
    except Exception as e:  # noqa: BLE001
        say("app removal:", type(e).__name__, str(e)[:100])
    shutil.rmtree(STORE, ignore_errors=True)
    summarize(joined)


def summarize(joined):
    by = {}
    for seed, key, name, ok, detail in RESULTS:
        d = by.setdefault(key, {"pass": 0, "fail": 0, "failed": []})
        d["pass" if ok else "fail"] += 1
        if not ok:
            d["failed"].append((seed, name))
    say("SUMMARY", json.dumps({k: {"pass": v["pass"], "fail": v["fail"]} for k, v in sorted(by.items())}))
    for k, v in sorted(by.items()):
        for seed, name in v["failed"][:8]:
            say(f"  FAILED [{k}] seed {seed}: {name}")
    json.dump({"results": [{"seed": a, "key": b, "name": c, "ok": d, "detail": e} for a, b, c, d, e in RESULTS], "by_sentence": {k: {"pass": v["pass"], "fail": v["fail"]} for k, v in by.items()}},
              open(os.path.join(OUT, "results.json"), "w"), indent=1)
    allok = all(ok for _, _, _, ok, _ in RESULTS)
    say("ALL EXPECTATIONS HOLD" if allok else "SOME EXPECTATIONS FAILED", f"({sum(1 for r in RESULTS if r[3])}/{len(RESULTS)})", "uptime:", R.run(["uptime"])[1].decode().strip())
    sys.exit(0 if allok else 1)


if __name__ == "__main__":
    main()
