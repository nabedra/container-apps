#!/usr/bin/env python3
"""SEC-032: token secrets are stored only as hashes, in every store and retry record (live part on three Docker controllers).

Run by run.sh on the WSL host beside a fleet of 3 idle machines made by helpers/shared/fleet.sh. The expectations are in expectations.md
(written before the first run). Credentials live in the memory of this process only: nothing prints or stores a key, a secret part or a
join token. The log has field names, lengths, counts and yes or no, and every line goes through scrub().

    python3 check.py --out OUT_DIR --mode product|control      (control = the same check on the mutant build)
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures as cf
import hashlib
import http.client
import io
import json
import math
import os
import random
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tarfile
import threading
import time
import traceback
import uuid
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
SDK = os.environ.get("NCA_SDK_SRC", str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
import scanner as SC  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

SEED = 32
CTRL = ["m1", "m2", "m3"]
APP = "sec032-web"
IMAGE = f"{R.SUBNET}.29:5000/live/busybox:stable"
ROUTE = {"admin": "/v3/tokens", "read": "/v3/apps", "infrastructure": "/v3/machines", "deploy": f"/v3/apps/{APP}"}
KEY_SCOPES = ["admin", "read", "infrastructure", "deploy"]
EXPIRES_MS = 3_600_000
BATCHES, BATCH = 10, 100
THREADS = 6
SCAN_DIRS = ["var/lib/nca", "etc/nca", "run/nca", "root"]

OUT: Path
LOGF = None
SCRUB: set[str] = set()
RESULTS: list[tuple[str, bool, str]] = []
LOCK = threading.Lock()
RETRIES = Counter()


def endpoint_ip(m: str) -> str:
    return R.ip(m)


# ---- logging that cannot carry a credential ---------------------------------------------------------------------------

def scrub(text: str) -> str:
    for piece in sorted(SCRUB, key=len, reverse=True):
        if piece in text:
            text = text.replace(piece, "***")
    return text


def say(msg: str) -> None:
    line = scrub(f"{time.strftime('%H:%M:%S')} {msg}")
    with LOCK:
        print(line, flush=True)
        if LOGF:
            LOGF.write(line + "\n")
            LOGF.flush()


def expect(eid: str, ok: bool, text: str) -> bool:
    RESULTS.append((eid, bool(ok), text))
    say(f"{'PASS' if ok else 'FAIL'} {eid} {text}")
    return bool(ok)


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def until(fn, seconds: float, what: str, every: float = 1.0):
    end = time.monotonic() + seconds
    last = None
    while True:
        try:
            got = fn()
            if got:
                return got
        except Exception as e:  # noqa: BLE001 - the cluster may be changing
            last = type(e).__name__
        if time.monotonic() >= end:
            raise RuntimeError(f"timed out after {seconds:g} s waiting for {what} (last error: {last})")
        time.sleep(every)


# ---- credentials, decoded in memory -----------------------------------------------------------------------------------

def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


KEY_RE = re.compile(r"nca_v1\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")
HEX12 = re.compile(r"[0-9a-f]{12}")

CREDS: list[dict] = []   # every credential of the run, with its values (memory only)
SCAN = SC.Scanner()
HSCAN = SC.Scanner()     # the SHA-256 forms (positive control)


def make_cred(value: str, kind: str, via: str, expect_id: str | None = None) -> dict:
    """Parse a key (nca_v1...) or a join token (ncaj_...) into its parts; register every form of it for the scan."""
    if value.startswith("nca_v1."):
        shape = "key"
        _, meta_part, secret_txt = value.split(".")
        meta = json.loads(unb64(meta_part))
        tid = meta["token_id"]
        secret = unb64(secret_txt)
        bearer = None
        hash_of = {"bearer_text": None, "secret": SC.sha256(secret)}
        stored_hash = SC.sha256(secret)
    elif value.startswith("ncaj_"):
        shape = "join"
        js = json.loads(unb64(value[5:]))
        bearer = js["bearer"]
        m = re.fullmatch(r"nca_tok_([0-9a-f]{12})_([A-Za-z0-9_\-]+)", bearer)
        if not m:
            raise RuntimeError("a join bearer of an unexpected shape")
        tid, secret_txt = m.group(1), m.group(2)
        secret = unb64(secret_txt)
        stored_hash = SC.sha256(bearer.encode())
        hash_of = {"bearer_text": stored_hash, "secret": SC.sha256(secret), "secret_text": SC.sha256(secret_txt.encode())}
    else:
        raise RuntimeError("a credential of an unexpected shape")
    if expect_id is not None and expect_id != tid:
        raise RuntimeError("the id in the credential is not the id of the token")
    c = dict(shape=shape, kind=kind, via=via, value=value, id=tid, secret=secret, secret_txt=secret_txt, bearer=bearer,
             secret_len=len(secret), stored_hash=stored_hash, alt_hashes=hash_of, idx=len(CREDS))
    for piece in (value, secret_txt, bearer or "", secret.hex(), secret.hex().upper()):
        if len(piece) >= 8:
            SCRUB.add(piece)
    CREDS.append(c)
    ci = SCAN.add(shape, SC.forms_of_credential(shape, value, secret, secret_txt, bearer))
    assert ci == c["idx"]
    hn = {"hash.raw": stored_hash, "hash.hex": stored_hash.hex().encode(), "hash.HEX": stored_hash.hex().upper().encode(),
          "hash.list": ",".join(str(b) for b in stored_hash).encode()}
    hi = HSCAN.add("hash", hn)
    assert hi == c["idx"]
    return c


# ---- raw HTTPS client -------------------------------------------------------------------------------------------------

class Raw:
    def __init__(self, ca_pem: str):
        self.ctx = ssl.create_default_context(cadata=ca_pem)

    def call(self, host: str, bearer: str | None, method: str, path: str, data: bytes | None = None, headers=None, timeout: float = 60.0):
        last = None
        for attempt in range(4):
            conn = http.client.HTTPSConnection(host, 7400, context=self.ctx, timeout=timeout)
            try:
                h = {"X-NCA-API-Version": "3"}
                if bearer is not None:
                    h["Authorization"] = f"Bearer {bearer}"
                if data is not None:
                    h["Content-Type"] = "application/json"
                h.update(headers or {})
                conn.request(method, path, body=data, headers=h)
                resp = conn.getresponse()
                return resp.status, resp.read()
            except (OSError, http.client.HTTPException) as e:  # transport fault: the same request (same Idempotency-Key) again
                last = type(e).__name__
                RETRIES[last] += 1
                time.sleep(1.0)
            finally:
                conn.close()
        raise RuntimeError(f"transport failure on {method} {path} after 4 attempts ({last})")

    def pages(self, host: str, bearer: str, path: str, limit: int = 1000, cap: int = 60):
        items, token = [], None
        for _ in range(cap):
            q = f"{path}?limit={limit}" + (f"&page_token={token}" if token else "")
            st, raw = self.call(host, bearer, "GET", q)
            if st != 200:
                return st, items
            body = json.loads(raw)
            items += body.get("items", [])
            token = body.get("next_page_token")
            if not token:
                break
        return 200, items


def error_code(raw: bytes) -> str | None:
    try:
        return json.loads(raw)["error"]["code"]
    except Exception:  # noqa: BLE001
        return None


S: dict = {"raw": None, "admin": None, "cluster_id": None, "leader": None}


def ip(m: str) -> str:
    return R.ip(m)


# ---- issuing, replaying, confirming ------------------------------------------------------------------------------------

def issue_request(kind: str, extra: dict | None = None) -> tuple[str, bytes]:
    """(path, body bytes) of the issuing request of a kind; the bytes are built once and reused for every replay."""
    extra = extra or {}
    if kind in KEY_SCOPES:
        body: dict = {"scope": kind, **extra}
        if kind == "deploy":
            body["workloads"] = [f"app/{APP}"]
        return "/v3/tokens", json.dumps(body).encode()
    role = "worker" if kind == "join-worker" or kind == "invite-infra-worker" else "controller"
    return "/v3/machines:invite", json.dumps({"role": role, **extra}).encode()


def use_status(c: dict, host: str, value: str | None = None) -> int:
    """The status of the credential's own call on ``host`` (keys: their route; join tokens: GET /v3/tokens)."""
    route = ROUTE.get(c["kind"], "/v3/tokens") if c["shape"] == "key" else "/v3/tokens"
    return S["raw"].call(host, value or c["value"], "GET", route)[0]


