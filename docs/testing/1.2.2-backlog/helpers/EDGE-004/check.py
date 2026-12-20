#!/usr/bin/env python3
"""EDGE-004 on a live fleet (host side): an exhausted pod CIDR refuses new joins.

    check.py OUT_DIR [--seeds 1-20] [--no-live] [--smoke]

Run it after ``fleet.sh up`` with FLEET_SIZE=5 (``run.sh`` does that). The fleet is idle at the start; this script resets the
machines itself (``nca uninstall --purge`` then ``nca install``) between seeds.

Part S ("simulated cluster, 20 seeds" of the record, run on the live fleet): for each seed, ``nca init --pod-cidr 100.64.0.0/27
--machine-prefix 29`` on m1 (4 blocks), m2 m3 m4 join (order, roles and peers drawn from the seed), an invite with ``max_uses=2``
(SDK ``machines.invite``) is used by the fifth machine m5 three times (through three different controllers, the same ``install_id``),
then one member leaves and m5 joins again.
Part L ("live cluster of 3 VMs at /28", 2 blocks): m1 init, m2 joins, an app of 2 pods runs, m3 is refused three times (m1, m2, m1),
then m2 leaves (a refusal is also tried while m2 is listed ``left``), and m3 joins with the freed block.

Everything is written to OUT_DIR: ``check.log``, ``results.json`` (every check of every seed, with the values), ``seeds/<n>.json``
(the draw and the raw observations of a seed). No key, token value or secret is printed or stored (the join token value lives in a
Python variable and goes to ``nca join`` on stdin; the admin key stays under $LIVE_WORK).
"""
import gzip
import hashlib
import json
import os
import random
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]
SMOKE = "--smoke" in ARGS
NO_LIVE = "--no-live" in ARGS
SEEDS = list(range(1, 21))
for i, a in enumerate(ARGS):
    if a == "--seeds":
        lo, _, hi = ARGS[i + 1].partition("-")
        SEEDS = list(range(int(lo), int(hi or lo) + 1))
os.makedirs(os.path.join(OUT, "seeds"), exist_ok=True)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
RESULTS = []  # {part, seed, name, ok, detail}
T0 = time.time()
ALL = ["m1", "m2", "m3", "m4", "m5"]
CIDR_S, CIDR_L = "100.64.0.0/27", "100.64.0.0/28"
IMG = f"{R.REGISTRY}/live/busybox:stable"


def say(msg):
    LOG.write(f"[{time.time() - T0:7.1f}s load {R.load()}] {msg}\n")


def check(part, seed, name, ok, detail=""):
    RESULTS.append({"part": part, "seed": seed, "name": name, "ok": bool(ok), "detail": detail})
    say(f"{'PASS' if ok else 'FAIL'} {part}{'' if seed is None else ' seed ' + str(seed)} {name}: {str(detail)[:300]}")
    return bool(ok)


def strip_ids(msg):
    return re.sub(r"\s*\(request req_[0-9a-f]+\)", "", msg).strip()


# ---- the fleet ------------------------------------------------------------------------------------------------

def reset_one(m):
    rc, _, e = R.mx(m, "nca", "uninstall", "--purge", timeout=240)
    rc2, _, e2 = R.mx(m, "nca", "install", timeout=240)
    ok = R.wait_until(f"socket {m}", lambda: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0, 90, 1)
    return m, rc, rc2, bool(ok), (e + e2).decode(errors="replace")[-200:]


def reset_all(machines):
    t = time.time()
    with ThreadPoolExecutor(len(machines)) as ex:
        res = list(ex.map(reset_one, machines))
    bad = [r for r in res if r[1] or r[2] or not r[3]]
    say(f"reset {machines}: {time.time() - t:.1f} s, failures {bad}")
    return not bad, round(time.time() - t, 1)


