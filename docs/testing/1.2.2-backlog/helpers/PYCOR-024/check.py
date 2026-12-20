#!/usr/bin/env python3
"""PYCOR-024: one URL and one nca_v1 key are enough to connect. The expectations are in expectations.md.

    python3 check.py --out DIR [--sdk SDK_SRC] [--home DIR] [--skip-live]

--sdk       the SDK under test (default: sdk/python/src of this clone). Only the children use it; this process uses the
            product SDK to issue the `read` key.
--home DIR  confirmation run of the negative control: only the live part, children get `HOME=DIR` and nothing else.
--skip-live only the scripted part (it needs no cluster).

The scripted part (child_scripted.py, audit hook installed before the SDK import) needs two throwaway test endpoints
(helpers/shared/endpoint.py). The live part (child_live.py, started with `env -i`) needs the cluster of
~/nca123/bin/live (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE in the environment). No key, secret part or metadata of
the cluster is printed or written: keys travel to a child on its standard input, and the children print only counts,
class names and yes/no. The 20 malformed keys are made up (seed 24) and written as recipes.
"""
import argparse
import base64
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))

SEED = 24
CID = "7a24c0de-2400-4a24-9b24-0024c0de7a24"
TID = "24c0ffee0024"
PY = "/usr/bin/python3"

RESULTS = []
LOG = []


def say(text):
    print(text, flush=True)
    LOG.append(text)


def expect(name, ok, detail):
    RESULTS.append((name, bool(ok)))
    say(f"{time.strftime('%H:%M:%S')} {'PASS' if ok else 'FAIL'} {name}: {detail}")