def expected_use(c: dict) -> int:
    return 200 if c["shape"] == "key" else 403


def listed_count(host: str, ids: set[str]) -> tuple[int, dict, list]:
    st, items = S["raw"].pages(host, S["admin"]["value"], "/v3/tokens")
    cnt = Counter(i["id"] for i in items)
    return st, {i: cnt.get(i, 0) for i in ids}, items


# ---- phases -----------------------------------------------------------------------------------------------------------

def phase_init() -> None:
    say(f"uptime at start: {uptime()}")
    rc, out, err = R.mx("m1", "nca", "init", "--name", R.P, "--advertise", f"{R.ip('m1')}:7400")
    text = out.decode(errors="replace") + "\n" + err.decode(errors="replace")
    found = KEY_RE.findall(text)
    expect("S-init", rc == 0 and len(found) == 1, f"nca init exit {rc}; keys printed: {len(found)}")
    if not found:
        raise RuntimeError("nca init printed no key")
    key = found[0]
    del text, out, err
    meta = json.loads(unb64(key.split(".")[1]))
    S["raw"] = Raw(meta["ca_certificate"])
    c = make_cred(key, "admin", "nca init", expect_id=meta["token_id"])
    S["admin"] = c
    until(lambda: S["raw"].call(ip("m1"), key, "GET", "/v3/info")[0] == 200, 60, "GET /v3/info on m1")
    S["cluster_id"] = json.loads(S["raw"].call(ip("m1"), key, "GET", "/v3/info")[1])["cluster_id"]


def phase_cluster() -> None:
    for m in ("m2", "m3"):
        tok = R.invite("m1", "controller")   # `nca machine invite` on m1; the value stays in memory
        make_cred(tok, "join-controller", f"nca machine invite (used by {m} to join)")
        t = time.time()
        rc, body = R.nca(m, "join", "--peer", f"{ip('m1')}:7400", "--token-stdin", "--advertise", f"{ip(m)}:7400", input=(tok + "\n").encode())
        say(f"join {m} as controller: exit {rc}, {time.time() - t:.0f} s")
        if rc:
            raise RuntimeError(f"join of {m} failed (exit {rc})")
    api = R.Api(ip("m1"), S["admin"]["value"])
    R.wait_until("3 active machines", lambda: R.machines_active(api, 3), 300, log=say)
    R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 240, log=say)
    st = api.get("/v3/cluster/status")
    leader_id = st.get("leader_id")
    S["leader"] = None
    for mach in api.items("/v3/machines"):
        if mach["id"] == leader_id:
            S["leader"] = f"m{int(mach['address'].rsplit(':', 1)[0].rsplit('.', 1)[1]) - 10}"
    say(f"cluster: voters {len(st['voter_ids'])}, machines {st['machine_count']}, quorum {st['quorum_available']}, leader {S['leader']}")
    with Cluster(f"https://{ip('m1')}:7400", api_key=S["admin"]["value"]) as cl:
        dep = cl.deploy(App(APP, image=IMAGE, scale=0, command=["sleep", "3600"], reserved_cpu=0.05, reserved_memory="32Mi"))
        say(f"deployed {APP} at scale 0: action {dep.action}")