def state_rows(m):
    """The stored state of controller ``m``: machine rows and a digest of the token table (ids and uses_left)."""
    sql = ("select id, install_id, state, joined, block from machine order by id;")
    rc, o, e = R.mx(m, "sqlite3", "-cmd", ".timeout 5000", "-readonly", "-separator", "|", "/var/lib/nca/state.db", sql)
    machines = o.decode().strip().splitlines() if rc == 0 else [f"ERR rc={rc} {e.decode()[:80]}"]
    rc, o, e = R.mx(m, "sqlite3", "-cmd", ".timeout 5000", "-readonly", "-separator", "|", "/var/lib/nca/state.db",
                    "select id, coalesce(uses_left, 'null') from token order by id;")
    tokens = o.decode().strip().splitlines() if rc == 0 else [f"ERR rc={rc} {e.decode()[:80]}"]
    return machines, tokens


def token_row(tokens, tid):
    for line in tokens:
        a, _, b = line.partition("|")
        if a == tid:
            return b
    return None


def api_snapshot(api):
    ms = api.items("/v3/machines")
    mach = sorted((m["id"], m["state"], m["role"], m["address"]) for m in ms)
    toks = {t["id"]: t.get("uses_left") for t in api.items("/v3/tokens")}
    ev = api.get("/v3/events", {"limit": 1000})
    items = ev.get("items", ev) if isinstance(ev, dict) else ev
    return {"machines": mach, "tokens": toks, "events": len(items), "last_event": json.dumps(items[-1], sort_keys=True)[:200] if items else None}


def digest(x):
    return hashlib.sha256(json.dumps(x, sort_keys=True).encode()).hexdigest()[:16]


def read_install_id(m):
    rc, o, e = R.mx(m, "sqlite3", "-readonly", "/var/lib/nca/local.db", "select cast(value as text) from identity where key='install_id'")
    return o.decode().strip() if rc == 0 else f"ERR{rc}"


def sdk_invite(endpoint_ip, key, max_uses):
    """``cluster.machines.invite(max_uses=...)`` through the SDK in the client container. Returns (id, value, uses_left).
    The value stays in memory of this process."""
    code = (f"t = cluster.machines.invite(max_uses={max_uses}, expires_in='60m')\n"
            "print(t.id)\nprint(t.value)\nprint(t.uses_left)")
    rc, out, err = R.sdk(endpoint_ip, key, code, IMG)
    lines = out.split("\n")
    if rc or len(lines) < 3:
        raise RuntimeError(f"invite failed rc={rc}: {err[-200:]}")
    return lines[0].strip(), lines[1].strip(), int(lines[2])


def join_try(m, peer, token):
    """``nca --json join`` on ``m`` through ``peer``: (rc, parsed error code, message with request ids stripped, seconds, t_start, t_end)."""
    t0 = time.time()
    rc, out, err = R.mx(m, "nca", "--json", "join", "--peer", f"{R.ip(peer)}:7400", "--token-stdin", "--advertise", f"{R.ip(m)}:7400",
                        input=(token + "\n").encode(), timeout=240)
    t1 = time.time()
    text = (out + err).decode(errors="replace").replace(token, "***")
    code = msg = None
    try:
        body = json.loads(err.decode() or out.decode())
        if "error" in body:
            code, msg = body["error"].get("code"), body["error"].get("message")
        else:
            code, msg = None, json.dumps(body)
    except ValueError:
        msg = text.strip()[:300]
    return {"rc": rc, "code": code, "message": strip_ids(msg or ""), "seconds": round(t1 - t0, 2), "t_start": round(t0, 3), "t_end": round(t1, 3), "raw_head": text.strip()[:200]}


def cli_machines(peer):
    rc, out, err = R.mx(peer, "nca", "--json", "machines")
    try:
        items = json.loads(out)["items"]
    except ValueError:
        return None
    return sorted((i["id"], i["state"]) for i in items)


def docker_net_block(m):
    rc, o, e = R.mx(m, "docker", "network", "inspect", "nca", "--format", "{{range .IPAM.Config}}{{.Subnet}}{{end}}")
    return o.decode().strip() if rc == 0 else None


