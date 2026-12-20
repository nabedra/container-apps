#!/usr/bin/env python3
"""SEC-002 on a live fleet (host side): no enrolment without a valid join token.

    check.py OUT_DIR [--seeds 1-20] [--no-live] [--no-seeds]

Run it after ``fleet.sh up`` with FLEET_SIZE=4 (``run.sh`` does that). expectations.md is the text of the expectations,
fixed before the first run. The fleet is idle at the start; this script resets the machines itself (``nca uninstall --purge``
then ``nca install``).

Part S ("simulated cluster of 3 voters, 20 seeds", run on the live fleet): per seed a fresh cluster m1 (init), m2 and m3 (join as
controllers, m3 with the controller token that becomes the exhausted one), m4 (joins as worker with the worker token that becomes the
exhausted one). Then, for the role ``worker`` and for the role ``controller``, five refusals of a fresh install id: expired (1 s
earlier), revoked (``tokens.revoke``), exhausted (``max_uses=1``, used once), unknown, malformed, each through a controller drawn by
the seed, each as ``POST /v3/join`` (what ``nca join`` sends) with the state of the whole cluster read before and after.
Part L ("live cluster, a fourth machine container"): a cluster m1 m2 m3, the real ``nca join`` on m4 with the same ten cases.

Everything is written to OUT_DIR: check.log, results.json (every check, with the values), attempts.tsv, seeds/<n>.json, live.json.
No token value, key or secret is printed or stored: token values live in Python variables, ``nca join`` reads them on stdin, and
every text that is stored passes ``scrub``.
"""
import base64
import http.client
import json
import os
import random
import re
import ssl
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import restore_lib as R  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
ARGS = sys.argv[2:]
NO_LIVE = "--no-live" in ARGS
NO_SEEDS = "--no-seeds" in ARGS
SEEDS = list(range(1, 21))
for i, a in enumerate(ARGS):
    if a == "--seeds":
        lo, _, hi = ARGS[i + 1].partition("-")
        SEEDS = list(range(int(lo), int(hi or lo) + 1))
os.makedirs(os.path.join(OUT, "seeds"), exist_ok=True)
LOG = open(os.path.join(OUT, "check.log"), "a", buffering=1)
ATT = open(os.path.join(OUT, "attempts.tsv"), "a", buffering=1)
RESULTS = []
T0 = time.time()
ALL = ["m1", "m2", "m3", "m4"]
IMG = f"{R.REGISTRY}/live/busybox:stable"
CASES = ["expired", "revoked", "exhausted", "unknown", "malformed"]
MALFORMED = ["garbage", "nca_tok_", "nca_tok_zz_abc", "nca_tok_deadbeef", "nca_tok_" + "a" * 65 + "_x", "nca_tok_ab_"]
FORBIDDEN_KEYS = {"cert_pem", "ca_pem", "worker_ca_pem", "control_plane", "block", "machine", "voters", "seeds", "cluster_id"}
SCRUB = re.compile(r"(ncaj_[A-Za-z0-9_-]+|nca_tok_[A-Za-z0-9_-]{8,}|nca_v1\.[A-Za-z0-9._-]+)")
VERSION = None


def scrub(s):
    return SCRUB.sub("[token]", str(s))


def say(msg):
    LOG.write(f"[{time.time() - T0:7.1f}s load {R.load()}] {scrub(msg)}\n")


def check(part, seed, name, ok, detail=""):
    RESULTS.append({"part": part, "seed": seed, "name": name, "ok": bool(ok), "detail": scrub(detail)[:300]})
    say(f"{'PASS' if ok else 'FAIL'} {part}{'' if seed is None else ' seed ' + str(seed)} {name}: {scrub(detail)[:300]}")
    return bool(ok)


def uptime():
    return open("/proc/loadavg").read().strip()


# ---- the fleet ---------------------------------------------------------------------------------------------------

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


# ---- reading the state ----------------------------------------------------------------------------------------------