def phase_matrix(rng: random.Random) -> None:
    say(f"-- kind matrix; uptime {uptime()}")
    raw: Raw = S["raw"]
    admin = S["admin"]
    plan = [("admin", {}), ("read", {}), ("infrastructure", {}), ("deploy", {"expires_in": EXPIRES_MS}),
            ("join-worker", {"expires_in": EXPIRES_MS}), ("join-controller", {"expires_in": EXPIRES_MS}),
            ("invite-infra-worker", {"expires_in": EXPIRES_MS, "max_uses": 2, "labels": {"sec032": "matrix"}})]
    mat: dict[str, dict] = {}
    e1 = e2 = e3l = e3b = e4 = e5 = e6 = 0
    n_e1 = n_e2 = n_e3l = n_e3b = n_e4 = n_e5 = n_e6 = 0
    statuses = Counter()
    for kind, extra in plan:
        issuer_bearer = mat["infrastructure"]["value"] if kind == "invite-infra-worker" else admin["value"]
        c0 = rng.choice(CTRL)
        path, body = issue_request(kind, extra)
        key = uuid.uuid4().hex
        st, ans = raw.call(ip(c0), issuer_bearer, "POST", path, body, {"Idempotency-Key": key})
        statuses[("issue", st)] += 1
        n_e1 += 1
        if st != 201:
            expect(f"E1-{kind}", False, f"issuing POST answered {st} {error_code(ans)}")
            continue
        a = json.loads(ans)
        value = a.get("value")
        want_scope = {"join-worker": "join-as-worker", "join-controller": "join-as-controller", "invite-infra-worker": "join-as-worker"}.get(kind, kind)
        ok1 = bool(value) and a.get("id") and a.get("scope") == want_scope
        e1 += bool(ok1)
        c = make_cred(value, kind, f"{path} on {c0}", expect_id=a["id"])
        c.update(issuer=c0, key=key, body=body, path=path, issuer_bearer=issuer_bearer, original=ans, bearer_of_issuer=issuer_bearer)
        mat[kind] = c
        # E3 before the replays: not listed, bearer refused
        for m in CTRL:
            n_e3l += 1
            stl, cnt, _ = listed_count(ip(m), {c["id"]})
            e3l += (stl == 200 and cnt[c["id"]] == 0)
            n_e3b += 1
            e3b += (use_status(c, ip(m)) == 401)
        # E2 replays on each controller (same key, same body, same bearer)
        order = CTRL[:]
        rng.shuffle(order)
        for m in order:
            n_e2 += 1
            st2, ans2 = raw.call(ip(m), issuer_bearer, "POST", path, body, {"Idempotency-Key": key})
            statuses[("replay", st2)] += 1
            e2 += (st2 == 201 and ans2 == ans)
        # E3 again after the replays
        for m in CTRL:
            n_e3l += 1
            stl, cnt, _ = listed_count(ip(m), {c["id"]})
            e3l += (stl == 200 and cnt[c["id"]] == 0)
            n_e3b += 1
            e3b += (use_status(c, ip(m)) == 401)
        # E4 confirm by the issuer
        cc = rng.choice(CTRL)
        n_e4 += 1
        stc, ansc = raw.call(ip(cc), issuer_bearer, "POST", f"/v3/tokens/{c['id']}:confirm", b"{}")
        statuses[("confirm", stc)] += 1
        okc = stc == 200 and json.loads(ansc).get("active") is True
        listed_once = used = 0
        for m in CTRL:
            stl, cnt, items = listed_count(ip(m), {c["id"]})
            listed_once += (stl == 200 and cnt[c["id"]] == 1)
            s_use = use_status(c, ip(m))
            if s_use != expected_use(c):
                time.sleep(1.0)
                RETRIES["use-after-confirm"] += 1
                s_use = use_status(c, ip(m))
            used += (s_use == expected_use(c))
        e4 += bool(okc and listed_once == 3 and used == 3)
        say(f"matrix {kind}: confirm {stc}, listed once on {listed_once} of 3 controllers, own call as expected on {used} of 3")
        # E5 retry after confirm
        n_e5 += 1
        c5 = rng.choice(CTRL)
        st5, ans5 = raw.call(ip(c5), issuer_bearer, "POST", path, body, {"Idempotency-Key": key})
        stl, cnt, _ = listed_count(ip(c5), {c["id"]})
        e5 += (st5 == 201 and ans5 == ans and cnt[c["id"]] == 1)
        # E6: another caller, same key and body
        if issuer_bearer == admin["value"]:
            cross = c["value"] if kind == "admin" else mat["admin"]["value"]
        else:
            cross = admin["value"]
        n_e6 += 1
        c6 = rng.choice(CTRL)
        st6, ans6 = raw.call(ip(c6), cross, "POST", path, body, {"Idempotency-Key": key})
        st6n, ans6n = raw.call(ip(c6), None, "POST", path, body, {"Idempotency-Key": key})
        leak = (c["id"].encode() in ans6) or (b'"value"' in ans6)
        e6 += (st6 in (403, 409) and not leak and st6n == 401)
        statuses[("cross-caller", st6)] += 1
    expect("E1", e1 == n_e1 == 7, f"{e1} of {n_e1} issuing POSTs answered 201 with a value, an id and the requested scope; statuses {dict(statuses)}")
    expect("E2", e2 == n_e2 == 21, f"{e2} of {n_e2} replays (3 controllers x 7 kinds) answered 201 byte-identical to the original, value included")
    expect("E3", e3l == n_e3l == 42 and e3b == n_e3b == 42,
           f"before the confirm and after the replays: not listed {e3l} of {n_e3l} listings, value refused 401 {e3b} of {n_e3b} calls")
    expect("E4", e4 == n_e4 == 7, f"{e4} of {n_e4} kinds: confirm 200 active, listed exactly once and the credential's own call as expected on 3 of 3 controllers")
    expect("E5", e5 == n_e5 == 7, f"{e5} of {n_e5} retries after the confirm answered 201 byte-identical and the id stayed listed once")
    expect("E6", e6 == n_e6 == 7, f"{e6} of {n_e6}: same key from another admin key is 403 or 409 without value or id, and 401 without credential")
    # E7
    ok7 = 0
    for sc in ("join-as-worker", "join-as-controller"):
        st7, a7 = raw.call(ip(rng.choice(CTRL)), admin["value"], "POST", "/v3/tokens", json.dumps({"scope": sc}).encode(), {"Idempotency-Key": uuid.uuid4().hex})
        ok7 += (st7 == 400 and error_code(a7) == "invalid")
    expect("E7", ok7 == 2, f"POST /v3/tokens with scope join-as-worker and join-as-controller refused 400 invalid: {ok7} of 2")
    S["matrix"] = mat


