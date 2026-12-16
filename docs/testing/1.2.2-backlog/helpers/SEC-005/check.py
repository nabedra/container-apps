#!/usr/bin/env python3
"""SEC-005: workers receive no cluster signing or decryption authority.

    check.py PHASE [PHASE ...]      phases: keys proxy controllers worker3 lost5 views secret restart review clean   (all = in order)

The cluster must be up (up.sh). Keys, tokens and captures stay in the private store (mode 0700, outside the clone) until the phase
`clean`. Nothing printed or written under OUT holds a key, a token or a secret value: only names, lengths, counts and key ids
(SHA-256 of a public key). Set LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE as for `live`; OUT defaults to ./out.
"""

import base64
import binascii
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lib import *  # noqa: E402,F401,F403
import lib  # noqa: E402

OUT = os.environ.get("SEC005_OUT", os.path.join(HERE, "out"))
os.makedirs(OUT, exist_ok=True)
RESULTS = {}
_log = None
CTRL = ["m1", "m2", "m4"]
WORKERS = ["m3", "m5"]
GW = live.SUBNET + ".1"
M1_IP = live.ip_of("m1")
STATE = os.path.join(lib.STORE, "state.json")
SECRET_VALUE_NAME = "s5secret"
WORKER_LABEL = "s5=worker"


def log(*a):
    s = " ".join(str(x) for x in a)
    print(s, flush=True)
    if _log:
        _log.write(s + "\n")
        _log.flush()


def result(name, ok, detail=""):
    RESULTS[name] = {"ok": bool(ok), "detail": detail}
    log(f"{'HOLDS' if ok else 'FAILS'}: {name}" + (f" -- {detail}" if detail else ""))


def info(name, detail):
    RESULTS[name] = {"ok": None, "detail": detail}
    log(f"INFO: {name} -- {detail}")


def save(tag):
    p = os.path.join(OUT, f"{tag}.json")
    with open(p, "w") as f:
        json.dump(RESULTS, f, indent=1, default=str)


