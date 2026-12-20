#!/usr/bin/env python3
"""COR-201: an issued key is complete and shown once (live part on three Docker controllers).

Run by run.sh on the WSL host beside a fleet of 3 idle machines made by helpers/shared/fleet.sh. The expectations are in
expectations.md (written before the first run). Keys live in the memory of this process only: nothing prints or stores a key,
a secret part, a SHA-256 of one or a sealed value. The log has field names, lengths, counts and yes or no, and every line of it
goes through scrub(), which replaces any text derived from a key by ***.

    python3 check.py --out OUT_DIR --mode product|control      (control = the same check on the mutant build)
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import ssl
import http.client
import subprocess
import sys
import time
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[4]
SDK = os.environ.get("NCA_SDK_SRC", str(REPO / "sdk" / "python" / "src"))
sys.path.insert(0, SDK)
sys.path.insert(0, str(HERE.parent / "shared"))

import restore_lib as R  # noqa: E402  (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK from the environment)
from nabedra_container_apps import App, AuthenticationError, Cluster, ForbiddenError  # noqa: E402

SEED = 201
CTRL = ["m1", "m2", "m3"]
APP = "cor201-web"
IMAGE = f"{R.SUBNET}.29:5000/live/busybox:stable"
SCOPES = ["admin", "read", "infrastructure", "deploy"]
B64U = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
ROUTE = {"admin": "/v3/tokens", "read": "/v3/apps", "infrastructure": "/v3/machines", "deploy": f"/v3/apps/{APP}"}

OUT: Path
LOGF = None
SCRUB: set[str] = set()
RESULTS: list[tuple[str, bool, str]] = []


def endpoint(m: str) -> str:
    return f"https://{R.ip(m)}:7400"


# ---- logging that cannot carry a key ----------------------------------------------------------------------------------

def scrub(text: str) -> str:
    for piece in sorted(SCRUB, key=len, reverse=True):
        if piece in text:
            text = text.replace(piece, "***")
    return text


def say(msg: str) -> None:
    line = scrub(f"{time.strftime('%H:%M:%S')} {msg}")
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


# ---- the key, decoded in memory ----------------------------------------------------------------------------------------

def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


KEY_RE = re.compile(r"nca_v1\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")
HEX12 = re.compile(r"[0-9a-f]{12}")
UUID_L = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def decode_key(key: str, cluster_id: str | None) -> dict:
    """Everything E1b to E1d asks of one key, as booleans and counts, plus the secret bytes (memory only)."""
    parts = key.split(".")
    rec: dict = {"key": key, "parts3": len(parts) == 3}
    if len(parts) != 3:
        return rec
    prefix, meta_part, secret_part = parts
    rec["prefix"] = prefix == "nca_v1"
    rec["b64url_unpadded"] = all(re.fullmatch(r"[A-Za-z0-9_\-]+", p) for p in (meta_part, secret_part))
    meta = json.loads(unb64(meta_part))
    rec["meta_is_object"] = isinstance(meta, dict)
    names = list(meta)
    rec["meta_fields"] = names
    rec["meta_fields_exact"] = sorted(names) == sorted(["version", "cluster_id", "token_id", "ca_certificate"]) and len(names) == 4
    rec["meta_order_as_documented"] = names == ["version", "cluster_id", "token_id", "ca_certificate"]
    rec["version1"] = meta.get("version") == 1 and type(meta.get("version")) is int
    rec["cluster_ok"] = bool(UUID_L.fullmatch(str(meta.get("cluster_id")))) and (cluster_id is None or meta.get("cluster_id") == cluster_id)
    rec["token_id"] = meta.get("token_id")
    rec["token_id_ok"] = bool(HEX12.fullmatch(str(meta.get("token_id"))))
    ca = str(meta.get("ca_certificate"))
    rec["ca"] = ca
    rec["ca_pem_ok"] = ca.startswith("-----BEGIN CERTIFICATE-----") and ca.count("-----BEGIN") == 1 and "PRIVATE" not in ca
    try:
        ssl.PEM_cert_to_DER_cert(ca.strip())
        rec["ca_parses"] = True
    except Exception:  # noqa: BLE001
        rec["ca_parses"] = False
    secret = unb64(secret_part)
    rec["secret"] = secret
    rec["secret_part"] = secret_part
    rec["meta_part"] = meta_part
    rec["secret_len"] = len(secret)
    rec["secret_canonical"] = b64u(secret) == secret_part
    return rec


def register(rec: dict) -> None:
    """Everything derived from a key goes into the scrubber so that no log line can carry it."""
    s, h = rec["secret"], hashlib.sha256(rec["secret"]).digest()
    for piece in (rec["key"], rec["secret_part"], rec["meta_part"], s.hex(), h.hex(), h.hex().upper(), s.hex().upper(),
                  base64.b64encode(s).decode().rstrip("="), base64.b64encode(h).decode().rstrip("="), b64u(h)):
        if len(piece) >= 8:
            SCRUB.add(piece)


def forms_of(rec: dict) -> dict[str, str]:
    s, h = rec["secret"], hashlib.sha256(rec["secret"]).digest()
    return {
        "key": rec["key"], "secret_b64url": rec["secret_part"], "secret_b64": base64.b64encode(s).decode().rstrip("="),
        "secret_hex": s.hex(), "secret_hex_upper": s.hex().upper(),
        "hash_hex": h.hex(), "hash_hex_upper": h.hex().upper(),
        "hash_b64": base64.b64encode(h).decode().rstrip("="), "hash_b64url": b64u(h),
    }


def count_forms(blob: bytes | str, recs: list[dict], names: list[str] | None = None) -> dict[str, int]:
    """Occurrences, summed over the keys, of each text form (and, for bytes, of the raw secret and the raw hash)."""
    data = blob.encode() if isinstance(blob, str) else blob
    total: dict[str, int] = {}
    for rec in recs:
        for name, text in forms_of(rec).items():
            if names is None or name in names:
                total[name] = total.get(name, 0) + data.count(text.encode())
        if isinstance(blob, bytes):
            total["secret_raw"] = total.get("secret_raw", 0) + data.count(rec["secret"])
            total["hash_raw"] = total.get("hash_raw", 0) + data.count(hashlib.sha256(rec["secret"]).digest())
    return total


# ---- raw HTTPS client (own TLS context from the key's CA) ---------------------------------------------------------------

class Raw:
    def __init__(self, ca_pem: str):
        self.ctx = ssl.create_default_context(cadata=ca_pem)

    def call(self, host: str, key: str, method: str, path: str, body=None, headers=None, timeout: float = 30.0):
        conn = http.client.HTTPSConnection(host, 7400, context=self.ctx, timeout=timeout)
        try:
            h = {"Authorization": f"Bearer {key}", "X-NCA-API-Version": "3"}
            data = None
            if body is not None:
                data = json.dumps(body).encode()
                h["Content-Type"] = "application/json"
            h.update(headers or {})
            conn.request(method, path, body=data, headers=h)
            resp = conn.getresponse()
            return resp.status, resp.read()
        finally:
            conn.close()

    def pages(self, host: str, key: str, path: str, limit: int = 1000, cap: int = 50):
        """Every page of a list route: (statuses, [raw page texts], items)."""
        items, texts, statuses, token = [], [], [], None
        for _ in range(cap):
            q = f"{path}{'&' if '?' in path else '?'}limit={limit}" + (f"&page_token={token}" if token else "")
            st, raw = self.call(host, key, "GET", q)
            statuses.append(st)
            texts.append(raw)
            if st != 200:
                break
            body = json.loads(raw)
            items += body.get("items", [])
            token = body.get("next_page_token")
            if not token:
                break
        return statuses, texts, items


def error_code(raw: bytes) -> str | None:
    try:
        return json.loads(raw)["error"]["code"]
    except Exception:  # noqa: BLE001
        return None


# ---- state ---------------------------------------------------------------------------------------------------------------

S: dict = {"recs": [], "first": None, "cluster_id": None, "raw": None, "admin": None}


def admin_cluster(m: str) -> Cluster:
    return Cluster(endpoint(m), api_key=S["first"]["key"])


def machine_of_leader() -> tuple[str | None, str | None]:
    rc, st = R.nca("m1", "cluster", "status")
    if rc or not isinstance(st, dict):
        return None, None
    return st.get("leader_id"), st


def leader_machine(asking: str) -> str | None:
    rc, st = R.nca(asking, "cluster", "status")
    if rc or not isinstance(st, dict) or not st.get("leader_id"):
        return None
    lid = st["leader_id"]
    with admin_cluster(asking) as c:
        for mach in c.machines.list():
            if mach.id == lid:
                n = int(mach.address.rsplit(":", 1)[0].rsplit(".", 1)[1]) - 10
                return f"m{n}"
    return None


# ---- phases ---------------------------------------------------------------------------------------------------------------

def phase_init() -> None:
    say(f"uptime at start: {uptime()}")
    rc, out, err = R.mx("m1", "nca", "init", "--name", R.P, "--advertise", f"{R.ip('m1')}:7400")
    text = out.decode(errors="replace") + "\n" + err.decode(errors="replace")
    found = KEY_RE.findall(text)
    expect("E1a", rc == 0 and len(found) == 1, f"nca init exit {rc}; stdout {len(out)} bytes, stderr {len(err)} bytes; keys printed: {len(found)}")
    if not found:
        raise RuntimeError("nca init printed no key")
    key = found[0]
    del text, out, err
    rec = decode_key(key, None)
    register(rec)
    S["first"] = rec
    S["raw"] = Raw(rec["ca"])
    until(lambda: S["raw"].call(R.ip("m1"), key, "GET", "/v3/info")[0] == 200, 60, "GET /v3/info on m1")
    info = json.loads(S["raw"].call(R.ip("m1"), key, "GET", "/v3/info")[1])
    S["cluster_id"] = info["cluster_id"]
    rec2 = decode_key(key, S["cluster_id"])
    rec2.update(scope="admin", token_id_listed=rec2["token_id"], via="init")
    S["first"] = rec2
    expect("E1b", rec2["parts3"] and rec2["prefix"] and rec2["b64url_unpadded"],
           f"three parts, prefix nca_v1: {rec2['prefix']}, unpadded base64url: {rec2['b64url_unpadded']}")
    expect("E1c", rec2["meta_fields_exact"] and rec2["version1"] and rec2["cluster_ok"] and rec2["token_id_ok"] and rec2["ca_pem_ok"] and rec2["ca_parses"],
           f"metadata fields {rec2['meta_fields']} (exactly four: {rec2['meta_fields_exact']}; in the documented order: {rec2['meta_order_as_documented']}); "
           f"version 1: {rec2['version1']}; cluster_id equals GET /v3/info: {rec2['cluster_ok']}; token_id 12 hex: {rec2['token_id_ok']}; "
           f"ca_certificate one PEM certificate without PRIVATE: {rec2['ca_pem_ok']}, parses: {rec2['ca_parses']}")
    expect("E1d", rec2["secret_len"] >= 16 and rec2["secret_canonical"], f"secret is {rec2['secret_len']} bytes ({8 * rec2['secret_len']} bits); canonical base64url: {rec2['secret_canonical']}")


def phase_cluster() -> None:
    for m in ("m2", "m3"):
        rc, body, took = R.join(m, "m1", role="controller")
        say(f"join {m} as controller: exit {rc}, {took:.0f} s")
        if rc:
            raise RuntimeError(f"join of {m} failed (exit {rc})")
    api = R.Api(R.ip("m1"), S["first"]["key"])
    R.wait_until("3 active machines", lambda: R.machines_active(api, 3), 300, log=say)
    R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 240, log=say)
    st = api.get("/v3/cluster/status")
    say(f"cluster: voters {len(st['voter_ids'])}, machines {st['machine_count']}, quorum {st['quorum_available']}")
    codes = [S["raw"].call(R.ip(m), S["first"]["key"], "GET", "/v3/tokens")[0] for m in CTRL]
    expect("E1e", codes == [200, 200, 200], f"the key of nca init answers GET /v3/tokens on m1, m2, m3 with {codes}")
    with admin_cluster("m1") as c:
        dep = c.deploy(App(APP, image=IMAGE, scale=0, command=["sleep", "3600"], reserved_cpu=0.05, reserved_memory="32Mi"))
        say(f"deployed {APP} at scale 0: action {dep.action}")


def phase_issue(rng: random.Random) -> None:
    admins = {m: admin_cluster(m) for m in CTRL}
    plan = [(n, scope) for n in range(10) for scope in SCOPES]
    try:
        for n, scope in plan:
            issuer = rng.randrange(3)
            user = (issuer + 1 + rng.randrange(2)) % 3
            kw = {"scope": scope}
            if n % 2:
                kw["expires_in"] = "24h"
            if scope == "deploy":
                kw["workloads"] = [f"app/{APP}"]
            tok = admins[CTRL[issuer]].tokens.create(**kw)
            if tok.value is None:
                raise RuntimeError("tokens.create returned no value")
            rec = decode_key(tok.value, S["cluster_id"])
            register(rec)
            rec.update(scope=scope, n=n, id=tok.id, issuer=CTRL[issuer], user=CTRL[user], token_scope=tok.scope,
                       expiring=bool(n % 2), via="tokens.create")
            S["recs"].append(rec)
    finally:
        for c in admins.values():
            c.close()
    recs = S["recs"]
    say(f"issued {len(recs)} keys: " + ", ".join(f"{s} {sum(1 for r in recs if r['scope'] == s)}" for s in SCOPES)
        + "; issuers " + ", ".join(f"{m} {sum(1 for r in recs if r['issuer'] == m)}" for m in CTRL))
    expect("E2a", len(recs) == 40 and all(r["token_scope"] == r["scope"] for r in recs) and all(isinstance(r["id"], str) and r["id"] for r in recs),
           "40 keys returned by tokens.create with value set and the requested scope (10 admin, 10 read, 10 infrastructure, 10 deploy)")
    bad = [(r["scope"], r["n"]) for r in recs if not (r["parts3"] and r["prefix"] and r["b64url_unpadded"] and r["meta_fields_exact"] and r["version1"]
                                                    and r["cluster_ok"] and r["token_id_ok"] and r["ca_pem_ok"] and r["ca_parses"] and r["token_id"] == r["id"]
                                                    and r["secret_len"] >= 16 and r["secret_canonical"])]
    same_ca = len({r["ca"] for r in recs} | {S["first"]["ca"]}) == 1
    lens = sorted({r["secret_len"] for r in recs})
    expect("E2b", not bad and same_ca,
           f"40 of 40 keys: three parts, four metadata fields, version 1, cluster id, token_id equals Token.id, one PEM CA: failing {len(bad)}; "
           f"order as documented {sum(r['meta_order_as_documented'] for r in recs)} of 40; the same CA text in all 41 keys: {same_ca}; secret lengths {lens} bytes")
    allrecs = recs + [S["first"]]
    secrets = [r["secret"] for r in allrecs]
    ids = [r["token_id"] for r in allrecs]
    judged = [r["secret"] for r in recs if r["scope"] != "deploy"]
    prefix_max = 0
    for i in range(len(secrets)):
        for j in range(i + 1, len(secrets)):
            k = 0
            while k < min(len(secrets[i]), len(secrets[j])) and secrets[i][k] == secrets[j][k]:
                k += 1
            prefix_max = max(prefix_max, k)
    expect("E2c", len(set(judged)) == 30 and len(set(s for r in recs for s in [r["secret"]])) == 40 and len(set(secrets)) == 41 and len(set(ids)) == 41
           and min(len(s) for s in secrets) >= 16 and prefix_max < 8,
           f"distinct secrets: {len(set(judged))} of 30 (record), {len(set(r['secret'] for r in recs))} of 40, {len(set(secrets))} of 41 with the key of nca init; "
           f"distinct token ids {len(set(ids))} of 41; shortest secret {min(len(s) for s in secrets)} bytes; longest shared prefix of any two secrets {prefix_max} bytes")


def phase_scopes() -> None:
    rows = []
    allowed_ok = 0
    refused_calls = refused_ok = 0
    for rec in S["recs"]:
        row = {"scope": rec["scope"], "n": rec["n"], "allowed": None, "refused": []}
        c = Cluster(endpoint(rec["user"]), api_key=rec["key"])
        try:
            try:
                if rec["scope"] == "admin":
                    c.tokens.list()
                elif rec["scope"] == "read":
                    c.apps.list()
                elif rec["scope"] == "infrastructure":
                    c.machines.list()
                else:
                    c.apps.get(APP)
                row["allowed"] = "ok"
                allowed_ok += 1
            except Exception as e:  # noqa: BLE001
                row["allowed"] = type(e).__name__
            if rec["scope"] != "admin":
                for label, fn in (("tokens.list", lambda: c.tokens.list()), ("tokens.create(admin)", lambda: c.tokens.create(scope="admin"))):
                    refused_calls += 1
                    try:
                        fn()
                        row["refused"].append("no error")
                    except Exception as e:  # noqa: BLE001
                        row["refused"].append(type(e).__name__)
                        if type(e) is ForbiddenError:
                            refused_ok += 1
        finally:
            c.close()
        rows.append(row)
    S["scope_rows"] = rows
    per = {s: (sum(1 for r in rows if r["scope"] == s and r["allowed"] == "ok"), sum(1 for r in rows if r["scope"] == s)) for s in SCOPES}
    rper = {s: sum(1 for r in rows if r["scope"] == s and r["refused"] and all(x == "ForbiddenError" for x in r["refused"]) and len(r["refused"]) == 2) for s in SCOPES if s != "admin"}
    expect("E2d", allowed_ok == 40 and refused_ok == refused_calls == 60,
           f"own-scope call succeeds for {allowed_ok} of 40 keys ({', '.join(f'{s} {a} of {t}' for s, (a, t) in per.items())}); calls beyond the scope raise exactly ForbiddenError "
           f"{refused_ok} of {refused_calls} ({', '.join(f'{s} {v} of 10 keys with both' for s, v in rper.items())}); admin: no call is refused by scope, refusal half not applicable")


# ---- listings ---------------------------------------------------------------------------------------------------------------

LIST_FORMS = None


def item_audit(items: list[dict], recs: list[dict], tag: str) -> dict:
    by_id = {i.get("id"): i for i in items}
    res = {"count": len(items), "missing": 0, "scope_wrong": 0, "value_set": 0, "bootstrap_set": 0, "bad_names": set(), "field_sets": set(),
           "expiry_wrong": 0, "uses_missing": 0, "expiry_missing": 0, "expiry_for_none": 0, "extra": {}}
    known = {r.get("id") or r["token_id"] for r in recs}
    for it in items:
        if it.get("id") not in known:
            res["extra"][it.get("scope")] = res["extra"].get(it.get("scope"), 0) + 1
        res["field_sets"].add(tuple(sorted(it)))
        for name in it:
            if "hash" in name.lower() or "secret" in name.lower():
                res["bad_names"].add(name)
        if it.get("value") is not None:
            res["value_set"] += 1
        if it.get("bootstrap") is not None:
            res["bootstrap_set"] += 1
    for rec in recs:
        it = by_id.get(rec.get("id") or rec["token_id"])
        if it is None:
            res["missing"] += 1
            continue
        if it.get("scope") != rec["scope"]:
            res["scope_wrong"] += 1
        if "expires_at" not in it:
            res["expiry_missing"] += 1
        elif rec.get("expiring") and it["expires_at"] is None:
            res["expiry_wrong"] += 1  # a key issued with expires_in must show its expiry
        elif rec.get("via") == "tokens.create" and not rec.get("expiring") and it["expires_at"] is not None:
            res["expiry_for_none"] += 1  # reported only
        if "uses_left" not in it:
            res["uses_missing"] += 1
    return res


def listing_round(tag: str, machines: list[str]) -> None:
    allrecs = S["recs"] + [S["first"]]
    for rec in allrecs:
        rec.setdefault("id", rec["token_id"])
    totals = {"missing": 0, "scope_wrong": 0, "value_set": 0, "bootstrap_set": 0, "expiry_wrong": 0, "uses_missing": 0, "expiry_missing": 0, "expiry_for_none": 0}
    extras: dict = {}
    n_lists = 0
    bad_names: set = set()
    field_sets: set = set()
    forms_total: dict[str, int] = {}
    counts = []
    sdk_none = sdk_total = 0
    sdk_missing = 0
    cli_rc_bad = 0
    waited = {}
    for m in machines:
        key = S["first"]["key"]
        host = R.ip(m)
        # SDK objects
        def sdk_list():
            with Cluster(endpoint(m), api_key=key) as c:
                return c.tokens.list()
        t0 = time.monotonic()
        toks = until(lambda: (lambda lst: lst if len({t.id for t in lst} & {r["id"] for r in allrecs}) == len(allrecs) else None)(sdk_list()), 60, f"41 tokens listed on {m}")
        waited[m] = round(time.monotonic() - t0, 1)
        ids = {t.id for t in toks}
        sdk_missing += sum(1 for r in allrecs if r["id"] not in ids)
        for t in toks:
            sdk_total += 1
            if t.value is None and t.bootstrap is None:
                sdk_none += 1
        scope_ok = all(next(t for t in toks if t.id == r["id"]).scope == r["scope"] for r in allrecs if r["id"] in ids)
        if not scope_ok:
            totals["scope_wrong"] += 1
        counts.append(len(toks))
        n_lists += 1
        # raw answers of the same route
        statuses, texts, items = S["raw"].pages(host, key, "/v3/tokens")
        raw_text = b"".join(texts)
        res = item_audit(items, allrecs, tag)
        for k in totals:
            totals[k] += res[k]
        for k, v in res["extra"].items():
            extras[k] = max(extras.get(k, 0), v)
        bad_names |= res["bad_names"]
        field_sets |= res["field_sets"]
        for name, v in count_forms(raw_text, allrecs).items():
            forms_total[name] = forms_total.get(name, 0) + v
        counts.append(res["count"])
        n_lists += 1
        # nca token list --json on the controller (the Unix socket)
        rc, out, err = R.mx(m, "nca", "--json", "token", "list")
        if rc:
            cli_rc_bad += 1
        try:
            body = json.loads(out)
            citems = body["items"]
        except Exception:  # noqa: BLE001
            citems = []
            cli_rc_bad += 1
        cres = item_audit(citems, allrecs, tag)
        for k in totals:
            totals[k] += cres[k]
        bad_names |= cres["bad_names"]
        field_sets |= cres["field_sets"]
        for name, v in count_forms(out + err, allrecs).items():
            forms_total[name] = forms_total.get(name, 0) + v
        counts.append(cres["count"])
        n_lists += 1
        # the text form
        rc2, out2, err2 = R.mx(m, "nca", "token", "list")
        if rc2:
            cli_rc_bad += 1
        for name, v in count_forms(out2 + err2, allrecs).items():
            forms_total[name] = forms_total.get(name, 0) + v
        n_lists += 1
        say(f"{tag} {m}: SDK {len(toks)} tokens, raw {res['count']}, CLI json {cres['count']}, CLI text {len(out2.splitlines())} lines; waited {waited[m]} s")
    say(f"{tag}: field sets seen in raw and CLI items: " + " | ".join(",".join(fs) for fs in sorted(field_sets)))
    shown = {"expires_at", "uses_left"} <= set().union(*[set(fs) for fs in field_sets]) if field_sets else False
    zero_forms = sum(forms_total.values())
    say(f"{tag}: listed tokens besides the 41 (by scope, per listing): {extras or 'none'}; expiry shown for keys issued without expires_in: {totals['expiry_for_none']} item checks")
    expect(f"E3a-{tag}", all(c >= 41 for c in counts) and totals["missing"] == 0 and sdk_missing == 0 and totals["scope_wrong"] == 0 and totals["value_set"] == 0
           and totals["bootstrap_set"] == 0 and totals["expiry_wrong"] == 0 and totals["expiry_missing"] == 0 and totals["uses_missing"] == 0 and sdk_none == sdk_total and shown,
           f"{n_lists} listings on {len(machines)} controllers (SDK, raw API, nca token list --json, nca token list text): item counts {sorted(set(counts))} (at least the 41), "
           f"41 ids present in each (missing {totals['missing'] + sdk_missing}), scope as issued (wrong {totals['scope_wrong']}), value or bootstrap set: {totals['value_set'] + totals['bootstrap_set']} in raw and CLI items, "
           f"{sdk_total - sdk_none} of {sdk_total} SDK objects; expires_at and uses_left in the items: {shown}, expiry state wrong for {totals['expiry_wrong']} of {len(allrecs) * 2 * len(machines)} item checks; CLI exits not 0: {cli_rc_bad}")
    expect(f"E3b-{tag}", not bad_names and zero_forms == 0,
           f"no field named hash or secret (seen: {sorted(bad_names)}); occurrences of the key, the secret part, the secret as hex or base64 and its SHA-256 as hex or base64 in the 4 forms of listing on {len(machines)} controllers: {zero_forms} {dict((k, v) for k, v in forms_total.items() if v)}")


def other_reads(tag: str) -> None:
    allrecs = S["recs"] + [S["first"]]
    texts = []
    sts = []
    for m in CTRL:
        for path in ("/v3/cluster/status", "/v3/info"):
            st, raw = S["raw"].call(R.ip(m), S["first"]["key"], "GET", path)
            sts.append(st)
            texts.append(raw)
    st, ptexts, items = S["raw"].pages(R.ip("m1"), S["first"]["key"], "/v3/events")
    sts += st
    texts += ptexts
    rc, out, err = R.mx("m1", "nca", "cluster", "status")
    texts.append(out + err)
    rc, out, err = R.mx("m1", "nca", "--json", "events", "--limit", "1000")
    texts.append(out + err)
    total = count_forms(b"".join(texts), allrecs)
    n = sum(total.values())
    expect(f"E3c-{tag}", all(s == 200 for s in sts) and n == 0,
           f"cluster status, info (3 controllers), events ({len(items)} events in {len(ptexts)} pages), nca cluster status, nca events: statuses {sorted(set(sts))}, occurrences of any key form {n}")


# ---- state store -------------------------------------------------------------------------------------------------------------

def read_state(m: str) -> dict[str, bytes]:
    rc, out, _ = R.mx(m, "sh", "-c", "find /var/lib/nca -maxdepth 2 -type f -name 'state.db*' 2>/dev/null")
    files = {}
    for name in out.decode().split():
        rc, data, _ = R.mx(m, "cat", name)
        if rc == 0:
            files[name] = data
    return files


def state_round(tag: str, machines: list[str]) -> None:
    allrecs = S["recs"] + [S["first"]]
    for m in machines:
        files = read_state(m)
        names = sorted(Path(n).name for n in files)
        blob = b"".join(files.values())
        found = {rec["token_id"]: 0 for rec in allrecs}
        raw_hash_found = hex_hash_found = 0
        secret_hits = {"raw": 0, "b64url": 0, "b64": 0, "hex": 0, "key": 0}
        for rec in allrecs:
            s = rec["secret"]
            h = hashlib.sha256(s).digest()
            c_raw, c_hex = blob.count(h), blob.count(h.hex().encode()) + blob.count(h.hex().upper().encode())
            raw_hash_found += 1 if c_raw else 0
            hex_hash_found += 1 if c_hex else 0
            found[rec["token_id"]] = c_raw + c_hex
            secret_hits["raw"] += blob.count(s)
            secret_hits["b64url"] += blob.count(rec["secret_part"].encode())
            secret_hits["b64"] += blob.count(base64.b64encode(s).decode().rstrip("=").encode())
            secret_hits["hex"] += blob.count(s.hex().encode()) + blob.count(s.hex().upper().encode())
            secret_hits["key"] += blob.count(rec["key"].encode())
        any_hash = sum(1 for v in found.values() if v)
        # the token table of a copy
        table = {"rows": 0, "equal": 0, "secret_equal": 0, "scope_ok": 0, "active": 0, "type": None, "error": None, "columns": None}
        work = Path(R.WORK) / f"cor201-state-{tag}-{m}"
        try:
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(mode=0o700, parents=True)
            for n, data in files.items():
                p = work / Path(n).name
                p.write_bytes(data)
                p.chmod(0o600)
            con = sqlite3.connect(str(work / "state.db"))
            try:
                cur = con.execute("SELECT * FROM token")
                cols = [d[0] for d in cur.description]
                table["columns"] = cols
                rows = {r[cols.index("id")]: dict(zip(cols, r)) for r in cur.fetchall()}
                # where in the file the hash and the secret forms are: table by table (counts only)
                for (tname,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                    parts = []
                    for row in con.execute(f'SELECT * FROM "{tname}"'):
                        for v in row:
                            if isinstance(v, bytes):
                                parts.append(v)
                            elif v is not None:
                                parts.append(str(v).encode())
                    tb = b"\x00".join(parts)
                    h = sum(tb.count(hashlib.sha256(r["secret"]).digest()) + tb.count(hashlib.sha256(r["secret"]).hexdigest().encode()) for r in allrecs)
                    sc = sum(tb.count(r["secret"]) + tb.count(r["secret_part"].encode()) + tb.count(r["secret"].hex().encode())
                             + tb.count(base64.b64encode(r["secret"]).decode().rstrip("=").encode()) + tb.count(r["key"].encode()) for r in allrecs)
                    if h or sc:
                        table.setdefault("by_table", {})[tname] = (h, sc)
            finally:
                con.close()
            for rec in allrecs:
                row = rows.get(rec["token_id"])
                if not row:
                    continue
                table["rows"] += 1
                stored = row["hash"]
                table["type"] = type(stored).__name__
                h = hashlib.sha256(rec["secret"]).digest()
                if (stored == h) or (isinstance(stored, str) and stored.lower() == h.hex()):
                    table["equal"] += 1
                if stored == rec["secret"] or (isinstance(stored, str) and stored == rec["secret"].hex()):
                    table["secret_equal"] += 1
                if row.get("scope") == rec["scope"]:
                    table["scope_ok"] += 1
                if row.get("state") == "active":
                    table["active"] += 1
        except Exception as e:  # noqa: BLE001
            table["error"] = type(e).__name__
        finally:
            shutil.rmtree(work, ignore_errors=True)
        say(f"{tag} {m}: files {names} ({len(blob)} bytes); token table columns {table['columns']}; tables holding a SHA-256 or a secret form (name: hash hits, secret hits): {table.get('by_table', 'none')}")
        expect(f"E4a-{tag}-{m}", table["error"] is None and table["rows"] == 41 and table["equal"] == 41 and table["secret_equal"] == 0 and table["scope_ok"] == 41 and table["active"] == 41,
               f"{m}: token table has {table['rows']} of 41 rows, stored hash equals SHA-256 of the secret for {table['equal']} (column type {table['type']}), equals the secret for {table['secret_equal']}, "
               f"scope as issued {table['scope_ok']}, state active {table['active']}; sqlite error: {table['error']}")
        expect(f"E4b-{tag}-{m}", any_hash == 41 and sum(secret_hits.values()) == 0,
               f"{m}: SHA-256 found in the state files for {any_hash} of 41 keys (raw bytes {raw_hash_found}, hex {hex_hash_found}); the secret found {secret_hits['raw']} times raw, {secret_hits['b64url']} base64url, "
               f"{secret_hits['b64']} base64, {secret_hits['hex']} hex, the whole key {secret_hits['key']}")


# ---- the altered key -----------------------------------------------------------------------------------------------------------

def alter(rec: dict, variant: str, rng: random.Random) -> dict:
    sp = rec["secret_part"]
    if variant == "A":
        new = sp[:-1] + B64U[B64U.index(sp[-1]) ^ 32]
    elif variant == "B":
        new = sp[:-1] + B64U[B64U.index(sp[-1]) ^ 1]
    else:
        pos = rng.randrange(len(sp) - 1)
        new = sp[:pos] + rng.choice([c for c in B64U if c != sp[pos]]) + sp[pos + 1:]
    key = f"nca_v1.{rec['meta_part']}.{new}"
    SCRUB.add(key)
    SCRUB.add(new)
    try:
        same = unb64(new) == rec["secret"]
    except Exception:  # noqa: BLE001
        same = None
    return {"key": key, "same_bytes": same, "changed_pos": None}


def altered_round(rng: random.Random) -> None:
    recs = S["recs"]
    res = {v: {"401": 0, "unauth": 0, "200": 0, "other": 0, "echo": 0, "same_bytes": 0, "n": 0, "dep": [0, 0]} for v in "ABC"}
    genuine_ok = 0
    sdk = {"auth_error": 0, "ok": 0, "other": 0}
    for rec in recs:
        m = CTRL[rng.randrange(3)]
        st, _ = S["raw"].call(R.ip(m), rec["key"], "GET", ROUTE[rec["scope"]])
        genuine_ok += st == 200
        for v in "ABC":
            alt = alter(rec, v, rng)
            r = res[v]
            r["n"] += 1
            r["same_bytes"] += 1 if alt["same_bytes"] else 0
            st, raw = S["raw"].call(R.ip(m), alt["key"], "GET", ROUTE[rec["scope"]])
            code = error_code(raw)
            if st == 401:
                r["401"] += 1
                r["unauth"] += code == "unauthenticated"
                if rec["scope"] == "deploy":
                    r["dep"][0] += 1
            elif st == 200:
                r["200"] += 1
            else:
                r["other"] += 1
            if rec["scope"] == "deploy":
                r["dep"][1] += 1
            if alt["key"].encode() in raw or rec["secret_part"].encode() in raw:
                r["echo"] += 1
            if v == "A":
                c = Cluster(endpoint(m), api_key=alt["key"])
                try:
                    try:
                        if rec["scope"] == "admin":
                            c.tokens.list()
                        elif rec["scope"] == "read":
                            c.apps.list()
                        elif rec["scope"] == "infrastructure":
                            c.machines.list()
                        else:
                            c.apps.get(APP)
                        sdk["ok"] += 1
                    except AuthenticationError:
                        sdk["auth_error"] += 1
                    except Exception:  # noqa: BLE001
                        sdk["other"] += 1
                finally:
                    c.close()
    judged = [r for r in recs if r["scope"] != "deploy"]
    a, b, c_ = res["A"], res["B"], res["C"]
    say(f"genuine keys answered 200 on the same routes just before: {genuine_ok} of 40")
    for v, label in (("A", "last character, data bit changed"), ("B", "last character, padding bit only"), ("C", "a random other character")):
        r = res[v]
        say(f"variant {v} ({label}): {r['n']} keys; decoded bytes equal the original (lenient decoder) for {r['same_bytes']}; status 401 {r['401']} (code unauthenticated {r['unauth']}), 200 {r['200']}, other {r['other']}; "
            f"key echoed in the answer {r['echo']}; deploy keys refused {r['dep'][0]} of {r['dep'][1]}")
    expect("E5-genuine", genuine_ok == 40, f"the same request with the genuine key answers 200 for {genuine_ok} of 40 keys")
    expect("E5-A", a["401"] == 40 and a["unauth"] == 40 and a["same_bytes"] == 0 and a["echo"] == 0,
           f"variant A (last character with a changed data bit; bytes differ for {40 - a['same_bytes']} of 40): refused 401 unauthenticated {a['unauth']} of 40 ({sum(1 for r in judged)} judged keys: "
           f"{a['unauth'] - a['dep'][0]} of 30, deploy {a['dep'][0]} of 10), accepted {a['200']}")
    expect("E5-A-sdk", sdk["auth_error"] == 40, f"variant A through the SDK: AuthenticationError {sdk['auth_error']} of 40, call succeeded {sdk['ok']}, another outcome {sdk['other']}")
    expect("E5-B", b["401"] == 40 and b["unauth"] == 40 and b["echo"] == 0,
           f"variant B (last character, padding bits only; a lenient decoder gives the same bytes for {b['same_bytes']} of 40): refused 401 unauthenticated {b['unauth']} of 40, accepted {b['200']}, other {b['other']}")
    expect("E5-C", c_["401"] == 40 and c_["unauth"] == 40 and c_["same_bytes"] == 0 and c_["echo"] == 0,
           f"variant C (one random character other than the last; bytes differ for {40 - c_['same_bytes']} of 40): refused 401 unauthenticated {c_['unauth']} of 40, accepted {c_['200']}")


def genuine_after() -> None:
    ok = 0
    for rec in S["recs"]:
        st, _ = S["raw"].call(R.ip(CTRL[(CTRL.index(rec["user"]) + 1) % 3]), rec["key"], "GET", ROUTE[rec["scope"]])
        ok += st == 200
    expect("E5-genuine-after", ok == 40, f"after the leader was killed and restarted, the genuine keys answer 200 for {ok} of 40 (on another controller than in the scope test)")


# ---- failover -----------------------------------------------------------------------------------------------------------------

def failover() -> None:
    old = leader_machine("m1") or leader_machine("m2")
    if not old:
        raise RuntimeError("no leader found")
    say(f"leader before: {old}; uptime {uptime()}")
    rc, out, _ = R.mx(old, "systemctl", "show", "nca", "-p", "Restart", "--value")
    say(f"unit Restart={out.decode().strip()!r}")
    t0 = time.monotonic()
    R.mx(old, "systemctl", "kill", "-s", "KILL", "nca")
    R.mx(old, "systemctl", "stop", "nca")
    survivors = [m for m in CTRL if m != old]

    def new_leader():
        for m in survivors:
            lm = leader_machine(m)
            if lm and lm != old:
                return lm
        return None
    nl = until(new_leader, 120, "a new leader", every=1.0)
    elected = time.monotonic() - t0
    say(f"new leader {nl} {elected:.1f} s after the kill; uptime {uptime()}")
    S["failover"] = {"old": old, "new": nl, "seconds": round(elected, 1)}
    listing_round("killed", survivors)
    t1 = time.monotonic()
    R.mx(old, "systemctl", "start", "nca")
    until(lambda: R.nca(old, "cluster", "status")[0] == 0, 120, f"nca status on {old}", every=2)
    api = R.Api(R.ip(survivors[0]), S["first"]["key"])
    R.wait_until("3 active machines", lambda: R.machines_active(api, 3), 180, log=say)
    R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 180, log=say)
    say(f"{old} back and all 3 active {time.monotonic() - t1:.1f} s after the start; leader now {leader_machine(survivors[0])}; uptime {uptime()}")
    listing_round("restarted", CTRL)


def replay_observation() -> None:
    """Beside the record: the idempotent retry of an issuing request (24 hours, the same caller, the same Idempotency-Key)."""
    raw = S["raw"]
    host = R.ip("m1")
    key = S["first"]["key"]
    idem = "cor201-" + base64.b16encode(os.urandom(8)).decode().lower()
    body = {"scope": "read", "expires_in": None}
    st1, a = raw.call(host, key, "POST", "/v3/tokens", body, {"Idempotency-Key": idem})
    j1 = json.loads(a)
    if j1.get("value"):
        SCRUB.add(j1["value"])
        SCRUB.update(p for p in j1["value"].split(".")[1:] if len(p) >= 8)
    st2, b = raw.call(host, key, "POST", "/v3/tokens", body, {"Idempotency-Key": idem})
    j2 = json.loads(b)
    if j2.get("value"):
        SCRUB.add(j2["value"])
    same = bool(j1.get("value")) and j1.get("value") == j2.get("value")
    say(f"replay (beside the record): first answer {st1} value set {bool(j1.get('value'))}; the same request again with the same Idempotency-Key {st2}, value set {bool(j2.get('value'))}, "
        f"equal to the first {same}, same token id {j1.get('id') == j2.get('id')}")
    S["replay"] = {"first": st1, "second": st2, "value_again": bool(j2.get("value")), "equal": same}
    tid = j1.get("id")
    if tid:
        raw.call(host, key, "POST", f"/v3/tokens/{tid}:confirm", {})
        st3, c = raw.call(host, key, "GET", f"/v3/tokens/{tid}")
        say(f"GET /v3/tokens/<id> of that token: status {st3}, answer carries the value: {bool(j1.get('value')) and j1['value'].encode() in c}")
        raw.call(host, key, "DELETE", f"/v3/tokens/{tid}")


# ---- main -----------------------------------------------------------------------------------------------------------------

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
    say(f"COR-201 mode {args.mode}; seed {SEED}; prefix {R.P}; subnet {R.SUBNET}; python {sys.version.split()[0]}; openssl {ssl.OPENSSL_VERSION}")
    try:
        phase_init()
        phase_cluster()
        phase_issue(rng)
        phase_scopes()
        listing_round("before", CTRL)
        other_reads("before")
        state_round("before", CTRL)
        altered_round(rng)
        failover()
        other_reads("after")
        state_round("after", CTRL)
        genuine_after()
        try:
            replay_observation()
        except Exception as e:  # noqa: BLE001 - an observation beside the record
            say(f"replay observation not made: {type(e).__name__}")
        with open(OUT / "keys.tsv", "w") as f:
            f.write("scope\tn\ttoken_id\tissuer\tuser\tsecret_len\tmeta_fields\tallowed\trefused\n")
            rows = {(r["scope"], r["n"]): r for r in S["scope_rows"]}
            for rec in S["recs"]:
                row = rows[(rec["scope"], rec["n"])]
                f.write(f"{rec['scope']}\t{rec['n']}\t{rec['token_id']}\t{rec['issuer']}\t{rec['user']}\t{rec['secret_len']}\t{','.join(rec['meta_fields'])}\t{row['allowed']}\t{','.join(row['refused']) or '-'}\n")
        (OUT / "summary.json").write_text(json.dumps({"seed": SEED, "failover": S.get("failover"), "replay": S.get("replay"),
                                                      "results": [{"id": i, "ok": ok, "text": scrub(t)} for i, ok, t in RESULTS]}, indent=1))
    except BaseException as e:  # noqa: BLE001
        say(f"HARNESS FAULT {type(e).__name__}: {str(e)[:300]}")
        say(scrub(traceback.format_exc())[-1500:])
        return 3
    finally:
        say(f"uptime at end: {uptime()}")
    failed = [i for i, ok, _ in RESULTS if not ok]
    say(f"{'PASSED' if not failed else 'FAILED'}: {len(RESULTS) - len(failed)} of {len(RESULTS)} expectations held" + (f"; failed: {', '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