def leader_of(api):
    for m in api.items("/v3/machines"):
        if m.get("raft_role") == "leader":
            return m["id"]
    return None


def mid(m):
    return f"{int(m[1:]):016d}"


def active_n(api, n):
    return lambda: R.machines_active(api, n)


# ---- one refusal attempt, with every check the record names -------------------------------------------------

def refusal(part, seed, tag, joiner, peer, token, tid, base, api, controllers, expect_uses, obs, observed_count):
    """One refused ``nca join``: the answer, and everything that must not have changed."""
    r = join_try(joiner, peer, token)
    obs[tag] = {"peer": peer, **r}
    check(part, seed, f"{tag} refused (exit code not 0)", r["rc"] != 0, f"rc {r['rc']} via {peer} in {r['seconds']} s")
    check(part, seed, f"{tag} error code is conflict", r["code"] == "conflict", r["code"])
    check(part, seed, f"{tag} error names the pod CIDR", "pod cidr" in r["message"].lower(), r["message"])
    obs[tag]["message_has_cidr_value"] = (CIDR_S in r["message"]) or (CIDR_L in r["message"])
    ref = obs.get("a1", obs[tag])
    check(part, seed, f"{tag} same result as a1 (code, message)", (r["code"], r["message"]) == (ref["code"], ref["message"]), r["message"])
    iid = read_install_id(joiner)
    if tag == "a1":
        obs["install_id"] = iid
        check(part, seed, "a1 install_id is a uuid", bool(re.fullmatch(r"[0-9a-f-]{36}", iid)), iid)
    else:
        check(part, seed, f"{tag} same install_id as a1", iid == obs["install_id"], iid)
    time.sleep(1.0)
    snap = api_snapshot(api)
    check(part, seed, f"{tag} machines of the API unchanged ({len(base['api']['machines'])})", snap["machines"] == base["api"]["machines"], f"{len(snap['machines'])} machines")
    check(part, seed, f"{tag} no event written", (snap["events"], snap["last_event"]) == (base["api"]["events"], base["api"]["last_event"]),
          f"{snap['events']} events, was {base['api']['events']}")
    check(part, seed, f"{tag} uses_left of the invite is {expect_uses} (API)", snap["tokens"].get(tid) == expect_uses, snap["tokens"].get(tid))
    check(part, seed, f"{tag} token table of the API unchanged", snap["tokens"] == base["api"]["tokens"], "")
    for c in controllers:
        mach, toks = state_rows(c)
        check(part, seed, f"{tag} stored machine rows of {c} unchanged ({len(base['stored'][c][0])})", mach == base["stored"][c][0], f"{len(mach)} rows")
        check(part, seed, f"{tag} stored uses_left of the invite on {c} is {expect_uses}", token_row(toks, tid) == str(expect_uses), token_row(toks, tid))
        check(part, seed, f"{tag} stored token table of {c} unchanged", toks == base["stored"][c][1], digest(toks))
    cm = cli_machines(peer)
    check(part, seed, f"{tag} `nca machines` on {peer} shows {observed_count} active machines", cm is not None and len(cm) == observed_count and all(s == "active" for _, s in cm), cm)
    rc, o, e = R.mx(joiner, "nca", "--json", "status")
    st = {}
    try:
        st = json.loads(o)
    except ValueError:
        pass
    check(part, seed, f"{tag} the refused machine is not enrolled", st.get("local", {}).get("initialised") is False and st.get("cluster") is None, st.get("local"))
    return r


def baseline(api, controllers, tid):
    return {"api": api_snapshot(api), "stored": {c: state_rows(c) for c in controllers}}


def stable_baseline(api, controllers, tid):
    prev = None
    for _ in range(15):
        b = baseline(api, controllers, tid)
        if prev is not None and digest([b["api"]["machines"], b["api"]["tokens"], b["stored"]]) == digest([prev["api"]["machines"], prev["api"]["tokens"], prev["stored"]]):
            return b
        prev = b
        time.sleep(1.0)
    return prev