def b64u(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def sanitize(text):
    return text.replace(str(ROOT), "<clone>").replace(os.path.expanduser("~"), "~")


# -- the made-up keys ---------------------------------------------------------------------------------------------
def make_cases(ca_pem):
    rng = random.Random(SEED)
    first_line = ca_pem.strip().splitlines()[1][:40]
    base = {"version": 1, "cluster_id": CID, "token_id": TID, "ca_certificate": ca_pem}

    def new(cid, desc, *, meta=None, meta_raw=None, meta_part=None, secret=None, secret_part=None, prefix="nca_v1",
            extra=None, no_secret=False, kind="text", value=None, forbid_extra=()):
        case = {"id": cid, "desc": desc, "kind": kind}
        if kind != "text":
            case["value"] = value
            case["forbidden"] = list(forbid_extra)
            case["recipe"] = f"api_key={desc}"
            return case
        m = dict(base if meta is None else meta)
        meta_text = meta_raw.decode("utf-8") if meta_raw is not None else json.dumps(m, separators=(",", ":"))
        mp = meta_part if meta_part is not None else b64u(meta_text.encode("utf-8"))
        sec = secret if secret is not None else rng.randbytes(32)
        sp = secret_part if secret_part is not None else b64u(sec)
        pieces = [prefix, mp] if no_secret else [prefix, mp, sp]
        if extra:
            pieces.append(extra)
        text = ".".join(pieces)
        forbidden = [text, mp, meta_text, sp, sec.hex(), first_line if "ca_certificate" in m and m["ca_certificate"] else ""]
        for field in ("cluster_id", "token_id"):
            if isinstance(m.get(field), str) and len(m[field]) >= 8:
                forbidden.append(m[field])
        shown = json.dumps(m, separators=(",", ":")).replace(json.dumps(ca_pem)[1:-1], "<test CA PEM>") if meta_raw is None else repr(meta_text)
        case["value"] = text
        case["forbidden"] = sorted({f for f in forbidden if f})
        case["recipe"] = f"prefix={prefix} meta={shown} secret_part={'(absent)' if no_secret else ('%d chars' % len(sp))}" + (f" extra_part={len(extra)} chars" if extra else "")
        return case

    def with_meta(**over):
        m = dict(base)
        for k, v in over.items():
            if v is DROP:
                m.pop(k, None)
            else:
                m[k] = v
        return m

    DROP = object()
    junk = base64.b64encode(rng.randbytes(100)).decode("ascii")
    pem_junk = "-----BEGIN CERTIFICATE-----\n" + "\n".join(junk[i:i + 64] for i in range(0, len(junk), 64)) + "\n-----END CERTIFICATE-----\n"
    secret0 = rng.randbytes(32)
    good_sp = b64u(secret0)
    cases = [
        new("M01", "two parts, secret part missing", no_secret=True),
        new("M02", "four parts, an extra part", extra=b64u(rng.randbytes(8))),
        new("M03", "prefix nca_v0", prefix="nca_v0"),
        new("M04", "prefix nca_v2", prefix="nca_v2"),
        new("M05", "metadata part is not base64url", meta_part="eyJ2ZXJzaW9uIjoxfQ!!***"),
        new("M06", "secret part is not base64url", secret=secret0, secret_part=good_sp[:20] + "*" + good_sp[21:]),
        new("M07", "metadata is not JSON", meta_raw=b"this is not json: 24c0ffee0024"),
        new("M08", "metadata is a JSON array", meta_raw=json.dumps(["cluster", "token"]).encode()),
        new("M09", "version 2", meta=with_meta(version=2)),
        new("M10", "cluster_id missing", meta=with_meta(cluster_id=DROP)),
        new("M11", "cluster_id empty", meta=with_meta(cluster_id="")),
        new("M12", "token_id missing", meta=with_meta(token_id=DROP)),
        new("M13", "token_id empty", meta=with_meta(token_id="")),
        new("M14", "ca_certificate missing", meta=with_meta(ca_certificate=DROP)),
        new("M15", "ca_certificate empty", meta=with_meta(ca_certificate="")),
        new("M16", "ca_certificate is PEM-framed text that is not a certificate", meta=with_meta(ca_certificate=pem_junk)),
        new("M17", "ca_certificate is base64 of 64 random bytes", meta=with_meta(ca_certificate=base64.b64encode(rng.randbytes(64)).decode("ascii"))),
        new("M18", "secret part empty", secret_part=""),
        new("M19", "api_key is None", kind="none", value=None),
        new("M20", "api_key is the int 12345", kind="int", value="12345", forbid_extra=["12345"]),
    ]
    extras = [
        new("X01", "version is the string 1", meta=with_meta(version="1")),
        new("X02", "version is true", meta=with_meta(version=True)),
        None,  # X03 below: needs the text of a valid key
        None,  # X04 below
        None,  # X05 below
        None,  # X06 below
    ]
    valid_pem = new("V1", "valid, CA as PEM")
    valid_der = new("V2", "valid, CA as padded base64 DER", meta=with_meta(ca_certificate=base64.b64encode(__import__("ssl").PEM_cert_to_DER_cert(ca_pem)).decode("ascii")))
    valid_nopad = new("V3", "valid, CA as unpadded base64 DER", meta=with_meta(ca_certificate=base64.b64encode(__import__("ssl").PEM_cert_to_DER_cert(ca_pem)).decode("ascii").rstrip("=")))
    x03 = new("X03", "api_key is the valid key as bytes", kind="bytes", value=valid_pem["value"], forbid_extra=valid_pem["forbidden"])
    x04 = {"id": "X04", "desc": "api_key is the empty string", "kind": "text", "value": "", "forbidden": [], "recipe": "api_key=''"}
    x05 = {"id": "X05", "desc": "one part: nca_v1", "kind": "text", "value": "nca_v1", "forbidden": [], "recipe": "api_key='nca_v1'"}
    x06v = valid_pem["value"] + "\u00e9"
    x06 = {"id": "X06", "desc": "valid key with a non-ASCII character appended", "kind": "text", "value": x06v,
           "forbidden": valid_pem["forbidden"], "recipe": "valid key (V1) + U+00E9"}
    extras[2], extras[3], extras[4], extras[5] = x03, x04, x05, x06
    return cases, extras, [valid_pem, valid_der, valid_nopad]


# -- children ---------------------------------------------------------------------------------------------------
def run_child(script, doc, sdk, *, env_args=(), secret_markers=()):
    cmd = ["/usr/bin/env", "-i", *env_args, PY, str(HERE / script), sdk]
    p = subprocess.run(cmd, input=json.dumps(doc), capture_output=True, text=True, timeout=240)
    err = p.stderr
    for m in secret_markers:
        if m:
            err = err.replace(m, "<key>")
    try:
        return p.returncode, json.loads(p.stdout), err[-400:]
    except ValueError:
        return p.returncode, None, err[-600:]


# -- scripted part ----------------------------------------------------------------------------------------------
def scripted_part(sdk, out):
    import endpoint as ep_mod

    ep1 = ep_mod.Endpoint(names=["pycor024-one.example"])
    ep2 = ep_mod.Endpoint(names=["pycor024-two.example"])
    with ep1, ep2:
        cases, extras, valid = make_cases(ep1.ca_pem)
        ep1.on("GET", "/v3/cluster/status", ep_mod.error(401, "unauthenticated", "invalid or expired credential"))
        doc = {
            "url": ep1.url,
            "cases": cases + extras,
            "valid": valid,
            "good": {"url": ep1.url, "key": ep1.api_key},
            "cross": [
                {"id": "key-of-CA-1-on-endpoint-2", "url": ep2.url, "key": ep1.api_key},
                {"id": "key-of-CA-2-on-endpoint-1", "url": ep1.url, "key": ep2.api_key},
            ],
        }
        rc, res, err = run_child("child_scripted.py", doc, sdk, secret_markers=[ep1.api_key, ep2.api_key])
        # the parent may look at the endpoint logs while the endpoints are still up
        ep1_requests = [(r.method, r.path, r.header("Authorization")) for r in ep1.log]
        ep2_requests = [(r.method, r.path, r.header("Authorization")) for r in ep2.log]
        bearer = f"Bearer {ep1.api_key}"
        ep1_equal = sum(1 for _, _, a in ep1_requests if a == bearer)
        ep1_paths = sorted({p for _, p, _ in ep1_requests})
        failed1, failed2 = ep1.failed_connections, ep2.failed_connections
    say(f"scripted child exit {rc}")
    if res is None:
        expect("S0 the scripted child ran", False, f"no JSON; stderr tail: {err}")
        return
    (out / "scripted.json").write_text(sanitize(json.dumps(res, indent=1)), encoding="utf-8")
    with open(out / "cases.tsv", "w", encoding="utf-8") as f:
        f.write("id\tdescription\trecipe\n")
        for c in cases + extras + valid:
            f.write(f"{c['id']}\t{c['desc']}\t{c.get('recipe', '')}\n")
    say(f"python {res['python']}; SDK import in the child: {res['import']['judged_by_name']} judged events, other names {sorted(res['import']['other_names'])[:6]}...; SDK dir {res['sdk_file_dir']}")
    rows = {r["id"]: r for r in res["refusals"]}

    def block(ids, name, label):
        bad_class = [i for i in ids if not rows[i].get("exact_class")]
        bad_events = [i for i in ids if rows[i]["window"]["judged"] != 0]
        total_events = sum(rows[i]["window"]["judged"] for i in ids)
        classes = sorted({str(rows[i].get("raised")) for i in ids})
        expect(f"S1{label}", not bad_class and not bad_events,
               f"{len(ids) - len(bad_class)} of {len(ids)} raise exactly ValidationError (classes {classes}); socket.* and open events in the windows: {total_events}; wrong class {bad_class}; with events {bad_events}")
        bad_leak = [i for i in ids if rows[i].get("leak_total", 1) != 0]
        total_f = sum(rows[i].get("forbidden_count", 0) for i in ids)
        expect(f"S2{label}", not bad_leak, f"0 leaks in str, repr, args, __dict__, traceback, SDK frame locals and __context__ for {len(ids) - len(bad_leak)} of {len(ids)} cases ({total_f} forbidden strings looked for); leaking cases {bad_leak}")

    block([c["id"] for c in cases], "", "")
    block([c["id"] for c in extras], "", "x")
    say("messages (made-up keys only): " + "; ".join(f"{i}: {rows[i].get('message')!r}" for i in rows))

    v = {r["id"]: r for r in res["valid"]}
    expect("S3", all(v[i]["accepted"] and v[i]["window"]["judged"] == 0 for i in ("V1", "V2")),
           f"PEM accepted {v['V1']['accepted']} with {v['V1']['window']['judged']} events; padded DER accepted {v['V2']['accepted']} with {v['V2']['window']['judged']} events")
    expect("S3x", v["V3"]["accepted"] and v["V3"]["window"]["judged"] == 0, f"unpadded DER accepted {v['V3']['accepted']} (raised {v['V3']['raised']}) with {v['V3']['window']['judged']} events")

    g = res["good"]
    connects = [e for e in g["call_judged_events"] if e[0] == "socket.connect"]
    expect("S4", len(connects) >= 1 and g["call"]["judged"] >= 1 and res["import"]["judged_by_name"].get("open", 0) >= 1 and res["canary"]["open_events"] == 1,
           f"the first call of a good key: {g['call']['judged']} socket.*/open events {g['call']['judged_by_name']}, socket.connect {len(connects)} to {sorted({e[1] for e in connects})}; SDK import {res['import']['judged_by_name'].get('open', 0)} open events; canary open() counted {res['canary']['open_events']}")
    expect("S5", g["construct"]["judged"] == 0 and g["call_raised"] == "AuthenticationError",
           f"construction of the good key: {g['construct']['judged']} events; its first call raised {g['call_raised']} (endpoint answered 401)")
    expect("S6", len(ep1_requests) >= 2 and ep1_equal == len(ep1_requests),
           f"{ep1_equal} of {len(ep1_requests)} requests of endpoint 1 carry Authorization == 'Bearer <the whole key>' (paths {ep1_paths})")
    cross = {c["id"]: c for c in res["cross"]}
    expect("S7", all(c["exact_transport"] for c in cross.values()) and not ep2_requests,
           f"foreign CA: {[(k, c['raised']) for k, c in cross.items()]}; requests that reached endpoint 2: {len(ep2_requests)}; handshakes refused by the client: endpoint 1 {failed1}, endpoint 2 {failed2}; endpoint 1 saw no request with another key ({ep1_equal} of {len(ep1_requests)} equal)")


# -- live part --------------------------------------------------------------------------------------------------
def live_part(sdk, out, home):
    import live

    admin = live.api_key()
    status = live.cli("m1", "cluster", "status")
    cluster_id = status["id"]
    leader = "m" + str(int(status["leader_id"]))
    controllers = [leader] + [m for m in ("m1", "m2", "m4") if m != leader]
    say(f"live cluster {len(status['voter_ids'])} voters, leader {leader}, controllers {controllers}; load {os.getloadavg()}")
    for m in controllers:
        assert live.cli(m, "cluster", "status")["id"] == cluster_id

    sys.path.insert(0, str(ROOT / "sdk" / "python" / "src"))
    import nabedra_container_apps as product

    with product.Cluster(f"https://{live.ip_of('m1')}:7400", api_key=admin) as admin_cluster:
        read_key = admin_cluster.tokens.create(scope="read").value
    keys = {"admin": admin, "read": read_key}
    markers = [admin, read_key] + [k.split(".")[2] for k in keys.values()] + [k.split(".")[1] for k in keys.values()]
    env_args = [f"HOME={home}"] if home else []

    runs = []
    for index, m in enumerate(controllers):
        ip = live.ip_of(m)
        for scope, key in keys.items():
            doc = {"url": f"https://{ip}:7400", "key": key, "host": ip, "port": 7400,
                   "check_default_ctx": scope == "admin", "alter": scope == "admin",
                   "api_key_none": index == 0 and scope == "admin"}
            rc, res, err = run_child("child_live.py", doc, sdk, env_args=env_args, secret_markers=markers)
            runs.append((m, ip, scope, rc, res, err))
    clean_runs = []
    for m, ip, scope, rc, res, err in runs:
        if res is not None:
            clean_runs.append({"controller": m, "role": "leader" if m == leader else "follower", "scope": scope, "exit": rc, **res})
        else:
            clean_runs.append({"controller": m, "scope": scope, "exit": rc, "no_json": True, "stderr_tail": err})
    (out / "live.json").write_text(sanitize(json.dumps(clean_runs, indent=1)), encoding="utf-8")
    with open(out / "events.tsv", "w", encoding="utf-8") as f:
        f.write("controller\tscope\twindow\tevent\tdetail\n")
        for r in clean_runs:
            for wname in ("build", "call"):
                for ev in (r.get(wname) or {}).get("events", []):
                    f.write(sanitize(f"{r['controller']}\t{r['scope']}\t{wname}\t{ev[0]}\t{ev[1]}\n"))
    for r in clean_runs:
        say(sanitize(f"  {r['controller']} {r['scope']}: exit {r['exit']}, env_len {r.get('env_len')}, build {r.get('build', {}).get('ok')}/{r.get('build', {}).get('raised')}, call {r.get('call', {}).get('ok')}/{r.get('call', {}).get('raised')}, connects {r.get('connects')}, opened {len(r.get('opened', []))}, non-module opens {r.get('non_module_opens')}" + (f" stderr: {r.get('stderr_tail')}" if r.get("no_json") else "")))

    if home:
        ok = [r for r in clean_runs if r.get("call", {}).get("id") == cluster_id]
        expect("H1 the children had HOME and nothing else", all(r.get("env_names") == ["HOME"] for r in clean_runs), f"env names {[r.get('env_names') for r in clean_runs][:2]}...")
        expect("H2 with a CA file under HOME the mutant connects", len(ok) == 6, f"status().id equals the cluster id for {len(ok)} of 6 children")
        return

    expect("L1 the child ran with an empty environment", all(r.get("initial_environ_bytes") == 0 and r.get("env_len") == 0 and r.get("env_names") == [] for r in clean_runs) and len(clean_runs) == 6 and all(r["exit"] == 0 for r in clean_runs),
           f"{sum(1 for r in clean_runs if r.get('initial_environ_bytes') == 0)} of 6 children were given an environment block of 0 bytes (/proc/self/environ); the interpreter added {sorted({n for r in clean_runs for n in r.get('added_by_interpreter', [])})} itself, removed before the SDK import; len(os.environ) at the SDK's use {sorted({r.get('env_len') for r in clean_runs})}, names {sorted({n for r in clean_runs for n in r.get('env_names', [])})}; exit codes {[r['exit'] for r in clean_runs]}; python {sorted({r.get('python') for r in clean_runs})}")
    good = [r for r in clean_runs if r.get("call", {}).get("ok") and r["call"]["id"] == cluster_id]
    expect("L2 status() returns the id printed by `nca cluster status --json`", len(good) == 6,
           f"{len(good)} of 6 (3 controllers x admin and read): status().id equals the CLI's id {cluster_id}; failures {[(r['controller'], r['scope'], r.get('build', {}).get('raised'), r.get('call', {}).get('raised')) for r in clean_runs if r not in good]}")
    pattern = re.compile(r"\.config|\.pem|\.crt|ca-certificates|openssl")
    l3 = []
    for r in clean_runs:
        ip = live.ip_of(r["controller"])
        only_one = r.get("connects") == [f"('{ip}', 7400)"]
        bad_open = [o for o in r.get("non_module_opens", [])] + [o for o in r.get("opened", []) if pattern.search(o)]
        l3.append((r["controller"], r["scope"], only_one, bad_open))
    expect("L3 no file opened but modules, one address connected", len(l3) == 6 and all(o and not b for _, _, o, b in l3),
           f"{sum(1 for _, _, o, b in l3 if o and not b)} of 6; opened per child {[len(r.get('opened', [])) for r in clean_runs]} (module files only); connects {sorted({c for r in clean_runs for c in r.get('connects', [])})}")
    admin_runs = [r for r in clean_runs if r["scope"] == "admin"]
    ctx = [r.get("default_ctx") for r in admin_runs]
    openssl = {}
    for m in controllers:
        p = subprocess.run(["openssl", "s_client", "-connect", f"{live.ip_of(m)}:7400"], input="", capture_output=True, text=True, timeout=30)
        lines = [ln.strip() for ln in (p.stdout + p.stderr).splitlines() if "Verify return code" in ln]
        openssl[m] = lines[-1] if lines else "no verify line"
    expect("L4 the cluster CA is in no system store", len(admin_runs) == 3 and all(c == "SSLCertVerificationError" for c in ctx) and all("return code: 0 " not in v for v in openssl.values()),
           f"ssl.create_default_context() handshake: {ctx} (verify codes {[r.get('default_ctx_code') for r in admin_runs]}); openssl s_client default store: {openssl}")
    alt = [r.get("altered") or {} for r in admin_runs]
    expect("L5 (beyond the record) an altered key is refused by the server at the first call", len(alt) == 3 and all(a.get("build_events") == 0 and a.get("call_raised") == "AuthenticationError" and a.get("error_text_clean") for a in alt),
           f"{[(a.get('build_events'), a.get('call_raised'), a.get('error_text_clean')) for a in alt]} (events at construction, class at the first call, error text free of the key)")
    nones = [r.get("none") or {} for r in admin_runs if r.get("none")]
    expect("L6 (beyond the record) api_key=None is a ValidationError with no event", len(nones) == 1 and nones[0].get("raised") == "ValidationError" and nones[0].get("events") == 0, f"{nones}")


def sha_tree(src):
    h = hashlib.sha256()
    root = Path(src) / "nabedra_container_apps"
    for p in sorted(root.rglob("*.py")):
        h.update(str(p.relative_to(root)).encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--sdk", default=str(ROOT / "sdk" / "python" / "src"))
    ap.add_argument("--home")
    ap.add_argument("--skip-live", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    sdk = os.path.realpath(args.sdk)
    say(f"PYCOR-024 check; sdk {sanitize(sdk)} sha256 {sha_tree(sdk)}; uptime {Path('/proc/loadavg').read_text().strip()}; seed {SEED}")
    if not args.home:
        scripted_part(sdk, out)
    if not args.skip_live:
        live_part(sdk, out, args.home)
    failed = [n for n, ok in RESULTS if not ok]
    say(f"{'FAILED' if failed else 'PASSED'}: {len(RESULTS) - len(failed)} of {len(RESULTS)} expectations held; failed {failed}; load {Path('/proc/loadavg').read_text().strip()}")
    (out / "summary.json").write_text(json.dumps({"results": RESULTS, "failed": failed}, indent=1), encoding="utf-8")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