STATE_SCRIPT = r"""
sqlite3 -cmd '.timeout 5000' -readonly -separator '|' /var/lib/nca/state.db <<'SQL'
select 'machines', coalesce(group_concat(r, ';'), '') from (select id||'|'||install_id||'|'||state||'|'||joined||'|'||block as r from machine order by id);
select 'seq', coalesce((select cast(value as text) from state_meta where key='machine_seq'), '');
select 'identity', count(*) from machine_identity;
select 'tokens', coalesce(group_concat(r, ';'), '') from (select id||'|'||role||'|'||coalesce(expires_at,'')||'|'||coalesce(uses_left,'')||'|'||coalesce(scope,'')||'|'||coalesce(state,'') as r from token order by id);
select 'events', count(*)||'|'||coalesce(max(seq),0) from event;
select 'joined_events', count(*) from event where type='machine.joined';
SQL
echo "journal|$(journalctl -u nca --no-pager 2>/dev/null | grep -c 'audit action="machine.joined"')"
"""


def stored(c):
    rc, out, err = R.mx(c, "sh", input=STATE_SCRIPT.encode(), timeout=60)
    d = {}
    for line in out.decode(errors="replace").splitlines():
        k, _, v = line.partition("|")
        d[k] = v
    if rc or "machines" not in d:
        d["error"] = f"rc {rc} {err.decode(errors='replace')[:100]}"
    return d


def api_state(api):
    ms = api.items("/v3/machines")
    ev = api.get("/v3/events", {"limit": 1000})
    items = ev.get("items", ev) if isinstance(ev, dict) else ev
    leader = next((int(m["address"].split(":")[0].rsplit(".", 1)[1]) - 10 for m in ms if m.get("raft_role") == "leader"), None)
    return {"machines": sorted((m["id"], m["state"], m["role"], m["address"]) for m in ms),
            "events": (len(items), items[-1]["id"] if items else None),
            "joined_events": sum(1 for e in items if e.get("type") == "machine.joined")}, f"m{leader}" if leader else None


def read_all(api, controllers):
    a, leader = api_state(api)
    return {"api": a, "stored": {c: stored(c) for c in controllers}}, leader


def stable(api, controllers, tries=12):
    prev, leader = read_all(api, controllers)
    for n in range(tries):
        time.sleep(1.0)
        cur, leader = read_all(api, controllers)
        if cur == prev:
            return cur, leader, n + 1
        prev = cur
    return prev, leader, tries


def diff_names(base, after, controllers, install_id):
    """The list of (check name, ok, detail) of the 'unchanged' family."""
    out = []
    out.append(("API machines unchanged", after["api"]["machines"] == base["api"]["machines"], f"{len(after['api']['machines'])} machines, was {len(base['api']['machines'])}"))
    out.append(("events API unchanged (count, last id)", after["api"]["events"] == base["api"]["events"], f"{after['api']['events']} was {base['api']['events']}"))
    out.append(("no machine.joined event added (API)", after["api"]["joined_events"] == base["api"]["joined_events"], f"{after['api']['joined_events']} was {base['api']['joined_events']}"))
    for c in controllers:
        b, a = base["stored"][c], after["stored"][c]
        out.append((f"stored machine rows of {c} unchanged", a.get("machines") == b.get("machines"), f"{len(a.get('machines', '').split(';'))} rows, was {len(b.get('machines', '').split(';'))}"))
        out.append((f"machine_seq of {c} unchanged", a.get("seq") == b.get("seq"), f"{a.get('seq')} was {b.get('seq')}"))
        out.append((f"machine_identity rows of {c} unchanged", a.get("identity") == b.get("identity"), f"{a.get('identity')} was {b.get('identity')}"))
        out.append((f"install id not stored on {c}", install_id not in a.get("machines", ""), ""))
        out.append((f"token table of {c} unchanged", a.get("tokens") == b.get("tokens"), f"was {b.get('tokens', '')[:60]}"))
        out.append((f"stored events of {c} unchanged", a.get("events") == b.get("events"), f"{a.get('events')} was {b.get('events')}"))
        out.append((f"no machine.joined stored event on {c}", a.get("joined_events") == b.get("joined_events"), f"{a.get('joined_events')} was {b.get('joined_events')}"))
        out.append((f"no machine.joined audit line on {c}", a.get("journal") == b.get("journal"), f"{a.get('journal')} was {b.get('journal')}"))
    return out