def phase_bulk(rng: random.Random) -> None:
    say(f"-- bulk of {BATCHES * BATCH} credentials; uptime {uptime()}")
    raw: Raw = S["raw"]
    admin = S["admin"]["value"]
    kinds = (["admin"] * 20 + ["read"] * 20 + ["infrastructure"] * 20 + ["deploy"] * 20 + ["join-worker"] * 10 + ["join-controller"] * 10)
    bulk: list[dict] = []
    tot = Counter()
    for b in range(BATCHES):
        ks = kinds[:]
        rng.shuffle(ks)
        plan = []
        for k in ks:
            plan.append(dict(kind=k, issuer=rng.choice(CTRL), replay=None, third=rng.choice(CTRL), confirmer=rng.choice(CTRL), user=rng.choice(CTRL),
                             key=uuid.uuid4().hex, expire=rng.random() < 0.5))
            plan[-1]["replay"] = rng.choice([m for m in CTRL if m != plan[-1]["issuer"]])
        listctl = CTRL[b % 3]

        def stage_a(p):
            extra = {"expires_in": EXPIRES_MS} if (p["expire"] or p["kind"].startswith("join")) else {}
            path, body = issue_request(p["kind"], extra)
            st, ans = raw.call(ip(p["issuer"]), admin, "POST", path, body, {"Idempotency-Key": p["key"]})
            p["st_issue"] = st
            if st != 201:
                p["err"] = error_code(ans)
                return p
            a = json.loads(ans)
            p["original"], p["value"], p["tid"] = ans, a.get("value"), a.get("id")
            st2, ans2 = raw.call(ip(p["replay"]), admin, "POST", path, body, {"Idempotency-Key": p["key"]})
            p["st_replay"], p["replay_equal"] = st2, (ans2 == ans)
            p["path"], p["body"] = path, body
            return p

        with cf.ThreadPoolExecutor(THREADS) as ex:
            plan = list(ex.map(stage_a, plan))
        creds = []
        for p in plan:
            if p["st_issue"] != 201:
                tot["issue_not_201"] += 1
                continue
            c = make_cred(p["value"], p["kind"], f"bulk batch {b}", expect_id=p["tid"])
            c.update(issuer=p["issuer"], replay_on=p["replay"], st_replay=p["st_replay"], replay_equal=p["replay_equal"])
            p["cred"] = c
            creds.append(c)
            tot["issued"] += 1
            tot["replay_201_identical"] += bool(p["st_replay"] == 201 and p["replay_equal"])
        # stage B: inactive (after issue and replay): value refused 401 on a third controller, none of the ids listed on the batch's controller
        def stage_b(p):
            c = p.get("cred")
            return c is not None and use_status(c, ip(p["third"])) == 401

        with cf.ThreadPoolExecutor(THREADS) as ex:
            tot["inactive_401"] += sum(ex.map(stage_b, plan))
        stl, cnt, items = listed_count(ip(listctl), {c["id"] for c in creds})
        tot["listed_while_inactive"] += sum(1 for v in cnt.values() if v)
        tot["listings_pre"] += 1
        tot["listing_pre_ok"] += (stl == 200)

        def stage_c(p):
            c = p.get("cred")
            if c is None:
                return False
            st, ans = raw.call(ip(p["confirmer"]), admin, "POST", f"/v3/tokens/{c['id']}:confirm", b"{}")
            return st == 200 and json.loads(ans).get("active") is True

        with cf.ThreadPoolExecutor(THREADS) as ex:
            tot["confirm_200"] += sum(ex.map(stage_c, plan))

        def stage_d(p):
            c = p.get("cred")
            if c is None:
                return (False, False)
            s = use_status(c, ip(p["user"]))
            retried = False
            if s != expected_use(c):
                time.sleep(1.0)
                retried = True
                RETRIES["use-after-confirm"] += 1
                s = use_status(c, ip(p["user"]))
            return (s == expected_use(c), retried)

        with cf.ThreadPoolExecutor(THREADS) as ex:
            res = list(ex.map(stage_d, plan))
        tot["usable"] += sum(1 for r in res if r[0])
        tot["usable_after_retry"] += sum(1 for r in res if r[0] and r[1])
        stl, cnt, items = listed_count(ip(listctl), {c["id"] for c in creds})
        tot["listed_after_confirm"] += sum(1 for v in cnt.values() if v == 1)
        tot["list_value_null"] += sum(1 for i in items if i.get("value") is None and i.get("bootstrap") is None)
        tot["list_items"] += len(items)
        bulk += creds
        say(f"batch {b}: issued {len(creds)}, replay identical {tot['replay_201_identical']}, inactive 401 {tot['inactive_401']}, confirm {tot['confirm_200']}, "
            f"usable {tot['usable']}; uptime {uptime()}")
    S["bulk"] = bulk
    n = BATCHES * BATCH
    expect("B1", tot["issued"] == n and len({c["value"] for c in bulk}) == n and len({c["secret"] for c in bulk}) == n and len({c["id"] for c in bulk}) == n,
           f"{tot['issued']} of {n} issuing POSTs answered 201; distinct values {len({c['value'] for c in bulk})}, secrets {len({c['secret'] for c in bulk})}, ids {len({c['id'] for c in bulk})}")
    lens = [c["secret_len"] for c in bulk]
    expect("B2", all(x >= 16 for x in lens), f"secret length in bytes: min {min(lens)}, max {max(lens)} ({8 * min(lens)} bits at least); under 16 bytes: {sum(1 for x in lens if x < 16)}")
    allb = b"".join(c["secret"][:32].ljust(32, b"\0") for c in bulk)
    ones = sum(bin(x).count("1") for x in allb)
    frac = ones / (8 * len(allb))
    freq = Counter(allb)
    exp_n = len(allb) / 256
    chi = sum((freq.get(i, 0) - exp_n) ** 2 / exp_n for i in range(256))
    pos_distinct = [len({c["secret"][i] for c in bulk if len(c["secret"]) > i}) for i in range(32)]
    srt = sorted(c["secret"] for c in bulk)
    lcp = max(SC._lcp(srt[i], srt[i + 1]) for i in range(len(srt) - 1))
    expect("B3", 0.495 <= frac <= 0.505 and 180 <= chi <= 340 and min(pos_distinct) >= 230 and lcp <= 4,
           f"over {len(allb)} secret bytes: fraction of 1 bits {frac:.5f}; chi-square (255 df) {chi:.1f}; distinct values per byte position min {min(pos_distinct)}; longest common prefix of two secrets {lcp} bytes")
    expect("B4", tot["replay_201_identical"] == n, f"{tot['replay_201_identical']} of {n} replays (same key, a controller other than the issuer's) answered 201 byte-identical to the original")
    expect("B5", tot["inactive_401"] == n and tot["listed_while_inactive"] == 0 and tot["listing_pre_ok"] == BATCHES,
           f"before the confirm and after the replay: value refused 401 for {tot['inactive_401']} of {n}; ids found in the list: {tot['listed_while_inactive']} of {n} ({tot['listing_pre_ok']} of {BATCHES} listings answered 200)")
    expect("B6", tot["confirm_200"] == n and tot["usable"] == n and tot["listed_after_confirm"] == n,
           f"confirm 200 for {tot['confirm_200']} of {n}; the credential's own call as expected for {tot['usable']} of {n} ({tot['usable_after_retry']} needed the repeat after 1 s); listed exactly once after the confirm {tot['listed_after_confirm']} of {n}")
    expect("B7", tot["list_value_null"] == tot["list_items"] and tot["list_items"] > 0, f"list items with value and bootstrap null: {tot['list_value_null']} of {tot['list_items']} (all pages of the {BATCHES} last-listings)")