# ---- part S: one seed -------------------------------------------------------------------------------------------

def run_seed(seed):
    part = "S"
    rng = random.Random(seed)
    order = rng.sample(["m2", "m3", "m4"], 3)
    roles = rng.sample(["controller", "controller", "worker"], 3)
    leaver = rng.choice(["m2", "m3", "m4"])
    inv_roll = rng.random()
    obs = {"seed": seed, "order": order, "roles": dict(zip(order, roles)), "leaver": leaver, "load_start": R.load(), "uptime_start": open("/proc/loadavg").read().strip()}
    t_seed = time.time()
    say(f"=== seed {seed}: join order {order} roles {roles}, leaver {leaver}")
    ok, secs = reset_all(ALL)
    check(part, seed, "fleet reset (5 machines idle)", ok, f"{secs} s")
    if not ok:
        return obs
    key = R.init_cluster("m1", f"e4s{seed}", "s", extra=["--pod-cidr", CIDR_S, "--machine-prefix", "29"])
    api = R.Api(R.ip("m1"), key)
    controllers = ["m1"]
    ids = {"m1": mid("m1")}  # machine ids follow the order of the joins, not the names
    for m, role in zip(order, roles):
        peer = rng.choice(controllers)
        rc, body, sec = R.join(m, peer, role=role)
        if isinstance(body, dict) and "machine" in body:
            ids[m] = body["machine"]
        obs.setdefault("joins", []).append({"machine": m, "role": role, "peer": peer, "rc": rc, "seconds": round(sec, 2)})
        check(part, seed, f"join of {m} as {role} via {peer}", rc == 0, f"rc {rc} {str(body)[:100]}")
        if role == "controller":
            controllers.append(m)
    check(part, seed, "four active machines", R.wait_until("4 active", active_n(api, 4), 120, 1), "")
    ms = api.items("/v3/machines")
    obs["leader"] = leader_of(api)
    obs["controllers"] = controllers
    obs["ids"] = ids
    mach_stored, _ = state_rows("m1")
    stored_blocks = {row.split("|")[0]: row.split("|")[4] for row in mach_stored}
    obs["blocks"] = stored_blocks
    expect_blocks = {f"100.64.0.{8 * i}/29" for i in range(4)}
    check(part, seed, "the 4 machines hold the 4 distinct blocks of /27", set(stored_blocks.values()) == expect_blocks, stored_blocks)
    check(part, seed, "every machine's own network subnet equals its block", all(docker_net_block(mm) == stored_blocks.get(ids.get(mm)) for mm in ["m1"] + order), "")
    # the invite of the record
    ep = rng.choice(controllers)
    tid, token, uses0 = sdk_invite(R.ip(ep), key, 2)
    obs["invite"] = {"endpoint": ep, "id": tid, "uses_left": uses0}
    check(part, seed, "invite(max_uses=2) has uses_left 2", uses0 == 2, uses0)
    time.sleep(2.0)
    base = stable_baseline(api, controllers, tid)
    check(part, seed, "baseline: uses_left 2 in the API and on every controller",
          base["api"]["tokens"].get(tid) == 2 and all(token_row(base["stored"][c][1], tid) == "2" for c in controllers), base["api"]["tokens"].get(tid))
    check(part, seed, "baseline: 4 machines", len(base["api"]["machines"]) == 4 and all(len(base["stored"][c][0]) == 4 for c in controllers), "")
    perm = rng.sample(controllers, 3)
    obs["refusal_peers"] = perm
    for n, peer in enumerate(perm, 1):
        refusal(part, seed, f"a{n}", "m5", peer, token, tid, base, api, controllers, 2, obs, 4)
    inst0 = obs["install_id"]
    # leave
    ltag = leaver
    old_block = stored_blocks.get(ids[ltag])
    obs["leaver_block"] = old_block
    t0 = time.time()
    rc, o, e = R.mx(ltag, "nca", "machine", "leave", timeout=300)
    obs["leave"] = {"machine": ltag, "rc": rc, "seconds": round(time.time() - t0, 2), "role": dict(zip(order, roles)).get(ltag)}
    check(part, seed, f"{ltag} leaves (exit 0)", rc == 0, f"rc {rc} in {time.time() - t0:.1f} s {e.decode(errors='replace')[-120:]}")
    rest = [c for c in controllers if c != ltag]
    gone = R.wait_until("leaver gone", lambda: ids[ltag] not in [m["id"] for m in api.items("/v3/machines")], 120, 1)
    check(part, seed, f"{ltag} no longer listed", gone, "")
    time.sleep(2.0)
    for c in rest:
        mach, _ = state_rows(c)
        check(part, seed, f"stored machine rows of {c} no longer hold {ltag}", all(not row.startswith(ids[ltag] + "|") for row in mach), f"{len(mach)} rows")
    # the join that now succeeds
    peer = rng.choice(rest)
    t0 = time.time()
    r = join_try("m5", peer, token)
    obs["a4"] = {"peer": peer, **r}
    check(part, seed, "a4 join of m5 succeeds", r["rc"] == 0, f"rc {r['rc']} via {peer}: {r['message']}")
    ok = R.wait_until("4 active again", active_n(api, 4), 120, 1)
    check(part, seed, "four active machines after the join", ok, "")
    mach, toks = state_rows(rest[0])
    new_rows = [row for row in mach if row.split("|")[1] == inst0]
    check(part, seed, "m5 holds a machine record with its install_id", len(new_rows) == 1, new_rows)
    new_block = new_rows[0].split("|")[4] if new_rows else None
    obs["m5_block"] = new_block
    check(part, seed, f"m5 received the freed block {old_block}", new_block == old_block, f"{new_block} (freed {old_block})")
    check(part, seed, "m5's own network subnet is the freed block", docker_net_block("m5") == old_block, docker_net_block("m5"))
    snap = api_snapshot(api)
    check(part, seed, "uses_left of the invite is 1 (charged once)", snap["tokens"].get(tid) == 1, snap["tokens"].get(tid))
    cm = cli_machines(peer)
    got_ids = [x[0] for x in (cm or [])]
    check(part, seed, "`nca machines` shows 4 active, the leaver replaced by m5", cm is not None and len(cm) == 4 and all(s == "active" for _, s in cm) and ids[ltag] not in got_ids and mid("m5") in got_ids, cm)
    obs["after"] = {"machines": cm, "uses_left": snap["tokens"].get(tid)}
    obs["seconds"] = round(time.time() - t_seed, 1)
    obs["load_end"] = R.load()
    obs["uptime_end"] = open("/proc/loadavg").read().strip()
    return obs


