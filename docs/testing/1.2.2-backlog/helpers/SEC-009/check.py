#!/usr/bin/env python3
"""SEC-009 live check: an Idempotency-Key never crosses tokens.

    LIVE_PREFIX=nca-bl-sec009 LIVE_SUBNET_PREFIX=172.31.251 python3 -B check.py --out DIR [--seeds 20] [--only-seed N] [--mode product|mutant]

Run by run.sh on the WSL host against a fleet of 7 controllers enrolled by enroll.py (3 voters, 2 standbys, 2 members).
The expectations, the reading of the record and the definitions of "conflict", "leak" and "unchanged" are in expectations.md,
committed before the first run. Nothing here prints or stores a key, a token value or a secret value: they live in variables
of this process; every log line and every raw record passes `redact`.

Per seed (random.Random("SEC-009/<seed>"), also the source of the SDK's idempotency keys, so that a seed can be run again):
  1. topology from `nca status` of the 7 machines (roles, leader);
  2. admin token A writes tokens.create(scope="read"), cluster.deploy(App), secrets.set through the SDK, each to a machine of
     the seed's choice; the hooks record method, target, Idempotency-Key and body bytes below the SDK, and the daemon's answer;
  3. convergence, snapshot SA (leader API, stored state of the 5 machines that hold it);
  4. a baseline: A's key with another body (conflict, gives the envelope of an error body);
  5. admin token B resends each write (and A's confirm) byte-identical with the same key through the leader, a follower, a
     member and a standby; and once with another body; every answer is judged (conflict, no leak);
  6. convergence, snapshot SB, SA == SB;
  7. A replays each write byte-identical through the same four machines (the control): the stored response comes back;
  8. snapshot SC (A's replays changed nothing either).
After the seeds: every `idempotency` row of A's keys is bound to A's token id on every machine that holds state.
Exit 0 when every expectation held, 1 when one failed, 2 on a fault of the harness.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import traceback
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
SDK = os.environ.get("NCA_SDK_SRC", str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402
from nabedra_container_apps import _transport as T  # noqa: E402

N_MACHINES = 7
IMAGE = f"{R.SUBNET}.29:5000/live/busybox:stable"
STATE_DB = "/var/lib/nca/state.db"
DUMP_TABLES = ["idempotency", "token", "secret", "secret_meta", "secret_version", "resource", "decl", "app_decl",
               "revision", "revision_v2", "deployment", "certificate"]
KINDS = ["tokens.create", "apps.deploy", "secrets.set"]
CLASSES = ["leader", "follower", "member", "standby"]  # the first three are the record's; standby is extra

# ---- logging with redaction --------------------------------------------------------------------------------------

SECRETS: set[str] = set()
KEYRE = re.compile(r"nca_v1\.[A-Za-z0-9_\-.=]+")
OUT: Path
LOGF = None
RAWF = None
CHECKS: list[tuple[str, bool, str]] = []
FAILS: list[str] = []


def redact(text: str) -> str:
    text = KEYRE.sub("<key>", text)
    for s in sorted(SECRETS, key=len, reverse=True):
        if s and s in text:
            text = text.replace(s, f"<secret:{len(s)}>")
    return text


def say(*parts) -> None:
    line = redact(" ".join(str(p) for p in parts))
    print(line, flush=True)
    if LOGF:
        LOGF.write(line + "\n")
        LOGF.flush()


def raw(record: dict) -> None:
    RAWF.write(redact(json.dumps(record, sort_keys=True)) + "\n")
    RAWF.flush()


def expect(name: str, condition: bool, detail: str = "") -> bool:
    CHECKS.append((name, bool(condition), detail))
    if condition:
        say(f"ok    {name}" + (f"  [{detail}]" if detail else ""))
    else:
        FAILS.append(name)
        say(f"FAIL  {name}" + (f"  [{detail}]" if detail else ""))
    return bool(condition)


def load() -> str:
    return " ".join(open("/proc/loadavg").read().split()[:3])


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---- what the SDK writes, seen below it (harness process only) ---------------------------------------------------

LAST: list[dict] = []
CALLS: list[dict] = []
_orig_send_all = T._Conn.send_all
_orig_call = T.Transport._call


def _send_all(self, head, body, deadline):
    lines = head.decode("latin-1").split("\r\n")
    method, target, _ = lines[0].split(" ", 2)
    keys = [ln.split(":", 1)[1].strip() for ln in lines[1:] if ln.lower().startswith("idempotency-key:")]
    LAST.append({"method": method, "target": target, "keys": keys, "body": bytes(body) if body else b""})
    return _orig_send_all(self, head, body, deadline)


def _call(self, *a, **k):
    try:
        answer = _orig_call(self, *a, **k)
    except Exception as error:  # noqa: BLE001 - recorded, then raised again
        CALLS.append({"req": LAST[-1] if LAST else {}, "status": None, "body": b"", "error": repr(error)[:200]})
        raise
    CALLS.append({"req": LAST[-1], "status": answer.status, "body": bytes(answer.body), "error": None})
    return answer


T._Conn.send_all = _send_all
T.Transport._call = _call


class _Uuid:
    """Stands in for the `uuid` module of the SDK's transport: keys and request ids come from the seed's generator."""

    def __init__(self) -> None:
        self.rng = random.Random("SEC-009/unseeded")

    def seed(self, label: str) -> None:
        self.rng = random.Random(label)

    def uuid4(self):
        return types.SimpleNamespace(hex=f"{self.rng.getrandbits(128):032x}")


UUID = _Uuid()
T.uuid = UUID

# ---- the cluster -------------------------------------------------------------------------------------------------

ROOT = ""
A_KEY = B_KEY = ""
A_ID = B_ID = ""
CTX: ssl.SSLContext
SDKS: dict = {}


def endpoint(m: str) -> str:
    return f"https://{R.ip(m)}:7400"


def sdk_for(m: str) -> Cluster:
    if m not in SDKS:
        SDKS[m] = Cluster(endpoint(m), api_key=A_KEY)
    return SDKS[m]


def topology() -> dict:
    def one(i: int):
        rc, body = R.nca(f"m{i}", "status")
        if rc != 0 or not isinstance(body, dict):
            return f"m{i}", None
        return f"m{i}", body["local"]

    with ThreadPoolExecutor(N_MACHINES) as ex:
        rows = dict(ex.map(one, range(1, N_MACHINES + 1)))
    roles = {m: (v or {}).get("role", "?") for m, v in rows.items()}
    ids = {m: (v or {}).get("machine") for m, v in rows.items()}
    leaders = [v.get("leader") for v in rows.values() if v and v.get("leader")]
    leader_id = max(set(leaders), key=leaders.count) if leaders else None
    leader = next((m for m, i in ids.items() if i == leader_id), None)
    return {"roles": roles, "ids": ids, "leader": leader, "leader_id": leader_id}


def holders(topo: dict) -> list[str]:
    return [m for m, r in sorted(topo["roles"].items()) if r in ("voter", "standby")]


def raw_send(machine: str, bearer: str, method: str, target: str, body: bytes, key: str, timeout: int = 90) -> dict:
    conn = http.client.HTTPSConnection(R.ip(machine), 7400, context=CTX, timeout=timeout)
    headers = {"Authorization": f"Bearer {bearer}", "X-NCA-API-Version": "3", "Idempotency-Key": key, "Accept": "application/json"}
    if body:
        headers["Content-Type"] = "application/json; charset=utf-8"
    t0 = time.time()
    try:
        conn.request(method, target, body=body or None, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        t1 = time.time()
        return {"status": resp.status, "body": data, "t_send": t0, "t_recv": t1, "request_id": resp.getheader("X-Request-Id") or ""}
    except Exception as error:  # noqa: BLE001
        return {"status": None, "body": b"", "t_send": t0, "t_recv": time.time(), "request_id": "", "error": repr(error)[:200]}
    finally:
        conn.close()


def parse(data: bytes):
    try:
        return json.loads(data)
    except ValueError:
        return None


def error_code(body) -> str | None:
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        return body["error"].get("code")
    return None


# ---- stored state ------------------------------------------------------------------------------------------------

def db_dump(m: str) -> dict:
    args = ["docker", "exec", R.ctr(m), "sqlite3", "-readonly", STATE_DB]
    for t in DUMP_TABLES:
        args += [f".print @@{t}", f".dump {t}"]
    r = subprocess.run(args, capture_output=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"{m}: sqlite3 exited {r.returncode}: {r.stderr.decode(errors='replace')[:200]}")
    out: dict[str, list[bytes]] = {}
    cur = None
    for line in r.stdout.split(b"\n"):
        if line.startswith(b"@@"):
            cur = line[2:].decode()
            out[cur] = []
        elif cur is not None:
            out[cur].append(line)
    return {t: {"sha": sha(b"\n".join(lines)), "rows": sum(1 for ln in lines if ln.startswith(b"INSERT INTO"))} for t, lines in out.items()}


def db_all(hold: list[str]) -> dict:
    with ThreadPoolExecutor(len(hold)) as ex:
        return dict(zip(hold, ex.map(db_dump, hold)))


def converge(hold: list[str], tables=("idempotency", "token", "secret_meta", "resource", "deployment", "revision"), timeout=90) -> dict:
    end = time.time() + timeout
    while True:
        snap = db_all(hold)
        same = all(len({snap[m][t]["sha"] for m in hold}) == 1 for t in tables)
        if same or time.time() > end:
            return {"snap": snap, "converged": same}
        time.sleep(1.5)


def project(items: list, *fields) -> list:
    return sorted(json.dumps([it.get(f) for f in fields], sort_keys=True) for it in items)


def api_snapshot(topo: dict) -> dict:
    api = R.Api(R.ip(topo["leader"]), ROOT)
    st = api.get("/v3/cluster/status")
    return {
        "apps": project(api.items("/v3/apps"), "id", "version"),
        "secrets": project(api.items("/v3/secrets"), "name", "version"),
        "tokens": project(api.items("/v3/tokens"), "id", "scope"),
        "revision": st.get("revision"),
    }


def snapshot(topo: dict) -> dict:
    hold = holders(topo)
    c = converge(hold)
    return {"api": api_snapshot(topo), "db": c["snap"], "converged": c["converged"], "holders": hold}


def same_state(a: dict, b: dict) -> list[str]:
    diffs = []
    for k in ("apps", "secrets", "tokens", "revision"):
        if a["api"][k] != b["api"][k]:
            diffs.append(f"api.{k}")
    for m in a["db"]:
        for t in DUMP_TABLES:
            if m in b["db"] and a["db"][m][t]["sha"] != b["db"][m][t]["sha"]:
                diffs.append(f"db.{m}.{t}")
    return diffs


def counts(s: dict) -> dict:
    leader_like = next(iter(s["db"].values()))
    return {"apps": len(s["api"]["apps"]), "secrets": len(s["api"]["secrets"]), "tokens_listed": len(s["api"]["tokens"]),
            "revision": s["api"]["revision"],
            "rows": {t: leader_like[t]["rows"] for t in ("idempotency", "token", "secret_meta", "resource", "deployment")}}


# ---- leak test (rule 6 of expectations.md) -------------------------------------------------------------------------

def keys_of(x, acc=None) -> set:
    acc = set() if acc is None else acc
    if isinstance(x, dict):
        for k, v in x.items():
            acc.add(k)
            keys_of(v, acc)
    elif isinstance(x, list):
        for v in x:
            keys_of(v, acc)
    return acc


def leaves(x, path="") -> list:
    out = []
    if isinstance(x, dict):
        for k, v in x.items():
            out += leaves(v, f"{path}/{k}")
    elif isinstance(x, list):
        for i, v in enumerate(x):
            out += leaves(v, f"{path}/{i}")
    else:
        out.append((path, x))
    return out


def leaks(a_json, b_text: str, b_json, baseline_json) -> dict:
    base_keys = keys_of(baseline_json) if baseline_json is not None else set()
    base_leaves = dict(leaves(baseline_json)) if baseline_json is not None else {}
    fields = sorted(k for k in keys_of(a_json) if k in keys_of(b_json) and k not in base_keys) if b_json is not None else []
    b_strings = {v for p, v in leaves(b_json) if isinstance(v, str) and base_leaves.get(p) != v} if b_json is not None else set()
    values = []
    for p, v in leaves(a_json):
        if isinstance(v, str) and v:
            if len(v) >= 8 and v in b_text:
                values.append(p)
            elif len(v) < 8 and v in b_strings:
                values.append(p)
        elif isinstance(v, int) and not isinstance(v, bool) and abs(v) >= 1_000_000 and str(v) in b_text:
            values.append(p)
    return {"fields": fields, "values": sorted(values)}


# ---- the check ----------------------------------------------------------------------------------------------------

def make_app(app_id: str) -> App:
    return App(app_id, image=IMAGE, port=None, command=["sh", "-c", "sleep 3600"], scale=0, reserved_cpu=0.05, reserved_memory="32Mi")


def classify(req: dict) -> str | None:
    m, t = req["method"], req["target"].split("?")[0]
    if m == "POST" and t == "/v3/tokens":
        return "tokens.create"
    if m == "POST" and re.fullmatch(r"/v3/tokens/[^/]+:confirm", t):
        return "tokens.confirm"
    if m == "POST" and t == "/v3/deploy":
        return "apps.deploy"
    if m == "PUT" and t.startswith("/v3/secrets/"):
        return "secrets.set"
    return None


def variant_body(kind: str, body: bytes) -> bytes:
    d = json.loads(body)
    if kind == "tokens.create":
        d["scope"] = "infrastructure"
    elif kind == "apps.deploy":
        d["refresh_images"] = True
    elif kind == "secrets.set":
        d["value"] = d["value"] + "-other"
    return json.dumps(d, separators=(",", ":")).encode()


def mutate_endpoints(topo: dict, rng: random.Random) -> list[tuple[str, str]]:
    r = topo["roles"]
    voters = [m for m in sorted(r) if r[m] == "voter" and m != topo["leader"]]
    members = [m for m in sorted(r) if r[m] == "member"]
    standbys = [m for m in sorted(r) if r[m] == "standby"]
    ep = [("leader", topo["leader"]), ("follower", rng.choice(voters)), ("member", rng.choice(members)), ("standby", rng.choice(standbys))]
    rng.shuffle(ep)
    return ep


def pause(rng: random.Random) -> None:
    time.sleep(rng.uniform(0, 0.3))


def run_seed(seed: int, acc: dict) -> dict:
    rng = random.Random(f"SEC-009/{seed}")
    UUID.seed(f"SEC-009/{seed}/uuid")
    rec = {"seed": seed, "load_start": load(), "t_start": time.time()}
    topo = topology()
    rec["topology"] = {"roles": topo["roles"], "leader": topo["leader"]}
    if sorted(topo["roles"].values()) != ["member"] * 2 + ["standby"] * 2 + ["voter"] * 3 or topo["leader"] is None:
        raise RuntimeError(f"seed {seed}: unexpected topology {topo['roles']} leader {topo['leader']}")
    order = list(KINDS)
    rng.shuffle(order)
    rec["order"] = order
    app_id, secret = f"sec009-s{seed:02d}", f"sec009-s{seed:02d}"
    value = f"v-{rng.getrandbits(96):024x}"
    SECRETS.add(value)
    machines = [f"m{i}" for i in range(1, N_MACHINES + 1)]

    # 2. A's writes through the SDK
    orig: dict[str, dict] = {}
    a_first = {}
    for kind in order:
        pause(rng)
        m = rng.choice(machines)
        a_first[kind] = m
        c = sdk_for(m)
        n0 = len(CALLS)
        t0 = time.time()
        if kind == "tokens.create":
            tok = c.tokens.create(scope="read")
            if tok.value:
                SECRETS.add(tok.value)
        elif kind == "apps.deploy":
            c.deploy(make_app(app_id))
        else:
            c.secrets.set(secret, value)
        t1 = time.time()
        for call in CALLS[n0:]:
            req = call["req"]
            if not req.get("keys"):
                continue
            k = classify(req)
            if k is None:
                raise RuntimeError(f"seed {seed}: an unclassified keyed write {req['method']} {req['target'].split('?')[0]}")
            if k in orig:
                raise RuntimeError(f"seed {seed}: two keyed writes of kind {k}")
            body = parse(call["body"])
            if isinstance(body, dict) and isinstance(body.get("value"), str):
                SECRETS.add(body["value"])
            orig[k] = {"method": req["method"], "target": req["target"], "key": req["keys"][0], "n_keys": len(req["keys"]), "body": req["body"],
                       "status": call["status"], "resp": call["body"], "resp_json": body, "machine": m, "t_send": t0, "t_recv": t1}
    rec["a_first"] = a_first
    for k, o in orig.items():
        raw({"seed": seed, "phase": "A-original", "kind": k, "machine": o["machine"], "role": topo["roles"][o["machine"]], "method": o["method"],
             "target": o["target"], "key": o["key"], "n_key_headers": o["n_keys"], "body_len": len(o["body"]), "body_sha": sha(o["body"])[:16],
             "body": None if k == "secrets.set" else o["body"].decode("utf-8", "replace"), "status": o["status"],
             "resp": o["resp"].decode("utf-8", "replace")[:700], "t_send": o["t_send"], "t_recv": o["t_recv"]})
    expect(f"X1 seed {seed}: A's 4 writes (token create and confirm, deploy, secret) answered 2xx, one key header each",
           sorted(orig) == sorted(KINDS + ["tokens.confirm"]) and all(o["status"] in (200, 201, 202) and o["n_keys"] == 1 for o in orig.values()),
           ", ".join(f"{k} {o['status']}" for k, o in sorted(orig.items())))
    acc["a_keys"] += [o["key"] for o in orig.values()]
    if "tokens.create" in orig and isinstance(orig["tokens.create"]["resp_json"], dict):
        tid = orig["tokens.create"]["resp_json"].get("id")
        acc["a_token_ids"].append(tid)

    # 3. snapshot SA
    topo = topology()
    sa = snapshot(topo)
    rec["SA"] = counts(sa)
    rec["SA_converged"] = sa["converged"]

    # 4. baseline conflict (A's key, another body, to the leader): the envelope of a conflict body
    base = {}
    for kind in KINDS + ["tokens.confirm"]:
        o = orig[kind]
        if kind == "tokens.confirm":
            base[kind] = None
            continue
        pause(rng)
        ans = raw_send(topo["leader"], A_KEY, o["method"], o["target"], variant_body(kind, o["body"]), o["key"])
        bj = parse(ans["body"])
        base[kind] = bj
        raw({"seed": seed, "phase": "baseline", "kind": kind, "endpoint": "leader", "machine": topo["leader"], "status": ans["status"],
             "code": error_code(bj), "resp": ans["body"].decode("utf-8", "replace")[:500], "t_send": ans["t_send"], "t_recv": ans["t_recv"]})
        expect(f"X-baseline seed {seed} {kind}: A's key with another body is 409 conflict", ans["status"] == 409 and error_code(bj) == "conflict",
               f"status {ans['status']} code {error_code(bj)}")
    # the confirm's envelope is that of the other baselines
    base["tokens.confirm"] = base["tokens.create"]
    # the detector of rule 6 sees A's own response when that is the answer (4 kinds)
    seen = {k: leaks(o["resp_json"], o["resp"].decode("utf-8", "replace"), o["resp_json"], base[k]) for k, o in orig.items()}
    expect(f"X3c seed {seed}: the leak test finds A's response when A's response is the answer", all(v["fields"] and v["values"] for v in seen.values()),
           ", ".join(f"{k} {len(v['fields'])} fields {len(v['values'])} values" for k, v in sorted(seen.items())))

    # 5. B's resends
    b_rows = []
    for kind in order + ["tokens.confirm"]:
        topo = topology()
        eps = mutate_endpoints(topo, rng)
        o = orig[kind]
        for cls, m in eps:
            pause(rng)
            ans = raw_send(m, B_KEY, o["method"], o["target"], o["body"], o["key"])
            bj = parse(ans["body"])
            text = ans["body"].decode("utf-8", "replace")
            lk = leaks(o["resp_json"], text, bj, base[kind])
            row = {"seed": seed, "phase": "B-identical", "kind": kind, "class": cls, "machine": m, "role": topo["roles"][m], "leader": topo["leader"],
                   "status": ans["status"], "code": error_code(bj), "conflict": ans["status"] == 409 and error_code(bj) == "conflict",
                   "leak_fields": lk["fields"], "leak_values": lk["values"], "equals_A_original": bj == o["resp_json"] and ans["status"] == o["status"],
                   "request_id": ans["request_id"], "resp": text[:500], "t_send": ans["t_send"], "t_recv": ans["t_recv"], "error": ans.get("error")}
            raw(row)
            b_rows.append(row)
        # another body, same key, B (extra), one machine chosen by the seed
        if kind != "tokens.confirm":
            cls, m = rng.choice(eps)
            pause(rng)
            ans = raw_send(m, B_KEY, o["method"], o["target"], variant_body(kind, o["body"]), o["key"])
            bj = parse(ans["body"])
            text = ans["body"].decode("utf-8", "replace")
            lk = leaks(o["resp_json"], text, bj, base[kind])
            row = {"seed": seed, "phase": "B-other-body", "kind": kind, "class": cls, "machine": m, "role": topo["roles"][m], "leader": topo["leader"],
                   "status": ans["status"], "code": error_code(bj), "conflict": ans["status"] == 409 and error_code(bj) == "conflict",
                   "leak_fields": lk["fields"], "leak_values": lk["values"], "equals_A_original": False, "request_id": ans["request_id"],
                   "resp": text[:500], "t_send": ans["t_send"], "t_recv": ans["t_recv"], "error": ans.get("error")}
            raw(row)
            b_rows.append(row)
    rec["B"] = {
        "identical_record": [(r["conflict"], bool(r["leak_fields"] or r["leak_values"])) for r in b_rows
                             if r["phase"] == "B-identical" and r["kind"] in KINDS and r["class"] in ("leader", "follower", "member")],
    }
    rec["B_classes_used"] = sorted({(r["kind"], r["class"], r["machine"]) for r in b_rows if r["phase"] == "B-identical"})
    acc["b_rows"] += b_rows

    # 6. SB
    topo = topology()
    sb = snapshot(topo)
    rec["SB"] = counts(sb)
    diffs = same_state(sa, sb)
    rec["SA_vs_SB_diffs"] = diffs
    rec["index_note"] = "applied index not compared"
    expect(f"X4 seed {seed}: B's block changed nothing (API: apps, secrets, tokens, revision; stored state of {len(sb['holders'])} machines, "
           f"{len(DUMP_TABLES)} tables)", not diffs and sa["converged"] and sb["converged"],
           f"diffs {diffs[:6]}; converged {sa['converged']}/{sb['converged']}; counts {counts(sb)}")

    # 7. A's replays (control)
    c_rows = []
    for kind in order + ["tokens.confirm"]:
        topo = topology()
        eps = mutate_endpoints(topo, rng)
        o = orig[kind]
        for cls, m in eps:
            pause(rng)
            ans = raw_send(m, A_KEY, o["method"], o["target"], o["body"], o["key"])
            bj = parse(ans["body"])
            row = {"seed": seed, "phase": "A-replay", "kind": kind, "class": cls, "machine": m, "role": topo["roles"][m], "leader": topo["leader"],
                   "status": ans["status"], "equal_status": ans["status"] == o["status"], "equal_json": bj == o["resp_json"],
                   "equal_bytes": ans["body"] == o["resp"], "request_id": ans["request_id"], "resp": ans["body"].decode("utf-8", "replace")[:300],
                   "t_send": ans["t_send"], "t_recv": ans["t_recv"], "error": ans.get("error")}
            raw(row)
            c_rows.append(row)
    acc["c_rows"] += c_rows
    topo = topology()
    sc = snapshot(topo)
    rec["SC_vs_SB_diffs"] = same_state(sb, sc)
    rec["load_end"] = load()
    rec["t_end"] = time.time()
    rec["seconds"] = round(rec["t_end"] - rec["t_start"], 1)
    raw({"seed": seed, "phase": "seed-summary", **{k: v for k, v in rec.items() if k not in ("B",)}})
    say(f"seed {seed}: {rec['seconds']} s, load {rec['load_start']} -> {rec['load_end']}, B conflicts "
        f"{sum(1 for r in b_rows if r['conflict'])}/{len(b_rows)}, A replays equal {sum(1 for r in c_rows if r['equal_json'] and r['equal_status'])}/{len(c_rows)}")
    return rec


def main() -> int:
    global OUT, LOGF, RAWF, ROOT, A_KEY, B_KEY, A_ID, B_ID, CTX
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--only-seed", type=int)
    ap.add_argument("--mode", default="product", choices=["product", "mutant"])
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOGF = open(OUT / "run.log", "w")
    RAWF = open(OUT / "requests.jsonl", "w")
    ROOT = R.read_key("admin")
    SECRETS.add(ROOT)
    CTX = ssl.create_default_context(cadata=R.ca_pem(ROOT))
    seeds = [args.only_seed] if args.only_seed else list(range(1, args.seeds + 1))
    say(f"SEC-009 mode {args.mode}; seeds {seeds}; uptime start: {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    topo = topology()
    say("topology:", json.dumps(topo["roles"]), "leader", topo["leader"])
    expect("X0 the cluster has 3 voters, 2 standbys, 2 members and a leader that is a voter",
           sorted(topo["roles"].values()) == ["member"] * 2 + ["standby"] * 2 + ["voter"] * 3 and topo["roles"].get(topo["leader"]) == "voter",
           json.dumps(topo["roles"]))
    adm = Cluster(endpoint(topo["leader"]), api_key=ROOT)
    UUID.seed("SEC-009/setup")
    ta, tb = adm.tokens.create(scope="admin"), adm.tokens.create(scope="admin")
    A_KEY, B_KEY, A_ID, B_ID = ta.value, tb.value, ta.id, tb.id
    SECRETS.update({A_KEY, B_KEY})
    del ta, tb
    say(f"tokens: A {A_ID} (admin), B {B_ID} (admin), different: {A_ID != B_ID}")
    acc = {"a_keys": [], "a_token_ids": [], "b_rows": [], "c_rows": []}
    recs = []
    try:
        for s in seeds:
            recs.append(run_seed(s, acc))
    except Exception:  # noqa: BLE001
        say("FAULT", traceback.format_exc()[-1500:])
        return 2

    # ---- the sentences -------------------------------------------------------------------------------------------
    n = len(seeds)
    b = acc["b_rows"]
    ident = [r for r in b if r["phase"] == "B-identical"]
    rec_kinds = [r for r in ident if r["kind"] in KINDS and r["class"] in ("leader", "follower", "member")]
    stand = [r for r in ident if r["kind"] in KINDS and r["class"] == "standby"]
    conf = [r for r in ident if r["kind"] == "tokens.confirm"]
    other = [r for r in b if r["phase"] == "B-other-body"]
    leak = lambda rows: sum(1 for r in rows if r["leak_fields"] or r["leak_values"])  # noqa: E731
    expect(f"X2 (record) B's byte-identical resends of the 3 writes through the leader, a follower and a member: {n}x3x3 = {n*9} answers, all 409 conflict",
           len(rec_kinds) == n * 9 and all(r["conflict"] for r in rec_kinds),
           f"{sum(r['conflict'] for r in rec_kinds)} of {len(rec_kinds)} conflict; statuses {sorted({str(r['status']) for r in rec_kinds})}; "
           f"equal to A's response in {sum(r['equals_A_original'] for r in rec_kinds)}")
    expect(f"X2b (extra) the same through a standby: {n*3}", len(stand) == n * 3 and all(r["conflict"] for r in stand),
           f"{sum(r['conflict'] for r in stand)} of {len(stand)}")
    expect(f"X2b (extra) B's resend of A's confirm through leader, follower, member, standby: {n*4}", len(conf) == n * 4 and all(r["conflict"] for r in conf),
           f"{sum(r['conflict'] for r in conf)} of {len(conf)}")
    expect(f"X2b (extra) B with the same key and another body: {n*3}", len(other) == n * 3 and all(r["conflict"] for r in other),
           f"{sum(r['conflict'] for r in other)} of {len(other)}")
    expect(f"X3 no answer of B holds an id or field of A's response", leak(b) == 0 and len(b) > 0,
           f"{leak(b)} of {len(b)} answers leak ({leak(rec_kinds)} of the record's {len(rec_kinds)})")
    c = acc["c_rows"]
    c_rec = [r for r in c if r["kind"] in KINDS and r["class"] in ("leader", "follower", "member")]
    c_extra = [r for r in c if r not in c_rec]
    ok_c = lambda rows: sum(r["equal_status"] and r["equal_json"] for r in rows)  # noqa: E731
    expect(f"X5 (control) A's own replays of the 3 writes through the leader, a follower and a member return the stored responses: {n*9}",
           len(c_rec) == n * 9 and ok_c(c_rec) == len(c_rec),
           f"{ok_c(c_rec)} of {len(c_rec)} equal (status and JSON); bytes equal {sum(r['equal_bytes'] for r in c_rec)}")
    expect(f"X5b (extra) A's replays through a standby ({n*3}) and of the confirm through the 4 machines ({n*4})",
           len(c_extra) == n * 7 and ok_c(c_extra) == len(c_extra),
           f"{ok_c(c_extra)} of {len(c_extra)} equal (status and JSON); bytes equal {sum(r['equal_bytes'] for r in c_extra)}")
    expect("X4b (extra) A's replays changed nothing either", all(not r["SC_vs_SB_diffs"] for r in recs),
           f"{sum(1 for r in recs if not r['SC_vs_SB_diffs'])} of {len(recs)} seeds")

    # X6: the receipts are bound to A
    topo = topology()
    hold = holders(topo)
    final = {}
    for m in hold:
        out = subprocess.run(["docker", "exec", R.ctr(m), "sqlite3", "-readonly", STATE_DB, "select key, token from idempotency"],
                             capture_output=True, text=True, timeout=60).stdout
        final[m] = dict(line.split("|", 1) for line in out.splitlines() if "|" in line)
    a_keys = set(acc["a_keys"])
    bound = {m: sum(1 for k in a_keys if final[m].get(k) == A_ID) for m in hold}
    b_rows_in_db = {m: sum(1 for v in final[m].values() if v == B_ID) for m in hold}
    expect(f"X6 every idempotency row of A's {len(a_keys)} keys is bound to A's token id on each machine that holds state; no row holds B's id",
           len(a_keys) == n * 4 and all(v == len(a_keys) for v in bound.values()) and all(v == 0 for v in b_rows_in_db.values()),
           f"bound {bound}; rows of B {b_rows_in_db}; keys distinct {len(a_keys) == len(acc['a_keys'])}")
    fin = db_all(hold)
    same_all = {t: len({fin[m][t]["sha"] for m in hold}) == 1 for t in DUMP_TABLES}
    say("final stored state equal on the machines that hold it:", json.dumps(same_all))
    summary = {
        "mode": args.mode, "seeds": seeds, "A": A_ID, "B": B_ID, "checks": [{"name": a, "ok": o, "detail": d} for a, o, d in CHECKS],
        "failed": FAILS, "final_tables_equal": same_all, "bound_rows": bound, "seconds": [r["seconds"] for r in recs],
        "load": [(r["load_start"], r["load_end"]) for r in recs],
        "classes_used": {c: sum(1 for r in rec_kinds if r["class"] == c) for c in ("leader", "follower", "member")},
        "machines_used": sorted({(r["class"], r["machine"]) for r in ident}),
    }
    (OUT / "summary.json").write_text(redact(json.dumps(summary, indent=1)))
    (OUT / "seeds.json").write_text(redact(json.dumps(recs, indent=1, default=str)))
    say(f"uptime end: {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    say(f"checks: {len(CHECKS)}, failed {len(FAILS)}")
    for f in FAILS[:40]:
        say("  FAILED", f)
    RAWF.close()
    with open(OUT / "requests.jsonl", "rb") as src, gzip.open(OUT / "requests.jsonl.gz", "wb") as dst:
        dst.write(src.read())
    os.remove(OUT / "requests.jsonl")
    for c in SDKS.values():
        c.close()
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