# ---- tokens ---------------------------------------------------------------------------------------------------------

def sdk_invite(ep, key, role, expires_in, max_uses, revoke=False):
    """machines.invite() through the SDK (and tokens.revoke() when asked). Returns id, value, expires_at ms, uses_left."""
    code = (f"t = cluster.machines.invite(role={role!r}, expires_in={expires_in!r}, max_uses={max_uses})\n"
            "print(t.id)\nprint(t.value)\nprint(int(t.expires_at.timestamp() * 1000))\nprint(t.uses_left)\n"
            + ("cluster.tokens.revoke(t.id)\nprint('revoked')\n" if revoke else ""))
    rc, out, err = R.sdk(R.ip(ep), key, code, IMG)
    lines = out.split("\n")
    if rc or len(lines) < 4:
        raise RuntimeError(f"invite failed rc={rc}: {scrub(err[-200:])}")
    if revoke and lines[4].strip() != "revoked":
        raise RuntimeError("revoke did not run")
    return {"id": lines[0].strip(), "value": lines[1].strip(), "expires_ms": int(lines[2]), "uses_left": int(lines[3])}


def setup_invite(ep, key, role, obs):
    """sdk_invite for the setup of a seed: a failure is retried up to 5 times, 3 s apart, and the retries are written."""
    for n in range(5):
        try:
            return sdk_invite(ep, key, role, "60m", 1)
        except RuntimeError as e:
            obs.setdefault("setup_invite_retries", []).append({"endpoint": ep, "role": role, "error": scrub(str(e))[-160:]})
            say(f"setup invite on {ep} failed (try {n + 1}): {scrub(str(e))[-160:]}")
            time.sleep(3.0)
    return sdk_invite(ep, key, role, "60m", 1)


def envelope(value):
    body = value[len("ncaj_"):]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def bearer_of(value):
    return envelope(value)["bearer"]


def encode_envelope(bearer, template_value):
    env = dict(envelope(template_value), bearer=bearer)
    return "ncaj_" + base64.urlsafe_b64encode(json.dumps(env).encode()).decode().rstrip("=")