# ---- the stored view ---------------------------------------------------------------------------------------------------

def tar_stream(m: str):
    """Yield (name, bytes) of every regular file of SCAN_DIRS on machine m, from a tar stream (nothing is written to disk)."""
    cmd = ["docker", "exec", R.ctr(m), "tar", "-C", "/", "--ignore-failed-read", "-cf", "-", *SCAN_DIRS]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with tarfile.open(fileobj=p.stdout, mode="r|") as tf:
        for member in tf:
            if member.isreg():
                f = tf.extractfile(member)
                yield member.name, (f.read() if f else b"")
    p.stdout.close()
    err = p.stderr.read().decode(errors="replace")
    p.wait()
    yield "!tar-stderr", err.encode()


def with_sqlite(blobs: dict[str, bytes], fn):
    """Write ``blobs`` (name -> bytes) into a private directory of /dev/shm, call fn(dir), remove the directory."""
    d = Path("/dev/shm") / f"{R.P}-{os.getpid()}-{uuid.uuid4().hex[:6]}"
    d.mkdir(mode=0o700)
    try:
        for name, data in blobs.items():
            (d / name).write_bytes(data)
        return fn(d)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _done_keys(node) -> tuple:
    """The field names of the retained answer of a PutToken (the dict that has id, role, expires_at and uses_left), found anywhere in the row."""
    if isinstance(node, dict):
        if {"id", "role", "expires_at", "uses_left"} <= set(node):
            return tuple(sorted(node))
        for v in node.values():
            r = _done_keys(v)
            if r != ("other",):
                return r
    return ("other",)