# ---- part L: three machines at /28 -------------------------------------------------------------------------------

APP = ('App("e4", image=%r, port=None, scale=2, reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="5s", '
       'command=["sh", "-c", "trap \'exit 0\' TERM; sleep 3600 & wait"])' % IMG)


def containers_of(m):
    rc, o, e = R.mx(m, "sh", "-c", "for c in $(docker ps -q --filter label=nca.alloc); do docker inspect -f '{{.Id}} {{.State.StartedAt}} {{.RestartCount}}' $c; done | sort")
    return o.decode().strip().splitlines()


def pods_of(api):
    return sorted((p["id"], p["machine_id"], p["state"], p["ready"], str(p["created_at"])) for p in api.items("/v3/apps/e4/pods"))


def run_live():
    part = "L"
    obs = {"load_start": R.load(), "uptime_start": open("/proc/loadavg").read().strip()}
    t_start = time.time()
    say("=== part L: 3 VMs at /28")
    ok, secs = reset_all(["m1", "m2", "m3", "m4", "m5"])
    check(part, None, "fleet reset", ok, f"{secs} s")
    key = R.init_cluster("m1", "e4live", "l", extra=["--pod-cidr", CIDR_L, "--machine-prefix", "29"])
    api = R.Api(R.ip("m1"), key)
    rc, body, sec = R.join("m2", "m1", role="controller")
    check(part, None, "m2 joins as controller (second block)", rc == 0, f"rc {rc} {body}")
    check(part, None, "two active machines", R.wait_until("2 active", active_n(api, 2), 120, 1), "")
    stored, _ = state_rows("m1")
    blocks = {row.split("|")[0]: row.split("|")[4] for row in stored}
    obs["blocks"] = blocks
    check(part, None, "the 2 machines hold the 2 distinct blocks of /28", set(blocks.values()) == {"100.64.0.0/29", "100.64.0.8/29"}, blocks)
    rc, o, e = R.sdk(R.ip("m1"), key, f"d = cluster.deploy({APP})\nd.wait_ready(timeout='240s')\nprint('ready', d.id)", IMG)
    check(part, None, "app e4 (2 pods) ready", rc == 0 and "ready" in o, (o + e)[-200:])
    time.sleep(5)
    tid, token, uses0 = sdk_invite(R.ip("m1"), key, 2)
    obs["invite"] = {"id": tid, "uses_left": uses0}
    check(part, None, "invite(max_uses=2) has uses_left 2", uses0 == 2, uses0)
    time.sleep(2)
    controllers = ["m1", "m2"]
    base = stable_baseline(api, controllers, tid)
    pods0 = pods_of(api)
    cont0 = {m: containers_of(m) for m in controllers}
    obs["pods_before"] = pods0
    check(part, None, "baseline: 2 ready pods", len(pods0) == 2 and all(p[3] for p in pods0), pods0)
    obs["leader"] = leader_of(api)
    for n, peer in enumerate(["m1", "m2", "m1"], 1):
        tag = f"a{n}"
        refusal(part, None, tag, "m3", peer, token, tid, base, api, controllers, 2, obs, 2)
        check(part, None, f"{tag} pods unchanged (ids, machines, states, creation times)", pods_of(api) == pods0, pods_of(api))
        check(part, None, f"{tag} containers unchanged (ids, started-at, restarts) on m1 and m2", {m: containers_of(m) for m in controllers} == cont0, "")
    inst0 = obs["install_id"]
    # leave of m2 in the background; a refusal while m2 is listed `left`
    import threading
    res = {}

    def leave():
        t0 = time.time()
        rc, o, e = R.mx("m2", "nca", "machine", "leave", timeout=400)
        res.update(rc=rc, seconds=round(time.time() - t0, 1), t0=t0, err=e.decode(errors="replace")[-100:])
    th = threading.Thread(target=leave)
    th.start()
    seen_left = None
    t_wait = time.time()
    while time.time() - t_wait < 120:
        try:
            st = {m["id"]: m["state"] for m in api.items("/v3/machines")}
        except Exception:  # noqa: BLE001
            st = {}
        if st.get(mid("m2")) == "left":
            seen_left = time.time()
            break
        if mid("m2") not in st and st:
            break
        time.sleep(0.2)
    obs["m2_seen_left_after"] = None if seen_left is None else round(seen_left - res.get("t0", t_wait), 2)
    if seen_left is not None:
        r = join_try("m3", "m1", token)
        listed_after = mid("m2") in [m["id"] for m in api.items("/v3/machines")]
        obs["a_leaving"] = {"peer": "m1", "listed_after_attempt": listed_after, **r}
        snap = api_snapshot(api)
        if listed_after:
            check(part, None, "refused while m2 is listed `left` (block not free until the record is removed)", r["rc"] != 0 and r["code"] == "conflict" and "pod cidr" in r["message"].lower(), r["message"])
            check(part, None, "uses_left still 2 after the refusal while m2 is `left`", snap["tokens"].get(tid) == 2, snap["tokens"].get(tid))
        else:
            check(part, None, "refusal while m2 is listed `left`: window missed (record gone before the attempt ended)", False, f"rc {r['rc']} {r['message']}")
    else:
        check(part, None, "refusal while m2 is listed `left`: state `left` not seen", False, "")
    th.join(timeout=400)
    check(part, None, "m2 leaves (exit 0)", res.get("rc") == 0, res)
    gone = R.wait_until("m2 gone", lambda: mid("m2") not in [m["id"] for m in api.items("/v3/machines")], 120, 1)
    check(part, None, "m2 no longer listed", gone, "")
    time.sleep(2)
    r = join_try("m3", "m1", token)
    obs["a4"] = r
    check(part, None, "a4 join of m3 succeeds", r["rc"] == 0, f"rc {r['rc']}: {r['message']}")
    check(part, None, "two active machines after the join", R.wait_until("2 active", active_n(api, 2), 120, 1), "")
    mach, toks = state_rows("m1")
    new_rows = [row for row in mach if row.split("|")[1] == inst0]
    nb = new_rows[0].split("|")[4] if new_rows else None
    check(part, None, f"m3 received the freed block {blocks.get(mid('m2'))}", nb == blocks.get(mid("m2")), nb)
    check(part, None, "m3's own network subnet is the freed block", docker_net_block("m3") == blocks.get(mid("m2")), docker_net_block("m3"))
    snap = api_snapshot(api)
    check(part, None, "uses_left of the invite is 1 (charged once)", snap["tokens"].get(tid) == 1, snap["tokens"].get(tid))
    obs["leave"] = res
    obs["seconds"] = round(time.time() - t_start, 1)
    obs["load_end"] = R.load()
    obs["uptime_end"] = open("/proc/loadavg").read().strip()
    return obs