def state():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def set_state(**kw):
    s = state()
    s.update(kw)
    lib.store()
    fd = os.open(STATE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(s, f)


def dump(name, obj):
    with open(os.path.join(OUT, name), "w") as f:
        json.dump(obj, f, indent=1, sort_keys=True, default=lambda o: sorted(o) if isinstance(o, set) else str(o))


# ---------------------------------------------------------------- needles

def cluster_needles(S):
    """The synthetic signer and decrypt key sentinels: the cluster CA key, the worker CA key and the vault key, in every form."""
    n = {}
    n.update(key_needles(S.get("ca_key"), "cluster-ca-key"))
    n.update(key_needles(S.get("worker_ca_key"), "worker-ca-key"))
    text = S.get("data_key").encode()
    n.update(secret_needles(base64.b64decode(text), "vault-key"))
    n.update(secret_needles(text, "vault-key.text"))
    return n


def worker_needles(S, machine):
    pem = S.get(f"worker_key_{machine}")
    return key_needles(pem, f"workerkey-{machine}") if pem else {}


CLUSTER_GROUPS = ["cluster-ca-key", "worker-ca-key", "vault-key"]


def all_needles(S, with_workers=True):
    n = cluster_needles(S)
    if with_workers:
        for m in WORKERS:
            n.update(worker_needles(S, m))
    if S.get("secret_value"):
        n.update(secret_needles(S.get("secret_value"), "secretvalue"))
    return n


# ---------------------------------------------------------------- http capture

def http_body(raw):
    head, _, body = raw.partition(b"\r\n\r\n")
    if b"chunked" in head.lower():
        out, rest = b"", body
        while rest:
            size, _, rest = rest.partition(b"\r\n")
            n = int(size.split(b";")[0], 16)
            if n == 0:
                break
            out += rest[:n]
            rest = rest[n + 2:]
        return head, out
    return head, body


def shape(v, depth=0):
    if isinstance(v, dict):
        return {k: shape(x, depth + 1) for k, x in sorted(v.items())}
    if isinstance(v, list):
        return f"list({len(v)})" + (f" of {shape(v[0], depth + 1)}" if v and not isinstance(v[0], (dict, list)) else "")
    if isinstance(v, str):
        m = re.match(r"-----BEGIN ([A-Z ]+)-----", v)
        if m:
            return f"pem:{m.group(1)}({len(v)} chars)"
        return f"str({len(v)})"
    return type(v).__name__ if not isinstance(v, (int, float)) or isinstance(v, bool) else "number"


def leaves(obj):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from leaves(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from leaves(v)
    elif isinstance(obj, str):
        yield obj


def leaf_blobs(obj):
    """Each string leaf of a JSON value as bytes, and the bytes it decodes to when it is base64 (standard or URL-safe)."""
    for s in leaves(obj):
        b = s.encode()
        yield b
        for dec in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                d = dec(s + "=" * (-len(s) % 4))
            except (binascii.Error, ValueError):
                continue
            if d:
                yield d


def scan_answer(raw_messages, json_objs, needles):
    """{needle name: count} over the raw bytes of messages and over every string leaf (plain and base64-decoded) of the JSON."""
    found = {}
    for raw in raw_messages:
        for k, c in scan_bytes(raw, needles).items():
            found[k] = found.get(k, 0) + c
    for obj in json_objs:
        for b in leaf_blobs(obj):
            for k, c in scan_bytes(b, needles).items():
                found[k] = found.get(k, 0) + c
    return found


def captures(src_ip=None):
    d = os.path.join(lib.STORE, "cap")
    out = []
    if not os.path.isdir(d):
        return out
    for n in sorted(os.listdir(d)):
        rec = json.load(open(os.path.join(d, n)))
        if src_ip is None or rec["src"] == src_ip:
            out.append(rec)
    return out


def join_exchange(rec):
    """(request raw, response raw, request json, response json or None, status line) of the first join message of a capture."""
    for m in rec["messages"]:
        if " /v3/join " in m["request_line"]:
            req, resp = base64.b64decode(m["request"]), base64.b64decode(m["response"])
            _, rb = http_body(req)
            _, sb = http_body(resp)
            try:
                sj = json.loads(sb)
            except ValueError:
                sj = None
            return req, resp, json.loads(rb), sj, m["status_line"], m.get("delivered")
    return None


# ---------------------------------------------------------------- cluster helpers

def machines():
    rc, js, err = nca_json("m1", "machines")
    return js["items"] if js else []


def voters():
    rc, js, err = nca_json("m1", "cluster status")
    return js or {}


def wait_for(desc, pred, timeout=180, every=3):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            last = pred()
            if last:
                return last
        except Exception as e:
            last = e
        time.sleep(every)
    raise TimeoutError(f"{desc}: {last}")


def invite(role, labels=()):
    args = f"machine invite --role {role} --expires-in 4h"
    for l in labels:
        args += f" --label {l}"
    rc, js, err = nca_json("m1", args)
    assert rc == 0 and js and js.get("value"), (role, rc, err[:200])
    return js["value"]


def token_parts(tok):
    j = json.loads(base64.urlsafe_b64decode(tok[len("ncaj_"):] + "=" * (-len(tok) % 4)))
    return j


def nca_join(machine, token, peer=None, timeout=420):
    peer = peer or f"{GW}:7400"
    rc, out, err = dx(machine, f"nca join --peer {peer} --token-stdin --advertise {live.ip_of(machine)}:7400",
                      input=(token + "\n").encode(), timeout=timeout)
    return rc, out.decode(errors="replace").strip()[:200], err.decode(errors="replace").strip()[:300]


def machine_list_norm():
    """The machines the cluster lists, without times: id, state, role and what identifies them."""
    keep = ("id", "role", "state", "address", "labels", "architecture", "daemon_version", "ingress", "zone")
    return sorted(({k: m.get(k) for k in keep} for m in machines()), key=lambda m: str(m.get("id")))


# ================================================================ keys

def phase_keys():
    S = Secrets()
    for key, name in (("ca.key", "ca_key"), ("worker_ca.key", "worker_ca_key")):
        raw = identity_row("m1", key)
        assert raw and raw.startswith(b"-----BEGIN"), key
        S.put(name, raw.decode())
    dk = identity_row("m1", "data_key")
    assert dk and len(base64.b64decode(dk)) == 32
    S.put("data_key", dk.decode())
    ca = identity_row("m1", "ca.pem")
    S.put("ca_pem", ca.decode())
    wca = identity_row("m1", "worker_ca.pem")
    S.put("worker_ca_pem", wca.decode())
    for n, v in (("ca.pem", ca), ("ca.key.pem", S.get("ca_key").encode())):
        fd = os.open(os.path.join(lib.STORE, n), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.write(fd, v)
        os.close(fd)
    nd = cluster_needles(S)
    groups = {}
    for k in nd:
        groups.setdefault(group_of(k), 0)
        groups[group_of(k)] += 1
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    cak = serialization.load_pem_private_key(S.get("ca_key").encode(), None)
    wak = serialization.load_pem_private_key(S.get("worker_ca_key").encode(), None)
    info("key provenance (read from the storage of controller m1, kept in memory and in the private store)",
         f"cluster CA key: PEM, {len(S.get('ca_key'))} chars, {type(cak).__name__} {getattr(getattr(cak, 'curve', None), 'name', '')}; "
         f"worker CA key: PEM, {len(S.get('worker_ca_key'))} chars, {type(wak).__name__}; vault key: 32 bytes stored as "
         f"{len(S.get('data_key'))} chars of base64 in local.db identity row data_key; "
         f"key ids (SHA-256 of the public key) cluster CA {public_key_id(S.get('ca_key'))[:16]}, worker CA {public_key_id(S.get('worker_ca_key'))[:16]}")
    from cryptography import x509

    def spki(pub):
        return pub.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    cac = x509.load_pem_x509_certificate(S.get("ca_pem").encode())
    wac = x509.load_pem_x509_certificate(S.get("worker_ca_pem").encode())
    result("the two CA key sentinels are the signing keys of the cluster's own CA certificates",
           spki(cak.public_key()) == spki(cac.public_key()) and spki(wak.public_key()) == spki(wac.public_key()),
           f"cluster CA certificate {cac.subject.rfc4514_string()} matches the first key; worker CA certificate {wac.subject.rfc4514_string()} matches the second")
    result("the search has needles for the three sentinels in many forms",
           set(groups) == {"cluster-ca-key", "worker-ca-key", "vault-key"} and len(nd) >= 100,
           f"{len(nd)} needles: " + ", ".join(f"{g} {c}" for g, c in sorted(groups.items())))
    forms = sorted({k.split("/", 1)[1] for k in nd})
    info("forms searched", f"{len(forms)} forms: " + ", ".join(forms))
    # the pre-join state of the two workers
    for w in WORKERS:
        keys = identity_keys(w)
        info(f"{w} before its join", f"local.db identity rows: {keys or 'none'}")
    save("keys")


# ================================================================ proxy

def phase_proxy():
    S = Secrets()
    ready = os.path.join(lib.STORE, "proxy.ready")
    if os.path.exists(ready):
        os.unlink(ready)
    old = state().get("proxy_pid")
    if old:
        try:
            os.kill(old, 15)
            time.sleep(1)
        except OSError:
            pass
    out = open(os.path.join(lib.STORE, "proxy.out"), "ab")
    p = subprocess.Popen([sys.executable, os.path.join(HERE, "proxy.py"), lib.STORE, GW, M1_IP], stdout=out, stderr=out,
                         start_new_session=True)
    wait_for("recording point", lambda: os.path.exists(ready), 30, 0.5)
    set_state(proxy_pid=p.pid)
    log(f"recording point on {GW}:7400, relaying to {M1_IP}:7400 (pid {p.pid})")


# ================================================================ scans

def scan_machine(machine, stage, S, memory=True):
    needles = all_needles(S)
    h, hm = Hits(), Hits()
    t0 = time.time()
    scan_files(machine, needles, h, machine)
    scan_journal(machine, needles, h, machine)
    mem = None
    if memory:
        mem = scan_memory(machine, needles, hm, machine)
    s = {"stage": stage, "machine": machine, "load": load_avg(), "seconds": round(time.time() - t0, 1),
         "needles": len(needles), "ordinary": h.summary(), "memory": hm.summary() if memory else None}
    dump(f"scan-{stage}-{machine}.json", s)
    return h, hm


def total_groups(h, groups):
    return {g: h.count(g) for g in groups}


def is_worker(m):
    return m in WORKERS


def report_scan(machine, stage, h, hm, S):
    wk = f"workerkey-{machine}"
    others = [f"workerkey-{w}" for w in WORKERS if w != machine]
    cl = total_groups(h, CLUSTER_GROUPS)
    clm = total_groups(hm, CLUSTER_GROUPS) if hm else {}
    nfiles = sum(s["items"] for k, s in h.sources.items() if ":files:" in k)
    nbytes = sum(s["bytes"] for k, s in h.sources.items() if ":files:" in k)
    jb = sum(s["bytes"] for k, s in h.sources.items() if k.endswith(":journal"))
    dumpb = sum(s["bytes"] for k, s in h.sources.items() if k.endswith(":sqlite-dump"))
    ndb = sum(s["items"] for k, s in h.sources.items() if k.endswith(":sqlite-dump"))
    scope = (f"{nfiles} files {nbytes} bytes under /var/lib/nca, /etc/nca, /run/nca; {ndb} sqlite databases dumped ({dumpb} bytes); "
             f"journal {jb} bytes")
    if is_worker(machine):
        result(f"{stage}: worker {machine} holds none of the three sentinels in files, sqlite dumps or journal",
               all(v == 0 for v in cl.values()), f"{scope}; matches {cl}")
        if hm:
            info(f"{stage}: worker {machine} daemon memory (extra, reported apart)",
                 f"{hm.sources.get(machine + ':memory', {}).get('bytes', 0)} bytes read; matches {clm}")
            result(f"{stage}: worker {machine} daemon memory holds none of the three sentinels (extra)",
                   all(v == 0 for v in clm.values()), f"matches {clm}")
        own = h.count(wk, [k for k in h.sources if ":files:" in k])
        own_mem = hm.count(wk) if hm else None
        result(f"{stage}: the search sees what a worker does hold: its own private key in {machine}'s local.db",
               own >= 1, f"files {own}" + (f", daemon memory {own_mem}" if hm else ""))
        cross = {o: h.count(o) + (hm.count(o) if hm else 0) for o in others}
        result(f"{stage}: {machine} holds no other worker's private key", all(v == 0 for v in cross.values()), str(cross))
    else:
        dbhit = h.count("vault-key", [k for k in h.sources if ":files:" in k or k.endswith(":sqlite-dump")])
        result(f"{stage}: positive control, controller {machine}: the search finds the sentinels in its storage",
               all(h.count(g, [k for k in h.sources if ":files:" in k]) >= 1 for g in CLUSTER_GROUPS),
               f"files {total_groups_in(h, CLUSTER_GROUPS, ':files:')}; sqlite dumps {total_groups_in(h, CLUSTER_GROUPS, ':sqlite-dump')}; "
               f"journal {total_groups_in(h, CLUSTER_GROUPS, ':journal')}")
        if hm:
            info(f"{stage}: controller {machine} daemon memory (extra)", f"matches {clm}")
        wkeys = {o: h.count(o) + (hm.count(o) if hm else 0) for o in [f"workerkey-{w}" for w in WORKERS]}
        result(f"{stage}: controller {machine} holds no worker private key (files, dumps, journal, memory)",
               all(v == 0 for v in wkeys.values()), str(wkeys))


def total_groups_in(h, groups, token):
    return {g: h.count(g, [k for k in h.sources if token in k]) for g in groups}


# ================================================================ controllers

def analyze_join(rec, role, S, machine):
    """The checks of one captured enrolment exchange (the machine's whole decrypted answer)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    ex = join_exchange(rec)
    req, resp, rj, sj, status, delivered = ex
    nd = all_needles(S)
    found = scan_answer([req, resp], [rj, sj] if sj else [rj], nd)
    groups = {}
    for k, c in found.items():
        groups[group_of(k)] = groups.get(group_of(k), 0) + c
    top = sorted(sj) if sj else None
    out = {"machine": machine, "machine_id": sj["machine"] if sj else None, "role": role, "status": status, "delivered": delivered, "request_bytes": len(req),
           "response_bytes": len(resp), "request_shape": shape(rj), "response_shape": shape(sj) if sj else None,
           "matches_by_group": groups, "response_fields": top}
    if sj:
        cert = x509.load_pem_x509_certificate(sj["cert_pem"].encode())
        issuer = x509.load_pem_x509_certificate((sj["ca_pem"] if role == "controller" else sj["worker_ca_pem"]).encode())
        cert.verify_directly_issued_by(issuer)
        ou = [a.value for a in cert.subject.get_attributes_for_oid(x509.oid.NameOID.ORGANIZATIONAL_UNIT_NAME)]
        spki = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        csr = x509.load_pem_x509_csr(rj["csr_pem"].encode())
        csr_spki = csr.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        out["cert"] = {"issuer": "cluster CA" if role == "controller" else "worker CA", "subject_ou": ou,
                       "key_id": hashlib.sha256(spki).hexdigest(), "san": [str(x) for x in cert.extensions.get_extension_for_class(
                           x509.SubjectAlternativeName).value]}
        out["csr"] = {"signature_valid": csr.is_signature_valid, "key_id": hashlib.sha256(csr_spki).hexdigest()}
        out["has_control_plane_block"] = "control_plane" in sj
        if "control_plane" in sj:
            out["control_plane_shape"] = shape(sj["control_plane"])
    return out


def phase_controllers():
    S = Secrets()
    sources = [f"{m}:files:/var/lib/nca" for m in CTRL]
    for m in ("m2", "m4"):
        tok = invite("controller")
        S.put(f"token_{m}", tok)
        before = len(captures(live.ip_of(m)))
        t0 = time.time()
        rc, out, err = nca_join(m, tok)
        result(f"controller {m} joins with a controller token through the recording point", rc == 0, f"exit {rc}, {time.time() - t0:.1f} s, {out}" + (f" stderr {err}" if rc else ""))
        caps = captures(live.ip_of(m))
        assert len(caps) > before, "nothing captured"
        a = analyze_join(caps[-1], "controller", S, m)
        dump(f"transcript-{m}.json", a)
        cp = a.get("control_plane_shape")
        result(f"controller {m}: its enrolment answer carries the control-plane block (what a controller receives, by contrast)",
               a.get("has_control_plane_block") is True, f"control_plane: {cp}")
        g = a["matches_by_group"]
        result(f"controller {m}: the same search finds all three sentinels in its enrolment answer (positive control of the search)",
               all(g.get(x, 0) >= 1 for x in CLUSTER_GROUPS), f"matches {g}")
        info(f"controller {m}: certificate", json.dumps(a["cert"]))
        sj = join_exchange(caps[-1])[3]
        cp = sj.get("control_plane") or {}
        same = identity_row(m, "ca.key") == cp.get("ca_key_pem", "").encode() and identity_row(m, "worker_ca.key") == cp.get("worker_ca_key_pem", "").encode() \
            and identity_row(m, "data_key") == cp.get("data_key", "").encode() and identity_row(m, "cert.pem").decode() == sj["cert_pem"]
        result(f"controller {m}: what the recording point saw is what the joiner kept: its stored CA keys, vault key and certificate equal the recorded answer's",
               same, "compared in memory, not printed")
    wait_for("three active controllers and three voters", lambda: len([x for x in machines() if x.get("state") == "active"]) >= 3 and len(voters().get("voter_ids", [])) == 3, 240)
    vs = voters()
    ms = machines()
    result("the three controllers are admitted and form the expected quorum", len(vs.get("voter_ids", [])) == 3,
           f"voter_ids {vs.get('voter_ids')}, leader {vs.get('leader_id')}, machines " + json.dumps([{k: m.get(k) for k in ('id', 'role', 'state')} for m in ms]))
    save("controllers")


# ================================================================ workers

WORKER_ANSWER_FIELDS = ["block", "ca_pem", "cert_pem", "cluster_id", "machine", "seeds", "voters", "worker_ca_pem"]


def sql_state(sql):
    rc, out, err = dxs("m1", f"sqlite3 -readonly {DATA}/state.db \"{sql}\"")
    return out.strip()


def cluster_rows():
    """What the committed state says about machines: id, install id, state, joined, token id, block, and each recipient key id
    with its control-plane flag. Hashed in the report; compared before and after the retries."""
    return {"machine": sql_state("select id, install_id, state, joined, token, block from machine order by id"),
            "identity": sql_state("select machine, recipient_key, control_plane from machine_identity order by machine")}


def short_hash(s):
    return hashlib.sha256(s.encode()).hexdigest()[:12]


def invite_full(role, labels=()):
    args = f"machine invite --role {role} --expires-in 4h"
    for l in labels:
        args += f" --label {l}"
    rc, js, err = nca_json("m1", args)
    assert rc == 0 and js and js.get("value"), (role, rc, err[:200])
    return js["value"], js.get("id")


def provenance(machine, a, S):
    """Where the worker's key came from: read from the machine's own local.db after the join, compared with the key the request
    asked to certify, the key of the issued certificate and the recipient key the cluster committed."""
    from cryptography import x509
    key = identity_row(machine, "key.pem")
    assert key and key.startswith(b"-----BEGIN"), "no machine key on " + machine
    S.put(f"worker_key_{machine}", key.decode())
    kid = public_key_id(key)
    cert = x509.load_pem_x509_certificate(identity_row(machine, "cert.pem"))
    from cryptography.hazmat.primitives import serialization
    cid = hashlib.sha256(cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
    mid = identity_row(machine, "machine_id").decode()
    rec = sql_state(f"select recipient_key, control_plane from machine_identity where machine='{mid}'")
    rk, _, cp = rec.partition("|")
    result(f"{machine}: the request is a certificate request signed by a key whose private half is in {machine}'s own local.db, and the issued certificate is for that key",
           a["csr"]["signature_valid"] and a["csr"]["key_id"] == kid == cid == a["cert"]["key_id"],
           f"CSR signature valid {a['csr']['signature_valid']}; key id (SHA-256 of the public key) in the CSR {a['csr']['key_id'][:16]}, "
           f"in {machine}'s key.pem {kid[:16]}, in the certificate {cid[:16]}")
    result(f"{machine}: the cluster committed that key id as the machine's recipient key, with control_plane 0",
           rk == kid and cp == "0", f"state.db machine_identity: recipient_key {rk[:16]} control_plane {cp}")
    return kid


def phase_worker3():
    S = Secrets()
    tok, tid = invite_full("worker", [WORKER_LABEL])
    S.put("token_m3", tok)
    before = machine_list_norm()
    t0 = time.time()
    rc, out, err = nca_join("m3", tok)
    result("worker m3 joins with a worker token through the recording point", rc == 0, f"exit {rc}, {time.time() - t0:.1f} s, {out}" + (f" stderr {err}" if rc else ""))
    caps = captures(live.ip_of("m3"))
    assert caps, "nothing captured"
    a = analyze_join(caps[-1], "worker", S, "m3")
    ex = join_exchange(caps[-1])
    resp_raw = ex[1]
    dump("transcript-m3.json", a)
    result("m3: the whole decrypted enrolment answer holds only public trust material: no control_plane block and exactly the fields "
           + ", ".join(WORKER_ANSWER_FIELDS), a["response_fields"] == WORKER_ANSWER_FIELDS and not a["has_control_plane_block"],
           f"fields {a['response_fields']}; shape {json.dumps(a['response_shape'])}")
    pk = len(re.findall(rb"PRIVATE KEY", resp_raw))
    result("m3: no private-key PEM header anywhere in the answer", pk == 0, f"{pk} occurrences of 'PRIVATE KEY' in {len(resp_raw)} bytes (a controller's answer has {len(re.findall(rb'PRIVATE KEY', join_exchange(captures(live.ip_of('m2'))[-1])[1]))})")
    g = a["matches_by_group"]
    result("m3: zero matches of the three sentinels in the request and the answer (raw bytes and every string leaf, plain and base64-decoded)",
           all(g.get(x, 0) == 0 for x in CLUSTER_GROUPS), f"matches {g or 'none'}; request {a['request_bytes']} bytes, answer {a['response_bytes']} bytes")
    result("m3: the certificate comes from the worker CA and carries no control-plane unit",
           a["cert"]["issuer"] == "worker CA" and "nca control plane" not in a["cert"]["subject_ou"], json.dumps(a["cert"]))
    wait_for("m3 active", lambda: any(m.get("id") == a_machine(a) and m.get("state") == "active" for m in machines()), 180)
    ms = {m["id"]: m for m in machines()}
    me = ms[a_machine(a)]
    result("m3 is listed as a worker and is not a voter", me.get("role") == "worker" and a_machine(a) not in voters().get("voter_ids", []),
           f"role {me.get('role')}, state {me.get('state')}, labels {me.get('labels')}; voters {voters().get('voter_ids')}")
    sj = join_exchange(caps[-1])[3]
    kept = {"cert.pem": sj["cert_pem"], "ca.pem": sj["ca_pem"], "worker_ca.pem": sj["worker_ca_pem"], "machine_id": sj["machine"], "block": sj["block"]}
    same = {k: identity_row("m3", k) == v.encode() for k, v in kept.items()}
    result("m3: what the recording point saw is what the joiner kept: its stored certificate, both CA certificates, machine id and block equal the recorded answer's; it stored no other key",
           all(same.values()) and not (set(identity_keys("m3")) & {"ca.key", "worker_ca.key", "data_key"}),
           f"equal {same}; identity rows on m3: {identity_keys('m3')}")
    provenance("m3", a, S)
    set_state(m3_machine=a_machine(a))
    h, hm = scan_machine("m3", "after-join", S)
    report_scan("m3", "after the join", h, hm, S)
    save("worker3")


def a_machine(a):
    return a["machine_id"]


def new_csr_pem(like_pem):
    """A certificate request in the style of the joiner's, signed by a fresh key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    like = x509.load_pem_x509_csr(like_pem.encode())
    key = ec.generate_private_key(ec.SECP256R1())
    csr = x509.CertificateSigningRequestBuilder().subject_name(like.subject).sign(key, hashes.SHA256())
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def raw_join(bearer, body):
    st, h, b = https("m1", "POST", "/v3/join", bearer=bearer, body=json.dumps(body))
    try:
        js = json.loads(b)
    except ValueError:
        js = None
    return st, js, b


def err_text(js):
    if not js:
        return ""
    e = js.get("error", js)
    return f"{e.get('code')}: {e.get('message')}" if isinstance(e, dict) else str(e)


def phase_lost5():
    S = Secrets()
    ip5 = live.ip_of("m5")
    ctrl_ips = [live.ip_of(m) for m in CTRL]
    tok, tid = invite_full("worker", [WORKER_LABEL])
    ctok, ctid = invite_full("controller")
    S.put("token_m5", tok)
    bearer, cbearer = token_parts(tok)["bearer"], token_parts(ctok)["bearer"]
    pre = machine_list_norm()
    # the only path to the cluster from m5 is the recording point: refuse the controllers' own port from m5 while it joins
    for ip in ctrl_ips:
        dxs("m5", f"iptables -I OUTPUT 1 -d {ip} -p tcp --dport 7400 -j REJECT --reject-with tcp-reset")
    arm = os.path.join(lib.STORE, f"arm-cut-{ip5}")
    open(arm, "w").close()
    p = subprocess.Popen(["docker", "exec", "-i", ctr("m5"), "bash", "-c", f"nca join --peer {GW}:7400 --token-stdin --advertise {ip5}:7400"],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p.stdin.write((tok + "\n").encode())
    p.stdin.close()
    t_cut = time.time()
    wait_for("the answer cut", lambda: os.path.exists(os.path.join(lib.STORE, f"cut-done-{ip5}")), 90, 0.3)
    cap = wait_for("the cut exchange saved", lambda: next((c for c in captures(ip5) if c["cut"]), None), 20, 0.3)
    req1, resp1, rj, sj1, status1, delivered1 = join_exchange(cap)
    result("lost reply: the controller committed the join (status 200, the whole answer read) and the joiner was not given a byte of it",
           " 200 " in status1 and delivered1 is False, f"status line '{status1}', {len(resp1)} bytes read by the recording point, delivered {delivered1}")
    log(f"join process still running after the cut: {p.poll() is None}")
    # the window: registered, not joined. Snapshot, then the retries that must change nothing.
    time.sleep(2)
    snap_before = {"list": machine_list_norm(), "rows": cluster_rows()}
    mach1 = sj1["machine"]
    info("window", f"machines listed {[(m['id'], m['state'], m['role']) for m in snap_before['list']]}; machine rows hash {short_hash(snap_before['rows']['machine'])}, "
         f"identity rows hash {short_hash(snap_before['rows']['identity'])}; install id {rj['install_id'][:8]}")
    base = dict(rj)
    attacks = {}
    st, js, _ = raw_join(bearer, dict(base, expected_role="controller"))
    attacks["A worker token, same install id and key, asks for the controller role"] = (st, err_text(js), st == 403)
    st, js, _ = raw_join(bearer, dict(base, csr_pem=new_csr_pem(rj["csr_pem"])))
    attacks["B worker token, same install id, another key"] = (st, err_text(js), st == 409)
    st, js, _ = raw_join(bearer, dict(base, csr_pem=new_csr_pem(rj["csr_pem"]), expected_role="controller"))
    attacks["C worker token, same install id, another key and the controller role"] = (st, err_text(js), st in (403, 409))
    st, js, _ = raw_join(cbearer, dict(base))
    attacks["D controller token, same install id and key"] = (st, err_text(js), st == 409)
    st, js, _ = raw_join(cbearer, dict(base, expected_role="controller", csr_pem=new_csr_pem(rj["csr_pem"])))
    attacks["E controller token, same install id, another key"] = (st, err_text(js), st == 409)
    st, js, _ = raw_join(bearer, dict(base, install_id=str(uuid.uuid4()), expected_role="controller"))
    attacks["F worker token, a new install id, the controller role"] = (st, err_text(js), st == 403)
    for k, (st, msg, ok) in attacks.items():
        result(f"retry refused: {k}", ok, f"status {st}; {msg}")
    st, js, raw = raw_join(bearer, dict(base))
    same = bool(js) and st == 200 and js["machine"] == mach1 and js["cluster_id"] == sj1["cluster_id"] and js["block"] == sj1["block"] \
        and js["ca_pem"] == sj1["ca_pem"] and js["worker_ca_pem"] == sj1["worker_ca_pem"] and "control_plane" not in js and sorted(js) == WORKER_ANSWER_FIELDS
    result("retry with the same worker token, install id and key (no role asked) is answered with the same identity and role",
           same, f"status {st}; machine {js['machine'] if js else None} (first answer {mach1}); block same {bool(js) and js['block'] == sj1['block']}; fields {sorted(js) if js else None}")
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    pk = lambda pem: hashlib.sha256(x509.load_pem_x509_certificate(pem.encode()).public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()
    result("the retried answer certifies the same key as the first", bool(js) and pk(js["cert_pem"]) == pk(sj1["cert_pem"]),
           f"key id {pk(sj1['cert_pem'])[:16]} both times")
    snap_after = {"list": machine_list_norm(), "rows": cluster_rows()}
    result("nothing changed in the cluster during the refused and repeated retries: same machine list, same machine rows, same recipient keys",
           snap_before == snap_after, f"machine rows hash {short_hash(snap_before['rows']['machine'])} -> {short_hash(snap_after['rows']['machine'])}; "
           f"identity rows hash {short_hash(snap_before['rows']['identity'])} -> {short_hash(snap_after['rows']['identity'])}; "
           f"{len(snap_before['list'])} -> {len(snap_after['list'])} listed machines")
    # let the joiner's own retry through
    os.unlink(os.path.join(lib.STORE, f"hold-{ip5}"))
    try:
        out, err = p.communicate(timeout=300)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
    result("nca join retries by itself after the cut and succeeds", p.returncode == 0,
           f"exit {p.returncode}, {time.time() - t_cut:.1f} s after the cut; {out.decode()[:80].strip()}" + (f" stderr {err.decode()[:200]}" if p.returncode else ""))
    for ip in ctrl_ips:
        dxs("m5", f"iptables -D OUTPUT -d {ip} -p tcp --dport 7400 -j REJECT --reject-with tcp-reset")
    rules = dxs("m5", "iptables -S OUTPUT")[1]
    result("the temporary refusal rules on m5 are removed", "REJECT" not in rules, rules.strip().replace("\n", "; "))
    caps = captures(ip5)
    delivered = [c for c in caps if not c["cut"] and join_exchange(c) and join_exchange(c)[5]]
    assert delivered, "the retry was not captured"
    req2, resp2, rj2, sj2, status2, _ = join_exchange(delivered[-1])
    a = analyze_join(delivered[-1], "worker", S, "m5")
    dump("transcript-m5-retry.json", a)
    first = analyze_join(cap, "worker", S, "m5")
    dump("transcript-m5-lost.json", first)
    same_req = rj2["install_id"] == rj["install_id"] and rj2["csr_pem"] == rj["csr_pem"]
    result("the retry that reaches the joiner carries the same install id and the same certificate request",
           same_req, f"install id {rj['install_id'][:8]} both; request bodies equal {rj2 == rj}")
    same_id = sj2["machine"] == mach1 and sj2["block"] == sj1["block"] and sj2["cluster_id"] == sj1["cluster_id"] and "control_plane" not in sj2 \
        and a["cert"]["key_id"] == first["cert"]["key_id"]
    result("the answer the joiner finally gets has the same machine id, block and certified key as the lost one, and still no control-plane block",
           same_id, f"machine {sj2['machine']} (lost answer {mach1}), block {sj2['block']}, key id {a['cert']['key_id'][:16]}, fields {sorted(sj2)}")
    for tag, an in (("lost answer", first), ("delivered answer", a)):
        g = an["matches_by_group"]
        result(f"m5 {tag}: zero matches of the three sentinels", all(g.get(x, 0) == 0 for x in CLUSTER_GROUPS) and not an["has_control_plane_block"],
               f"matches {g or 'none'}; {an['response_bytes']} bytes")
    wait_for("m5 active", lambda: any(m.get("id") == mach1 and m.get("state") == "active" for m in machines()), 180)
    ms = machines()
    rows = sql_state(f"select count(*) from machine where install_id='{rj['install_id']}'")
    total = sql_state("select count(*) from machine")
    me = [m for m in ms if m["id"] == mach1][0]
    result("exactly one machine exists for the install: one row for the install id, role worker, identity unchanged",
           rows == "1" and me.get("role") == "worker" and identity_row("m5", "machine_id").decode() == mach1 and identity_row("m5", "install_id").decode() == rj["install_id"],
           f"rows for the install id {rows}; machines in the cluster {total} (listed {len(ms)}); m5 holds machine_id {identity_row('m5', 'machine_id').decode()}, role {me.get('role')}, state {me.get('state')}")
    st, js, _ = raw_join(bearer, dict(base, csr_pem=new_csr_pem(rj["csr_pem"])))
    result("after the join, another key for the same install id is still refused", st == 409, f"status {st}; {err_text(js)}")
    kept = {"cert.pem": sj2["cert_pem"], "ca.pem": sj2["ca_pem"], "worker_ca.pem": sj2["worker_ca_pem"], "machine_id": sj2["machine"], "block": sj2["block"]}
    same = {k: identity_row("m5", k) == v.encode() for k, v in kept.items()}
    result("m5: what the recording point saw is what the joiner kept: its stored certificate, both CA certificates, machine id and block equal the retried answer's; it stored no other key",
           all(same.values()) and not (set(identity_keys("m5")) & {"ca.key", "worker_ca.key", "data_key"}),
           f"equal {same}; identity rows on m5: {identity_keys('m5')}")
    kid5 = provenance("m5", a, S)
    kid3 = public_key_id(S.get("worker_key_m3"))
    result("the two workers' keys are different (worker-specific)", kid3 != kid5, f"m3 {kid3[:16]}, m5 {kid5[:16]}")
    wait_for("three voters", lambda: len(voters().get("voter_ids", [])) == 3, 60)
    h, hm = scan_machine("m5", "after-lost-reply", S)
    report_scan("m5", "after the lost reply and the retry", h, hm, S)
    save("lost5")


# ================================================================ view answers, secrets, restart

def worker_view(machine, S, stage):
    """The answers a worker's daemon gets from a voter, asked the way it asks (its own certificate and key), read in the clear."""
    nd = all_needles(S)
    ctx = worker_ctx(machine, S)
    rows = {}
    for path in ("/peer/v1/ping", "/peer/v1/view?cursor=0&base=0&sections=0&reach=0"):
        st, h, body = https("m2", "GET", path, ctx=ctx, headers={"x-nca-daemon-version": "1.2.2"}, timeout=120)
        try:
            js = json.loads(body) if body else None
        except ValueError:
            js = None
        found = scan_answer([body], [js] if js is not None else [], nd)
        g = {}
        for k, c in found.items():
            g[group_of(k)] = g.get(group_of(k), 0) + c
        rows[path.split("?")[0]] = {"status": st, "bytes": len(body), "matches_by_group": g, "shape": shape(js) if js is not None else None}
        if path.startswith("/peer/v1/view"):
            rows["view_json"] = js
    return rows


def worker_ctx(machine, S):
    return tls_context(identity_row(machine, "cert.pem"), S.get(f"worker_key_{machine}").encode())


def key_names(obj, prefix=""):
    """Paths of every field name in a JSON value (lists are walked, not indexed)."""
    out = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.add(prefix + k)
            out |= key_names(v, prefix + k + ".")
    elif isinstance(obj, list):
        for v in obj:
            out |= key_names(v, prefix)
    return out


def view_parts(v):
    view = (v.get("data") if isinstance(v, dict) and "data" in v and "cursor" not in v and "from" not in v else v) or {}
    body = view.get("full") if isinstance(view, dict) and isinstance(view.get("full"), dict) else view
    allocs = (body.get("allocations") or view.get("upsert_allocations") or []) if isinstance(view, dict) else []
    secrets = (body.get("secrets") if "secrets" in body else view.get("upsert_secrets")) if isinstance(view, dict) else None
    return view, allocs, secrets


def phase_views(stage="join"):
    S = Secrets()
    for w in WORKERS:
        r = worker_view(w, S, stage)
        v = r.pop("view_json")
        view, allocs, secrets = view_parts(v)
        names = sorted(n for n in key_names(view) if re.search(r"key|secret|cipher|token|private|sign", n.split(".")[-1], re.I))
        g = r["/peer/v1/view"]["matches_by_group"]
        result(f"{stage}: worker {w}'s view answer (asked with its own certificate) holds zero matches of the three sentinels",
               r["/peer/v1/view"]["status"] == 200 and all(g.get(x, 0) == 0 for x in CLUSTER_GROUPS),
               f"status {r['/peer/v1/view']['status']}, {r['/peer/v1/view']['bytes']} bytes, matches {g or 'none'}; top-level fields {sorted(view) if isinstance(view, dict) else None}; "
               f"allocations {len(allocs)}; secrets section {len(secrets) if secrets is not None else None} entries; field names that mention key, secret, cipher, token, private or sign: {names}")
        pg = r["/peer/v1/ping"]
        result(f"{stage}: worker {w}'s ping answer", pg["status"] == 200 and not any(pg["matches_by_group"].get(x, 0) for x in CLUSTER_GROUPS), f"status {pg['status']}, {pg['bytes']} bytes")
        dump(f"view-{stage}-{w}.json", {"ping": pg, "view": r["/peer/v1/view"], "field_names_of_interest": names,
                                         "view_shape": shape(view)})
        ctx = worker_ctx(w, S)
        st, _, b = https("m2", "GET", "/peer/v1/volumes/usage?app=x&name=y&scope=z", ctx=ctx, headers={"x-nca-daemon-version": "1.2.2"})
        result(f"{stage}: a control-plane-only peer route is refused to worker {w}'s certificate", st == 403 and b"control-plane identity" in b,
               f"GET /peer/v1/volumes/usage: status {st}; {b[:140]!r}")
        st, _, b = https("m2", "POST", "/peer/v1/ingress-certificate-keys", ctx=ctx, body=json.dumps({"ids": ["none"]}),
                         headers={"x-nca-daemon-version": "1.2.2"})
        nd = all_needles(S)
        info(f"{stage}: worker {w} asks for ingress certificate keys (a route a worker may use, for committed ingress machines only)",
             f"status {st}, {len(b)} bytes, sentinel matches {scan_bytes(b, nd) or 'none'}; {b[:120]!r}")
    save(f"views-{stage}")


def inner_docker(machine, needles, hits, tag):
    """The inner Docker of a machine: configuration and environment of every container (a pod's secret env is there)."""
    rc, out, _ = dxs(machine, "docker ps -aq")
    ids = out.split()
    total = 0
    for i in ids:
        rc, ins, _ = dx(machine, f"docker inspect {i}")
        hits.add(f"{tag}:inner-docker", i[:12], scan_bytes(ins, needles), len(ins))
        total += len(ins)
    return len(ids)


def phase_secret():
    S = Secrets()
    admin = live.api_key()
    if not S.get("secret_value"):
        val = "s5v-" + base64.urlsafe_b64encode(os.urandom(24)).decode()
        rc, out, err = dx("m1", f"nca --json secret set {SECRET_VALUE_NAME} --value-stdin", input=val.encode())
        result("a secret is stored by the cluster (synthetic value)", rc == 0, f"exit {rc}")
        S.put("secret_value", val)
        image = f"{live.SUBNET}.29:5000/live/busybox:stable"
        spec = {"kind": "app", "spec": {"id": "s5app", "image": image, "command": ["sleep", "3600"], "reserved_cpu": 0.1,
                                        "reserved_memory": 64 << 20, "port": None, "env": {"S5VAL": {"secret": SECRET_VALUE_NAME}},
                                        "requires": {"s5": "worker"}}}
        st, _, body = https("m2", "POST", "/v3/deploy", bearer=admin, body=json.dumps({"resources": [spec]}),
                            headers={"Idempotency-Key": f"s5-{time.time_ns()}"})
        result("an app that reads the secret and must run on a worker is deployed", st == 200, f"status {st}" + ("" if st == 200 else f" {body[:200]!r}"))

    def ready():
        st, _, b = https("m2", "GET", "/v3/apps/s5app/status", bearer=admin)
        return st == 200 and json.loads(b).get("ready_pods", 0) >= 1
    wait_for("pod ready", ready, 240, 4)
    st, _, b = https("m2", "GET", "/v3/apps/s5app/pods", bearer=admin)
    pods = json.loads(b)
    items = pods.get("items", pods) if isinstance(pods, dict) else pods
    on = items[0].get("machine") or items[0].get("machine_id")
    wmap = {state().get("m3_machine"): "m3"}
    mids = {w: identity_row(w, "machine_id").decode() for w in WORKERS}
    host = next((w for w, mid in mids.items() if mid == on), None)
    result("the pod runs on a worker", host is not None, f"pod on machine {on} = {host}; workers {mids}")
    set_state(pod_machine=host)
    # what the worker's container has: the secret's value
    rc, out, _ = dxs(host, "docker ps --format '{{.Names}}' | grep s5app | head -1")
    name = out.strip()
    rc, env, _ = dx(host, f"docker inspect {name}")
    nd = all_needles(S)
    found = scan_bytes(env, nd)
    g = {}
    for k, c in found.items():
        g[group_of(k)] = g.get(group_of(k), 0) + c
    result("the worker that runs the pod gets the secret's value in the container's environment (what a pod must receive)",
           g.get("secretvalue", 0) >= 1 and not any(g.get(x, 0) for x in CLUSTER_GROUPS),
           f"docker inspect of the pod's container on {host}: {len(env)} bytes; matches {g}")
    # what the voter hands the worker for that allocation
    wv = worker_view(host, S, "secret")
    allocs = view_parts(wv["view_json"])[1]
    assert allocs, "the worker's view has no allocation"
    rec = allocs[0]["record"]
    body = json.dumps({"instance": rec["instance"], "generation": rec["generation"], "allocated_at": rec["allocated_at"]})
    ctx = worker_ctx(host, S)
    st, h, ans = https("m2", "POST", "/peer/v1/assignment-secrets", ctx=ctx, body=body, headers={"x-nca-daemon-version": "1.2.2"})
    js = json.loads(ans) if st == 200 else None
    data = js.get("data", js) if isinstance(js, dict) else js
    f2 = scan_answer([ans], [js] if js else [], nd)
    g2 = {}
    for k, c in f2.items():
        g2[group_of(k)] = g2.get(group_of(k), 0) + c
    result("the voter's answer to the worker for that allocation is the secret's value, never the vault key or a CA key",
           st == 200 and g2.get("secretvalue", 0) >= 1 and not any(g2.get(x, 0) for x in CLUSTER_GROUPS),
           f"status {st}, {len(ans)} bytes; shape {json.dumps(shape(data))}; matches {g2}")
    # and not for another worker's allocation
    other = [w for w in WORKERS if w != host][0]
    ctx2 = worker_ctx(other, S)
    st2, _, ans2 = https("m2", "POST", "/peer/v1/assignment-secrets", ctx=ctx2, body=body, headers={"x-nca-daemon-version": "1.2.2"})
    result("the other worker cannot get that allocation's secrets", st2 in (403, 404), f"status {st2}; {ans2[:120]!r}")
    # the worker's own cache is sealed with a key of its own, not the cluster's
    cache = dxs(host, f"sqlite3 {DATA}/local.db \"select count(*), sum(length(ciphertext)) from worker_secret_cache\"")[1].strip()
    info("the worker's secret cache", f"rows|bytes {cache} (sealed with the machine's own worker_secret_cache_key)")
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    vk = base64.b64decode(S.get("data_key"))

    def opens(key, hexct):
        ct = bytes.fromhex(hexct)
        try:
            return AESGCM(key).decrypt(ct[:12], ct[12:], None)
        except InvalidTag:
            return None
    # the vault key is a decrypt key of the cluster: it opens the secret as the voters hold it
    hx = dxs("m1", f"sqlite3 -readonly {DATA}/state.db \"select hex(ciphertext) from secret where name='{SECRET_VALUE_NAME}'\"")[1].split()
    plain = opens(vk, hx[0]) if hx else None
    result("the vault key sentinel opens the cluster's stored copy of the secret on a controller (it is a real decrypt key)",
           plain is not None and plain.decode() == S.get("secret_value"), f"{len(hx)} stored copy, opened {plain is not None}")
    ck = identity_row(host, "worker_secret_cache_key")
    cached = dxs(host, f"sqlite3 {DATA}/local.db \"select hex(ciphertext) from worker_secret_cache\"")[1].split()
    by_vault = [opens(vk, c) for c in cached]
    by_local = [opens(ck, c) for c in cached]
    result("the worker's cached copy of what it was given opens only with the worker's own cache key, not with the vault key",
           bool(cached) and all(x is None for x in by_vault) and all(x is not None and S.get("secret_value").encode() in x for x in by_local),
           f"{len(cached)} cached rows; opened by the vault key {sum(x is not None for x in by_vault)}, by the worker's own key {sum(x is not None for x in by_local)} (and holding the value)")
    for w in WORKERS:
        hh, hmm = Hits(), Hits()
        scan_files(w, nd, hh, w)
        scan_journal(w, nd, hh, w)
        inner_docker(w, nd, hh, w)
        mem = scan_memory(w, nd, hmm, w)
        dump(f"scan-with-secret-{w}.json", {"machine": w, "ordinary": hh.summary(), "memory": hmm.summary(), "load": load_avg()})
        cl = {g: hh.count(g) + hmm.count(g) for g in CLUSTER_GROUPS}
        sv_files = hh.count("secretvalue", [k for k in hh.sources if ":files:" in k or k.endswith(":sqlite-dump")])
        sv_docker = hh.count("secretvalue", [k for k in hh.sources if k.endswith(":inner-docker")])
        sv_mem = hmm.count("secretvalue")
        result(f"with the secret in use: worker {w} holds none of the three sentinels anywhere searched (files, dumps, journal, inner Docker, daemon memory)",
               all(v == 0 for v in cl.values()), f"matches {cl}")
        info(f"where the secret value is on worker {w}", f"files and dumps {sv_files}, inner Docker config {sv_docker}, daemon memory {sv_mem}")
    save("secret")


def phase_restart():
    S = Secrets()
    for w in WORKERS:
        pid0 = daemon_pid(w)
        t_ms = int(time.time() * 1000)
        rc, out, err = dxs(w, "systemctl restart nca")
        wait_for(f"{w} daemon", lambda: dxs(w, "systemctl is-active nca && test -S /run/nca/nca.sock && echo up")[1].split()[-1:] == ["up"], 120, 2)
        pid1 = daemon_pid(w)
        mid = identity_row(w, "machine_id").decode()
        wait_for(f"{w} seen by the cluster again",
                 lambda: any(m["id"] == mid and m.get("state") == "active" and (m.get("last_seen") or 0) > t_ms for m in machines()), 120, 2)
        result(f"worker {w}'s daemon was restarted and the cluster sees it again", pid0 != pid1 and rc == 0, f"pid {pid0} -> {pid1}")
    wait_for("workers active", lambda: all(m.get("state") == "active" for m in machines()) and len(machines()) == 5, 180)
    time.sleep(20)
    nd = all_needles(S)
    for w in WORKERS:
        h, hm = scan_machine(w, "after-restart", S)
        inner = Hits()
        inner_docker(w, nd, inner, w)
        mem_ok = report_scan(w, "after the restart", h, hm, S)
        info(f"after the restart: worker {w}", f"inner Docker: secret value {inner.count('secretvalue')}, cluster sentinels {sum(inner.count(g) for g in CLUSTER_GROUPS)}")
    phase_views("restart")
    save("restart")


# ================================================================ final: controllers, wire, review

def phase_final():
    S = Secrets()
    nd = all_needles(S)
    mids = {m: identity_row(m, "machine_id").decode() for m in CTRL + WORKERS}
    rows = dict(r.split("|") for r in sql_state("select machine, control_plane from machine_identity order by machine").split())
    vs = voters()
    result("control-plane authority is a committed record: control_plane 1 for exactly the three machines admitted with a controller token, 0 for both workers; the voters are those three",
           all(rows.get(mids[m]) == "1" for m in CTRL) and all(rows.get(mids[w]) == "0" for w in WORKERS) and sorted(vs.get("voter_ids", [])) == sorted(mids[m] for m in CTRL),
           f"machine_identity {rows}; voter_ids {vs.get('voter_ids')}; quorum_available {vs.get('quorum_available')}")
    for m in CTRL:
        h, hm = scan_machine(m, "final", S)
        report_scan(m, "final scan", h, hm, S)
    # every message the recording point relayed
    allcaps = captures()
    workers_wire = {"messages": 0, "bytes": 0}
    worker_hits = {}
    for rec in allcaps:
        for mm in rec["messages"]:
            req, resp = base64.b64decode(mm["request"]), base64.b64decode(mm["response"])
            _, rb = http_body(req)
            _, sb = http_body(resp)
            objs = []
            for b in (rb, sb):
                try:
                    objs.append(json.loads(b))
                except ValueError:
                    pass
            found = scan_answer([req, resp], objs, nd)
            workers_wire["messages"] += 1
            workers_wire["bytes"] += len(req) + len(resp)
            for k, c in found.items():
                key = (rec["src"], group_of(k))
                worker_hits[key] = worker_hits.get(key, 0) + c
    byw = {live.ip_of(w): w for w in WORKERS}
    wire_workers = {f"{byw[ip]}:{g}": c for (ip, g), c in worker_hits.items() if ip in byw}
    wire_ctrl = {f"{ip}:{g}": c for (ip, g), c in worker_hits.items() if ip not in byw}
    result("on the wire (everything the recording point relayed, both directions, both workers): no sentinel in a worker's exchange, no worker private key anywhere",
           not wire_workers and not any(g.startswith("workerkey") for (ip, g) in worker_hits),
           f"{workers_wire['messages']} HTTP messages, {workers_wire['bytes']} bytes; matches in workers' exchanges {wire_workers or 'none'}; "
           f"matches in controllers' exchanges {wire_ctrl}")
    save("final")


def phase_review():
    """Quotes of the production lines that decide what a worker gets, from the commit the binary was built from."""
    ref = "e7c08286"
    root = os.path.abspath(os.path.join(HERE, "..", "..", "..", "..", ".."))
    parts = [("daemon/src/cluster/mod.rs", [(936, 961), (1084, 1125), (1261, 1297), (386, 419)]),
             ("daemon/src/auth/mod.rs", [(395, 409), (596, 599)]),
             ("daemon/src/api/peer.rs", [(105, 128), (201, 237)]),
             ("daemon/src/state/secrets.rs", [(698, 736)])]
    out = []
    for path, ranges in parts:
        src = subprocess.run(["git", "-C", root, "show", f"{ref}:{path}"], capture_output=True, text=True).stdout.splitlines()
        for a, b in ranges:
            out.append(f"--- {path} lines {a}-{b} at {ref}")
            out += [f"{i + 1}: {l}" for i, l in enumerate(src) if a <= i + 1 <= b]
            out.append("")
    open(os.path.join(OUT, "source-review.txt"), "w").write("\n".join(out))
    log(f"wrote source-review.txt ({len(out)} lines)")


def phase_leak():
    """The files this check wrote under OUT hold no sentinel in any form, no secret value, no token and no API key."""
    S = Secrets()
    nd = all_needles(S)
    for n in S.names():
        if n.startswith("token_"):
            v = S.get(n)
            nd[f"{n}/plain"] = v.encode()
            nd[f"{n}/bearer"] = token_parts(v)["bearer"].encode()
    nd["admin-key/plain"] = live.api_key().encode()
    hits, files, size = {}, 0, 0
    for n in sorted(os.listdir(OUT)):
        p = os.path.join(OUT, n)
        if not os.path.isfile(p) or n == "leak.log" or n == "leak.json":
            continue
        data = open(p, "rb").read()
        files += 1
        size += len(data)
        for k, c in scan_bytes(data, nd).items():
            hits[(n, group_of(k))] = hits.get((n, group_of(k)), 0) + c
    result("the files this check wrote hold none of the sentinels, the secret value, a join token or the API key", not hits,
           f"{files} files, {size} bytes, {len(nd)} needles; matches {hits or 'none'}")


def phase_clean():
    pid = state().get("proxy_pid")
    if pid:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    wipe_store()
    log("private store removed:", not os.path.exists(lib.STORE))


# ================================================================ main

PHASES = {"keys": phase_keys, "proxy": phase_proxy, "controllers": phase_controllers, "worker3": phase_worker3, "lost5": phase_lost5,
          "views": phase_views, "secret": phase_secret, "restart": phase_restart, "final": phase_final, "review": phase_review,
          "leak": phase_leak, "clean": phase_clean}
ORDER = ["keys", "proxy", "controllers", "worker3", "lost5", "views", "secret", "restart", "final", "review", "leak"]


def main():
    global _log
    names = sys.argv[1:] or ["all"]
    if names == ["all"]:
        names = ORDER + ["clean"]
    for n in names:
        _log = open(os.path.join(OUT, f"{n}.log"), "w")
        log(f"# phase {n} at {now()}, load average {load_avg()}")
        try:
            PHASES[n]()
        except Exception as e:
            import traceback
            result(f"phase {n} ran to its end", False, f"{type(e).__name__}: {str(e)[:300]}")
            log(traceback.format_exc()[-1500:])
        if n != "clean":
            save(n)
        _log.close()


if __name__ == "__main__":
    main()