def cell_scan(db_path: Path) -> dict:
    """Scan every cell of every table. Returns {table: {rows, bytes, hits Counter, hash_hits Counter}} and keeps the token and idempotency views."""
    con = sqlite3.connect(str(db_path))
    con.text_factory = bytes
    res: dict = {"tables": {}, "token": None, "idem": None}
    names = [r[0].decode() for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    for t in names:
        rows = nbytes = 0
        hits: Counter = Counter()
        hhits: Counter = Counter()
        for row in con.execute(f'SELECT * FROM "{t}"'):
            rows += 1
            for cell in row:
                if isinstance(cell, bytes) and cell:
                    nbytes += len(cell)
                    hits += SCAN.scan(cell)
                    hhits += HSCAN.scan(cell)
        res["tables"][t] = dict(rows=rows, bytes=nbytes, hits=hits, hash_hits=hhits)
    if "token" in names:
        res["token"] = {r[0].decode(): dict(hash=bytes(r[1]) if r[1] is not None else b"", state=(r[2] or b"").decode(), sealed=(len(r[3]) if r[3] else 0), run=r[4])
                        for r in con.execute("SELECT id, hash, state, sealed_response, run FROM token")}
    if "idempotency" in names:
        shapes = Counter()
        others = []
        n = 0
        for key, token, resp in con.execute("SELECT key, token, response FROM idempotency"):
            n += 1
            try:
                body = json.loads(resp)
                shapes[_done_keys(body)] += 1
                if _done_keys(body) == ("other",):
                    others.append(resp[:100].decode(errors="replace"))
            except Exception:  # noqa: BLE001
                shapes[("unparsed",)] += 1
        res["idem"] = dict(rows=n, shapes=shapes, others=others)
    con.close()
    return res


def phase_stored(rng: random.Random, mode: str) -> dict:
    say(f"-- stored view; uptime {uptime()}")
    out: dict = {"machines": {}}
    n = len(CREDS)
    say(f"credentials in the scan: {n} ({sum(1 for c in CREDS if c['shape'] == 'key')} keys, {sum(1 for c in CREDS if c['shape'] == 'join')} join tokens); needles {len(SCAN.needles) or 'built next'}")
    SCAN.build()
    HSCAN.build()
    say(f"needles: {len(SCAN.needles)} (windows {len(SCAN.table)}); hash needles {len(HSCAN.needles)}")
    # backups of the running cluster, read into memory
    backups: dict[str, bytes] = {}
    for m in CTRL:
        rc, body = R.nca(m, "cluster", "backup", "--out", "/root/sec032-bk.db")
        rc2, data, _ = R.mx(m, "cat", "/root/sec032-bk.db")
        R.mx(m, "rm", "-f", "/root/sec032-bk.db")
        say(f"backup on {m}: exit {rc}, {len(data)} bytes, cat exit {rc2}")
        if rc == 0 and rc2 == 0 and data:
            backups[f"socket-{m}"] = data
    stb, data = S["raw"].call(ip(rng.choice(CTRL)), S["admin"]["value"], "GET", "/v3/backup", timeout=300)
    say(f"GET /v3/backup: {stb}, {len(data)} bytes")
    if stb == 200:
        backups["api"] = data
    out["backups_taken"] = len(backups)
    # stop the daemons
    for m in CTRL:
        R.mx(m, "systemctl", "stop", "nca")
    states = {}
    for m in CTRL:
        rc, o, _ = R.mx(m, "systemctl", "is-active", "nca")
        states[m] = o.decode().strip()
    say(f"daemons after systemctl stop: {states}")
    out["stopped"] = states
    # journal
    jr = {}
    for m in CTRL:
        rc, o, e = R.mx(m, "journalctl", "--no-pager", "-o", "cat", timeout=600)
        jr[m] = o
        say(f"journal of {m}: {len(o)} bytes, {o.count(b'\n')} lines (exit {rc})")
    out["journal"] = {}
    for m in CTRL:
        h = SCAN.scan(jr[m])
        out["journal"][m] = dict(bytes=len(jr[m]), lines=jr[m].count(b"\n"), hits=sum(h.values()), by_form=Counter(k[1].split(".")[0] for k in h.elements()), creds=len({k[0] for k in h}))
    del jr
    # files
    scan_rows = []
    for m in CTRL:
        info: dict = dict(files=0, bytes=0, hits=Counter(), hits_creds=set(), hits_files=Counter(), hits_dirs=Counter(), hits_detail={}, dbs={}, hash_found={}, hash_sets={}, tar_stderr="")
        dbblobs: dict[str, bytes] = {}
        for name, data in tar_stream(m):
            if name == "!tar-stderr":
                info["tar_stderr"] = data.decode(errors="replace")[:300]
                continue
            h = SCAN.scan(data)
            hh = HSCAN.scan(data) if name.startswith("var/lib/nca") else Counter()
            info["files"] += 1
            info["bytes"] += len(data)
            for k, v in h.items():
                info["hits"][k[1].split(".")[0]] += v
                info["hits_creds"].add(k[0])
                info["hits_files"][name] += v
                info["hits_dirs"][name.split("/")[0] + ("/" + name.split("/")[1] if name.startswith("var/") else "")] += v
                info["hits_detail"].setdefault(name, Counter())[f"{CREDS[k[0]]['kind']} ({CREDS[k[0]]['via']})"] += v
            base = name.rsplit("/", 1)[-1]
            if name.startswith("var/lib/nca") and (".db" in base):
                dbblobs[name.replace("/", "__")] = data
                info["dbs"][name] = dict(bytes=len(data), hash_found=len({k[0] for k in hh}), hash_forms=Counter(k[1] for k in hh.elements()))
                info["hash_sets"][name] = {k[0] for k in hh if k[1] == "hash.raw"}
            scan_rows.append((m, name, len(data), hashlib.sha256(data).hexdigest(), sum(h.values()), len({k[0] for k in hh})))
        info["file_modes"] = {}
        for fn in info["hits_detail"]:
            rcm, om, _ = R.mx(m, "stat", "-c", "%a %U", "/" + fn)
            info["file_modes"][fn] = om.decode().strip()
        # cell scan of the databases
        if dbblobs:
            # one directory per machine; the databases keep their names (state.db, raft.db, local.db and their -wal / -shm)
            files = {k.rsplit("__", 1)[-1]: v for k, v in dbblobs.items() if not k.endswith("-shm")}
            info["cell"] = with_sqlite(files, lambda d: {f.name: cell_scan(d / f.name) for f in sorted(d.iterdir()) if f.name.endswith(".db")})
        out["machines"][m] = info
        say(f"{m}: {info['files']} files, {info['bytes']} bytes read; raw hits {sum(info['hits'].values())} ({len(info['hits_creds'])} credentials); databases {sorted(info['cell'])}")
    # backups
    out["backup"] = {}
    for name, data in backups.items():
        h = SCAN.scan(data)
        hh = HSCAN.scan(data)
        rec = dict(bytes=len(data), hits=sum(h.values()), hit_creds=len({k[0] for k in h}), hash_found=len({k[0] for k in hh}), sqlite=data[:16] == b"SQLite format 3\0")
        if rec["sqlite"]:
            cell = with_sqlite({"b.db": data}, lambda d: cell_scan(d / "b.db"))
            rec["cell_hits"] = sum(sum(t["hits"].values()) for t in cell["tables"].values())
            rec["token_rows"] = len(cell["token"] or {})
            rec["sealed_nonempty"] = sum(1 for r in (cell["token"] or {}).values() if r["sealed"])
            rec["idem_rows"] = (cell["idem"] or {}).get("rows")
            rec["tables"] = {t: v["rows"] for t, v in cell["tables"].items()}
            rec["hash_in_token"] = sum(1 for c in CREDS if any(r["hash"] == c["stored_hash"] for r in [(cell["token"] or {}).get(c["id"], {"hash": b""})]))
        out["backup"][name] = rec
    out["scan_rows"] = scan_rows
    return out


def judge_stored(res: dict, mode: str) -> None:
    n = len(CREDS)
    # S1
    expect("S1", all(res["machines"][m]["files"] > 0 and any(k.endswith("state.db") for k in res["machines"][m]["dbs"]) for m in CTRL),
           "files read per machine: " + ", ".join(f"{m} {res['machines'][m]['files']} files {res['machines'][m]['bytes']} bytes" for m in CTRL))
    # S2
    raw_hits = {m: sum(res["machines"][m]["hits"].values()) for m in CTRL}
    cell_hits = {m: sum(sum(t["hits"].values()) for db in res["machines"][m]["cell"].values() for t in db["tables"].values()) for m in CTRL}
    cell_dbs = {m: sorted(res["machines"][m]["cell"]) for m in CTRL}
    expect("S2-raw", all(v == 0 for v in raw_hits.values()),
           f"hits of any form of {n} credentials in the files of /var/lib/nca, /etc/nca, /run/nca and /root: {raw_hits}"
           + f"; hits by directory {({m: dict(res['machines'][m]['hits_dirs']) for m in CTRL})}"
           + ("" if all(v == 0 for v in raw_hits.values()) else "; by form " + str({m: dict(res['machines'][m]['hits']) for m in CTRL})
              + "; files " + str({m: {f: (dict(c), res['machines'][m]['file_modes'].get(f)) for f, c in res['machines'][m]['hits_detail'].items()} for m in CTRL})))
    var_lib = {m: sum(v for f, v in res["machines"][m]["hits_files"].items() if f.startswith("var/lib/nca")) for m in CTRL}
    say(f"INFO hits in /var/lib/nca alone (the record's own scope): {var_lib}")
    expect("S2-cells", all(v == 0 for v in cell_hits.values()) and all({"state.db", "raft.db", "local.db"} <= set(cell_dbs[m]) for m in CTRL),
           f"hits in the cells of every table of {cell_dbs['m1']}: {cell_hits}")
    # S3
    jh = {m: res["journal"][m]["hits"] for m in CTRL}
    expect("S3", all(v == 0 for v in jh.values()), f"hits in the journal: {jh} ({', '.join(f'{m} {res['journal'][m]['lines']} lines {res['journal'][m]['bytes']} bytes' for m in CTRL)})")
    # S4
    idem = {}
    raftlog = {}
    for m in CTRL:
        cell = res["machines"][m]["cell"]
        st = cell.get("state.db")
        rt = cell.get("raft.db")
        idem[m] = (sum(st["tables"]["idempotency"]["hits"].values()) if st and "idempotency" in st["tables"] else None,
                   st["tables"]["idempotency"]["rows"] if st and "idempotency" in st["tables"] else None)
        raftlog[m] = (sum(sum(t["hits"].values()) for t in rt["tables"].values()) if rt else None,
                      rt["tables"].get("log", {}).get("rows") if rt else None)
    shapes = {m: dict(res["machines"][m]["cell"]["state.db"]["idem"]["shapes"]) for m in CTRL}
    say(f"INFO retained answers that are not a PutToken answer (first 100 characters): {res['machines']['m1']['cell']['state.db']['idem']['others']}")
    bad_fields = {m: sorted({f for shape in shapes[m] for f in shape if f in ("value", "bootstrap", "response", "sealed_response")}) for m in CTRL}
    expect("S4", all(v[0] == 0 and (v[1] or 0) >= 1007 for v in idem.values()) and all(v[0] == 0 for v in raftlog.values()) and not any(bad_fields.values()),
           f"idempotency table (hits, rows): {idem}; Raft log tables (hits, entries): {raftlog}; shapes of the retained answers {shapes['m1']}; fields named value, bootstrap or response in a retained answer: {bad_fields}")
    # S5
    bk = res["backup"]
    expect("S5", len(bk) == 4 and all(v["hits"] == 0 and v.get("cell_hits", 0) == 0 for v in bk.values()),
           f"backups {len(bk)}: " + str({k: dict(bytes=v["bytes"], raw_hits=v["hits"], cell_hits=v.get("cell_hits"), sqlite=v["sqlite"]) for k, v in bk.items()}))
    # S6
    s6_ok = True
    parts = []
    for m in CTRL:
        tok = res["machines"][m]["cell"]["state.db"]["token"]
        found = other = missing = bare_secret = bare_text = eq_secret = 0
        missing_kinds = Counter()
        for c in CREDS:
            row = tok.get(c["id"])
            if row is None:
                missing += 1
                missing_kinds[c["via"].split(" (")[0]] += 1
                continue
            if row["hash"] == c["stored_hash"] and len(row["hash"]) == 32:
                found += 1
            else:
                other += 1
            if c["shape"] == "join" and row["hash"] == c["alt_hashes"]["secret"]:
                bare_secret += 1
            if c["shape"] == "join" and row["hash"] == c["alt_hashes"]["secret_text"]:
                bare_text += 1
            if row["hash"] == c["secret"]:
                eq_secret += 1
        allowed_missing = missing_kinds.get("nca machine invite", 0) <= 2 and sum(missing_kinds.values()) == missing_kinds.get("nca machine invite", 0)
        s6_ok &= (found + missing == n and other == 0 and eq_secret == 0 and allowed_missing)
        sf = res["machines"][m]["dbs"].get("var/lib/nca/state.db", {})
        rf = res["machines"][m]["dbs"].get("var/lib/nca/raft.db", {})
        parts.append(f"{m}: hash column equals SHA-256 of the key's secret or the join bearer for {found} of {n} (row absent {missing} {dict(missing_kinds)}, different {other}); "
                     f"column equal to a secret {eq_secret}; join rows equal to SHA-256 of the bare secret bytes {bare_secret}, of the bare secret text {bare_text}; "
                     f"raw hash found in state.db {sf.get('hash_forms', {}).get('hash.raw', 0)} credentials; decimal-list hash found in raft.db {rf.get('hash_forms', {}).get('hash.list', 0)}")
    expect("S6", s6_ok, "positive control: " + " | ".join(parts))
    union = {}
    for m in CTRL:
        sets = res["machines"][m]["hash_sets"]
        union[m] = (len(set().union(*[v for k, v in sets.items() if k.startswith("var/lib/nca/state.db")])), {k.rsplit("/", 1)[-1]: len(v) for k, v in sets.items()})
    expect("S6b", all(union[m][0] == n for m in CTRL), f"the raw 32-byte SHA-256 of each credential is found in the bytes of state.db and state.db-wal together: {({m: union[m] for m in CTRL})} of {n}")
    extra = {}
    for m in CTRL:
        tok = res["machines"][m]["cell"]["state.db"]["token"]
        known = {c["id"] for c in CREDS}
        extra[m] = {i: dict(state=r["state"], sealed=r["sealed"], run=r["run"]) for i, r in tok.items() if i not in known}
    say(f"INFO rows of the token table that are none of the {n} credentials: {extra}")
    # S7
    bparts = {}
    s7 = True
    for k, v in bk.items():
        s7 &= bool(v["sqlite"]) and v.get("sealed_nonempty", 1) == 0 and v.get("hash_in_token", 0) >= n - 2
        bparts[k] = dict(token_rows=v.get("token_rows"), sealed_nonempty=v.get("sealed_nonempty"), hash_in_token=v.get("hash_in_token"), raw_hash_found=v["hash_found"], idem_rows=v.get("idem_rows"))
    expect("S7", s7, f"backups: {bparts}")


# ---- the scanner's own control -----------------------------------------------------------------------------------------

def scanner_control(rng: random.Random) -> None:
    planted, found, missing = SC.selftest(rng)
    expect("S0", planted == found and not missing, f"scanner control on made-up credentials: every needle planted at the 8 offsets modulo 8: planted {planted}, found {found}, not found {missing}")


# ---- main ---------------------------------------------------------------------------------------------------------------

def main() -> int:
    global OUT, LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--mode", default="product")
    args = ap.parse_args()
    OUT = Path(args.out)
    OUT.mkdir(parents=True, exist_ok=True)
    LOGF = open(OUT / "run.log", "w")
    rng = random.Random(SEED)
    t0 = time.time()
    say(f"SEC-032 mode {args.mode} seed {SEED}; uptime {uptime()}")
    try:
        scanner_control(random.Random(SEED))
        phase_init()
        phase_cluster()
        phase_matrix(rng)
        phase_bulk(rng)
        stored = phase_stored(rng, args.mode)
        judge_stored(stored, args.mode)
        with open(OUT / "scan.tsv", "w") as f:
            f.write("machine\tfile\tbytes\tsha256\traw_hits\thash_credentials_found\n")
            for r in stored["scan_rows"]:
                f.write("\t".join(str(x) for x in r) + "\n")
        with open(OUT / "tables.tsv", "w") as f:
            f.write("machine\tdatabase\ttable\trows\tcell_bytes\thits\thash_found\n")
            for m in CTRL:
                for dbn, db in stored["machines"][m]["cell"].items():
                    for t, v in db["tables"].items():
                        f.write(f"{m}\t{dbn}\t{t}\t{v['rows']}\t{v['bytes']}\t{sum(v['hits'].values())}\t{len({k[0] for k in v['hash_hits']})}\n")
        with open(OUT / "creds.tsv", "w") as f:
            f.write("index\tshape\tkind\tvia\ttoken_id\tsecret_bytes\n")
            for c in CREDS:
                f.write(f"{c['idx']}\t{c['shape']}\t{c['kind']}\t{c['via']}\t{c['id']}\t{c['secret_len']}\n")
    except Exception as e:  # noqa: BLE001
        say(f"HARNESS {type(e).__name__}: {str(e)[:300]}")
        say(scrub(traceback.format_exc())[-1500:])
        json.dump(dict(mode=args.mode, harness_error=type(e).__name__, results=[(a, b, c) for a, b, c in RESULTS]), open(OUT / "summary.json", "w"), indent=1)
        return 2
    held = sum(1 for _, ok, _ in RESULTS if ok)
    say(f"transport retries: {dict(RETRIES)}")
    say(f"{'PASSED' if held == len(RESULTS) else 'FAILED'}: {held} of {len(RESULTS)} expectations held; took {time.time() - t0:.0f} s; uptime at end: {uptime()}")
    json.dump(dict(mode=args.mode, seed=SEED, credentials=len(CREDS), held=held, total=len(RESULTS), retries=dict(RETRIES),
                   results=[dict(id=a, ok=b, text=c) for a, b, c in RESULTS]), open(OUT / "summary.json", "w"), indent=1)
    return 0 if held == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