def main():
    say(f"start: seeds {SEEDS[0]}..{SEEDS[-1]}, live {not NO_LIVE}, uptime {open('/proc/loadavg').read().strip()}")
    for seed in SEEDS:
        try:
            obs = run_seed(seed)
        except Exception as e:  # noqa: BLE001
            import traceback
            check("S", seed, "EXCEPTION", False, traceback.format_exc()[-400:])
            obs = {"seed": seed, "exception": repr(e)}
        json.dump(obs, open(os.path.join(OUT, "seeds", f"{seed}.json"), "w"), indent=1)
        n_fail = sum(1 for r in RESULTS if r["part"] == "S" and r["seed"] == seed and not r["ok"])
        say(f"=== seed {seed} done: {n_fail} failing checks, {obs.get('seconds')} s, uptime {open('/proc/loadavg').read().strip()}")
    if not NO_LIVE:
        try:
            obs = run_live()
        except Exception as e:  # noqa: BLE001
            import traceback
            check("L", None, "EXCEPTION", False, traceback.format_exc()[-400:])
            obs = {"exception": repr(e)}
        json.dump(obs, open(os.path.join(OUT, "live.json"), "w"), indent=1)
    json.dump(RESULTS, open(os.path.join(OUT, "results.json"), "w"), indent=1)
    names = {}
    for r in RESULTS:
        key = (r["part"], re.sub(r"\(\d+\)|\bm[1-5]\b|\b[0-9]+ rows\b", "#", r["name"]))
        n = names.setdefault(key, [0, 0])
        n[0 if r["ok"] else 1] += 1
    say("SUMMARY by check name (pass, fail):")
    for (part, name), (ok, bad) in sorted(names.items()):
        say(f"  {part} {name}: {ok} pass, {bad} fail")
    fails = [r for r in RESULTS if not r["ok"]]
    say(f"TOTAL {len(RESULTS)} checks, {len(fails)} fail; uptime {open('/proc/loadavg').read().strip()}")
    print(f"TOTAL {len(RESULTS)} checks, {len(fails)} fail")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