def rand_token_bearer(rng):
    hexid = "".join(rng.choice("0123456789abcdef") for _ in range(12))
    secret = "".join(rng.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_") for _ in range(43))
    return f"nca_tok_{hexid}_{secret}"


# ---- the raw join -------------------------------------------------------------------------------------------------

def make_csr():
    k = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(x509.Name([])).sign(k, hashes.SHA256())
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def raw_join(ctx, peer, bearer, install_id, advertise_ip):
    """POST /v3/join as `nca join` does it. Returns (status, parsed body or text, t_start, t_end)."""
    q = {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 10 << 30, "gpu": 0}
    body = {"install_id": install_id,
            "info": {"hostname": "sec002-raw", "addresses": [advertise_ip], "advertise": f"{advertise_ip}:7400", "architecture": "x86_64",
                     "operating_system": "linux", "daemon_version": VERSION, "capacity": q, "allocatable": q, "labels": {}, "cell": None,
                     "ingress": False},
            "csr_pem": make_csr()}
    headers = {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json", "X-NCA-API-Version": "3",
               "x-nca-daemon-version": VERSION}
    t0 = time.time()
    c = http.client.HTTPSConnection(R.ip(peer), 7400, context=ctx, timeout=60)
    try:
        c.request("POST", "/v3/join", body=json.dumps(body).encode(), headers=headers)
        r = c.getresponse()
        raw = r.read()
        t1 = time.time()
        try:
            return r.status, json.loads(raw), t0, t1
        except ValueError:
            return r.status, raw.decode(errors="replace")[:300], t0, t1
    finally:
        c.close()


def join_try(m, peer, token):
    """`nca --json join` on m through peer: parsed result (rc, code, message, seconds, raw head). Token on stdin only."""
    t0 = time.time()
    rc, out, err = R.mx(m, "nca", "--json", "join", "--peer", f"{R.ip(peer)}:7400", "--token-stdin", "--advertise", f"{R.ip(m)}:7400",
                        input=(token + "\n").encode(), timeout=240)
    t1 = time.time()
    text = (out + err).decode(errors="replace")
    text = text.replace(token, "[token]")
    code = msg = None
    try:
        body = json.loads(err.decode() or out.decode())
        if "error" in body:
            code, msg = body["error"].get("code"), body["error"].get("message")
        else:
            msg = json.dumps(body)
    except ValueError:
        msg = text.strip()
        m2 = re.match(r"error: ([a-z_]+):", msg)
        code = m2.group(1) if m2 else None
    msg = re.sub(r"\s*\(request req_[0-9a-f]+\)", "", scrub(msg or "")).strip()
    return {"rc": rc, "code": code, "message": msg[:300], "seconds": round(t1 - t0, 2), "t_start": round(t0, 3), "t_end": round(t1, 3)}


def read_install_id(m):
    rc, o, e = R.mx(m, "sqlite3", "-readonly", "/var/lib/nca/local.db", "select cast(value as text) from identity where key='install_id'")
    return o.decode().strip() if rc == 0 else f"ERR{rc}"


def joiner_state(m):
    """What the refused machine holds: the status text and the identity rows of local.db."""
    rc, o, e = R.mx(m, "nca", "--json", "status")
    try:
        st = json.loads(o)
    except ValueError:
        st = {}
    rc, o2, e2 = R.mx(m, "sqlite3", "-readonly", "/var/lib/nca/local.db", "select key from identity order by key")
    rows = o2.decode().split() if rc == 0 else [f"ERR{rc}"]
    rc, o3, e3 = R.mx(m, "sh", "-c", "ls /var/lib/nca")
    return {"initialised": st.get("local", {}).get("initialised"), "cluster": st.get("cluster"), "identity_rows": rows, "files": o3.decode().split()}


def active_n(api, n):
    return lambda: R.machines_active(api, n)


def mid(m):
    return f"{int(m[1:]):016d}"


# ---- one refusal ------------------------------------------------------------------------------------------------------

def refusal_raw(part, seed, tag, ctx, api, controllers, peer, case, role, tok, bearer, base_fn, rng, obs):
    """One refused POST /v3/join with a fresh install id; every check of expectations.md."""
    install_id = str(uuid.UUID(int=rng.getrandbits(128), version=4))
    base, leader, tries = base_fn()
    if case == "expired":
        wait = (tok["expires_ms"] + 1000) / 1000.0 - time.time()
        if wait > 0:
            time.sleep(wait)
    status, body, t0, t1 = raw_join(ctx, peer, bearer, install_id, f"{R.SUBNET}.77")
    margin = int(t0 * 1000 - tok["expires_ms"]) if case == "expired" else None
    time.sleep(1.0)
    after, leader2 = read_all(api, controllers)
    code = body.get("error", {}).get("code") if isinstance(body, dict) else None
    msg = body.get("error", {}).get("message") if isinstance(body, dict) else str(body)
    keys = sorted(body) if isinstance(body, dict) else []
    rec = {"tag": tag, "role": role, "case": case, "peer": peer, "leader": leader, "peer_is_leader": peer == leader, "status": status, "code": code,
           "message": scrub(re.sub(r"\s*\(request req_[0-9a-f]+\)", "", msg or "")), "margin_ms": margin, "t_start": round(t0, 3), "t_end": round(t1, 3),
           "seconds": round(t1 - t0, 3), "token_id": tok.get("id"), "form": tok.get("form"), "install_id": install_id, "baseline_reads": tries,
           "uptime": uptime()}
    obs.append(rec)
    ATT.write("\t".join(str(x) for x in [part, seed, tag, role, case, peer, leader, peer == leader, status, code, rec["message"], margin, rec["seconds"],
                                         rec["token_id"], rec["form"], install_id, rec["uptime"]]) + "\n")
    nm = f"{role} {case}"
    check(part, seed, f"{nm}: status 401", status == 401, f"{status} via {peer}")
    check(part, seed, f"{nm}: code unauthenticated", code == "unauthenticated", f"{code}: {rec['message']}")
    check(part, seed, f"{nm}: answer body holds only the error (no certificate, key, block or machine)", keys == ["error"] and not any(k in FORBIDDEN_KEYS for k in keys),
          f"keys {keys}")
    check(part, seed, f"{nm}: no PEM text in the answer", "BEGIN" not in json.dumps(body), "")
    if case == "expired":
        check(part, seed, f"{nm}: request sent at least 1000 ms after expiry", margin is not None and margin >= 1000, f"margin {margin} ms")
    for name, ok, detail in diff_names(base, after, controllers, install_id):
        check(part, seed, f"{nm}: {name}", ok, detail)
    return rec


# ---- part S: one seed ---------------------------------------------------------------------------------------------------

def run_seed(seed):
    part = "S"
    rng = random.Random(seed)
    obs = {"seed": seed, "uptime_start": uptime(), "attempts": []}
    t_seed = time.time()
    say(f"=== seed {seed}")
    ok, secs = reset_all(ALL)
    check(part, seed, "fleet reset (4 machines idle)", ok, f"{secs} s")
    if not ok:
        return obs
    key = R.init_cluster("m1", f"s2s{seed}", "s")
    api = R.Api(R.ip("m1"), key)
    ctx = ssl.create_default_context(cadata=R.ca_pem(key))
    controllers = ["m1", "m2", "m3"]
    rc, body, sec = R.join("m2", "m1", role="controller")
    check(part, seed, "setup: m2 joins as controller (exit 0)", rc == 0, f"rc {rc} {body} {sec:.1f} s")
    # (seed 5 of the first run: an invite sent to m2 at once was answered unauthenticated, m2 had not yet applied the admin key; harness
    # fault, so the setup waits for two active machines and retries a setup invite; the refusals themselves are never retried)
    R.wait_until("2 active", active_n(api, 2), 60, 1)
    time.sleep(3.0)
    ep_c = rng.choice(["m1", "m2"])
    tc = setup_invite(ep_c, key, "controller", obs)
    peer_c = rng.choice(["m1", "m2"])
    r = join_try("m3", peer_c, tc["value"])
    check(part, seed, "setup: m3 joins as controller with a max_uses=1 token (exit 0)", r["rc"] == 0, f"rc {r['rc']} {r['message']}")
    ep_w = rng.choice(controllers)
    tw = setup_invite(ep_w, key, "worker", obs)
    peer_w = rng.choice(controllers)
    r = join_try("m4", peer_w, tw["value"])
    check(part, seed, "setup: m4 joins as worker with a max_uses=1 token (exit 0)", r["rc"] == 0, f"rc {r['rc']} {r['message']}")
    ok = R.wait_until("4 active", active_n(api, 4), 120, 1)
    check(part, seed, "setup: four active machines", ok, "")
    time.sleep(3.0)
    base, leader, _ = stable(api, controllers)
    rows = base["stored"]["m1"].get("machines", "").split(";")
    blocks = [x.split("|")[4] for x in rows if x]
    check(part, seed, "setup: 4 machines hold 4 distinct blocks and all are joined", len(set(blocks)) == 4 and all(x.split("|")[3] == "1" for x in rows if x), blocks)
    check(part, seed, "setup: the 3 controllers store the same machine rows", len({base['stored'][c].get('machines') for c in controllers}) == 1, "")
    voters = [m for m in api.items("/v3/machines") if m.get("raft_role") in ("leader", "follower")]
    check(part, seed, "setup: 3 voters (1 leader, 2 followers)", len(voters) == 3 and sum(1 for m in voters if m["raft_role"] == "leader") == 1, [m.get("raft_role") for m in voters])
    obs["leader_at_start"] = leader
    obs["exhausted"] = {"worker": tw["id"], "controller": tc["id"]}
    toks = {t["id"]: t.get("uses_left") for t in api.items("/v3/tokens")}
    check(part, seed, "exhausted worker token has uses_left 0 (API)", toks.get(tw["id"]) == 0, toks.get(tw["id"]))
    check(part, seed, "exhausted controller token has uses_left 0 (API)", toks.get(tc["id"]) == 0, toks.get(tc["id"]))
    for role in ("worker", "controller"):
        order = rng.sample(CASES, 5)
        peers = rng.sample(controllers, 3) + [rng.choice(controllers) for _ in range(2)]
        rng.shuffle(peers)
        obs[f"order_{role}"] = order
        obs[f"peers_{role}"] = peers
        for case, peer in zip(order, peers):
            ep = rng.choice(controllers)
            tok = {"id": None, "form": None, "expires_ms": 0}
            if case == "expired":
                tok = sdk_invite(ep, key, role, "6s", 1)
                bearer = bearer_of(tok["value"])
            elif case == "revoked":
                tok = sdk_invite(ep, key, role, "60m", 1, revoke=True)
                bearer = bearer_of(tok["value"])
            elif case == "exhausted":
                tok = {"id": (tw if role == "worker" else tc)["id"], "form": None, "expires_ms": 0}
                bearer = bearer_of((tw if role == "worker" else tc)["value"])
            elif case == "unknown":
                bearer = rand_token_bearer(rng)
                tok = {"id": bearer.split("_")[2], "form": "unissued", "expires_ms": 0}
            else:
                form = rng.randrange(len(MALFORMED))
                bearer = MALFORMED[form]
                tok = {"id": None, "form": f"malformed-{form}", "expires_ms": 0}
            rec = refusal_raw(part, seed, f"{role}-{case}", ctx, api, controllers, peer, case, role, tok, bearer,
                              lambda: stable(api, controllers), rng, obs["attempts"])
    served = {role: {a["peer"] for a in obs["attempts"] if a["role"] == role} for role in ("worker", "controller")}
    for role in ("worker", "controller"):
        check(part, seed, f"{role} refusals went through all three controllers", served[role] == set(controllers), sorted(served[role]))
    obs["seconds"] = round(time.time() - t_seed, 1)
    obs["uptime_end"] = uptime()
    return obs


# ---- part L: the fourth machine container -------------------------------------------------------------------------------

def run_live():
    part = "L"
    rng = random.Random(0)
    obs = {"uptime_start": uptime(), "attempts": []}
    t_start = time.time()
    say("=== part L: the real nca join on the fourth machine")
    ok, secs = reset_all(ALL)
    check(part, None, "fleet reset (4 machines idle)", ok, f"{secs} s")
    key = R.init_cluster("m1", "s2live", "l")
    api = R.Api(R.ip("m1"), key)
    controllers = ["m1", "m2", "m3"]
    rc, body, sec = R.join("m2", "m1", role="controller")
    check(part, None, "setup: m2 joins as controller (exit 0)", rc == 0, f"rc {rc} {body}")
    tc = sdk_invite("m1", key, "controller", "60m", 1)
    r = join_try("m3", "m2", tc["value"])
    check(part, None, "setup: m3 joins as controller with a max_uses=1 token (exit 0)", r["rc"] == 0, f"rc {r['rc']} {r['message']}")
    check(part, None, "setup: three active machines", R.wait_until("3 active", active_n(api, 3), 120, 1), "")
    time.sleep(3.0)
    obs["leader_at_start"] = stable(api, controllers)[1]
    seen_installs = []
    peers = (controllers * 4)
    rng.shuffle(peers)
    step = [0]

    def refuse(role, case, token_value, tok, base_fn):
        peer = peers[step[0] % len(peers)]
        step[0] += 1
        ok, secs = reset_all(["m4"])
        check(part, None, f"{role} {case}: the fourth machine is reset (fresh install)", ok, f"{secs} s")
        base, leader, tries = base_fn()
        if case == "expired":
            wait = (tok["expires_ms"] + 1000) / 1000.0 - time.time()
            if wait > 0:
                time.sleep(wait)
        r = join_try("m4", peer, token_value)
        margin = int(r["t_start"] * 1000 - tok["expires_ms"]) if case == "expired" else None
        time.sleep(1.0)
        after, leader2 = read_all(api, controllers)
        iid = read_install_id("m4")
        st = joiner_state("m4")
        rec = {"role": role, "case": case, "peer": peer, "leader": leader, "peer_is_leader": peer == leader, "token_id": tok.get("id"),
               "margin_ms": margin, "install_id": iid, "joiner": st, "uptime": uptime(), **r}
        obs["attempts"].append(rec)
        ATT.write("\t".join(str(x) for x in [part, "", f"{role}-{case}", role, case, peer, leader, peer == leader, r["rc"], r["code"], r["message"], margin,
                                             r["seconds"], tok.get("id"), "", iid, rec["uptime"]]) + "\n")
        nm = f"{role} {case}"
        check(part, None, f"{nm}: nca join exits non-zero", r["rc"] != 0, f"exit {r['rc']} in {r['seconds']} s via {peer}")
        if case == "malformed":
            check(part, None, f"{nm}: code (predicted invalid, answered by the CLI before any contact; recorded, not a pass condition)", True, f"{r['code']}: {r['message']}")
        else:
            check(part, None, f"{nm}: error code unauthenticated", r["code"] == "unauthenticated", f"{r['code']}: {r['message']}")
        if case == "expired":
            check(part, None, f"{nm}: attempt at least 1000 ms after expiry", margin is not None and margin >= 1000, f"margin {margin} ms")
        check(part, None, f"{nm}: install id is new", iid not in seen_installs and re.fullmatch(r"[0-9a-f-]{36}", iid) is not None, iid)
        seen_installs.append(iid)
        check(part, None, f"{nm}: the fourth machine is not enrolled (status)", st["initialised"] is False and st["cluster"] is None, st["initialised"])
        check(part, None, f"{nm}: it holds no machine id, CA or certificate (identity rows {st['identity_rows']}, files {st['files']})",
              set(st["identity_rows"]) <= {"install_id", "key.pem", "reserve"} and "tls" not in st["files"], "")
        for name, ok, detail in diff_names(base, after, controllers, iid):
            check(part, None, f"{nm}: {name}", ok, detail)

    def make(role, case):
        ep = rng.choice(controllers)
        if case == "expired":
            t = sdk_invite(ep, key, role, "6s", 1)
            return t["value"], t
        if case == "revoked":
            t = sdk_invite(ep, key, role, "60m", 1, revoke=True)
            return t["value"], t
        if case == "unknown":
            tpl = sdk_invite(ep, key, role, "60m", 1, revoke=True)  # only for its CA fingerprint and peers; revoked at once
            b = rand_token_bearer(rng)
            return encode_envelope(b, tpl["value"]), {"id": b.split("_")[2], "expires_ms": 0}
        if case == "malformed":
            tpl = sdk_invite(ep, key, role, "60m", 1, revoke=True)
            return encode_envelope(MALFORMED[2], tpl["value"]), {"id": None, "expires_ms": 0}
        raise ValueError(case)

    for role in ("worker", "controller"):
        for case in ("expired", "revoked", "unknown", "malformed"):
            value, tok = make(role, case)
            refuse(role, case, value, tok, lambda: stable(api, controllers))
        if role == "worker":
            # exhausted: m4 itself consumes a max_uses=1 worker token (control side), leaves, and is reset: a fresh install id tries the same token
            tw = sdk_invite("m2", key, "worker", "60m", 1)
            ok, secs = reset_all(["m4"])
            r = join_try("m4", "m3", tw["value"])
            check(part, None, "control: m4 joins as worker with a valid max_uses=1 token (exit 0)", r["rc"] == 0, f"rc {r['rc']} {r['message']}")
            check(part, None, "control: four active machines after the join", R.wait_until("4 active", active_n(api, 4), 120, 1), "")
            toks = {t["id"]: t.get("uses_left") for t in api.items("/v3/tokens")}
            check(part, None, "control: the token has uses_left 0", toks.get(tw["id"]) == 0, toks.get(tw["id"]))
            # A leave right after the join was refused once with "the worker has no current receiver authorization" (smoke run, not
            # counted): the leave is not part of the record, so it is retried every 3 s for 120 s and the number of tries is written.
            t_join = time.time()
            tries, rc, e = 0, 1, b""
            while time.time() - t_join < 120:
                tries += 1
                rc, o, e = R.mx("m4", "nca", "machine", "leave", timeout=300)
                if rc == 0:
                    break
                say(f"leave try {tries} rc {rc}: {e.decode(errors='replace')[-120:]}")
                time.sleep(3.0)
            obs["leave"] = {"tries": tries, "seconds_after_join": round(time.time() - t_join, 1), "rc": rc}
            check(part, None, "m4 leaves (exit 0)", rc == 0, f"rc {rc} after {tries} tries, {time.time() - t_join:.1f} s: {e.decode(errors='replace')[-100:]}")
            gone = R.wait_until("m4 gone", lambda: len(api.items("/v3/machines")) == 3, 150, 1)
            check(part, None, "m4 no longer listed", gone, "")
            time.sleep(3.0)
            refuse(role, "exhausted", tw["value"], {"id": tw["id"], "expires_ms": 0}, lambda: stable(api, controllers))
        else:
            refuse(role, "exhausted", tc["value"], {"id": tc["id"], "expires_ms": 0}, lambda: stable(api, controllers))
    obs["seconds"] = round(time.time() - t_start, 1)
    obs["uptime_end"] = uptime()
    return obs


def main():
    global VERSION
    rc, out, err = R.mx("m1", "nca", "--version")
    VERSION = out.decode().split()[-1]
    say(f"start: seeds {SEEDS[0]}..{SEEDS[-1]} ({'skipped' if NO_SEEDS else 'run'}), live {not NO_LIVE}, version {VERSION}, uptime {uptime()}")
    if not NO_SEEDS:
        for seed in SEEDS:
            try:
                obs = run_seed(seed)
            except Exception as e:  # noqa: BLE001
                import traceback
                check("S", seed, "EXCEPTION", False, traceback.format_exc()[-400:])
                obs = {"seed": seed, "exception": scrub(repr(e))}
            json.dump(obs, open(os.path.join(OUT, "seeds", f"{seed}.json"), "w"), indent=1)
            n_fail = sum(1 for r in RESULTS if r["part"] == "S" and r["seed"] == seed and not r["ok"])
            say(f"=== seed {seed} done: {n_fail} failing checks, {obs.get('seconds')} s, uptime {uptime()}")
    if not NO_LIVE:
        try:
            obs = run_live()
        except Exception as e:  # noqa: BLE001
            import traceback
            check("L", None, "EXCEPTION", False, traceback.format_exc()[-400:])
            obs = {"exception": scrub(repr(e))}
        json.dump(obs, open(os.path.join(OUT, "live.json"), "w"), indent=1)
    json.dump(RESULTS, open(os.path.join(OUT, "results.json"), "w"), indent=1)
    names = {}
    for r in RESULTS:
        key = (r["part"], re.sub(r"\b(worker|controller) (expired|revoked|exhausted|unknown|malformed)\b", r"ROLE CASE", re.sub(r"\bm[1-4]\b|\([0-9]+\)|\d+ rows", "#", r["name"])))
        n = names.setdefault(key, [0, 0])
        n[0 if r["ok"] else 1] += 1
    say("SUMMARY by check name (pass, fail):")
    for (part, name), (ok, bad) in sorted(names.items()):
        say(f"  {part} {name}: {ok} pass, {bad} fail")
    fails = [r for r in RESULTS if not r["ok"]]
    say(f"TOTAL {len(RESULTS)} checks, {len(fails)} fail; uptime {uptime()}")
    print(f"TOTAL {len(RESULTS)} checks, {len(fails)} fail")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
