#!/usr/bin/env python3
"""SEC-042 on a live cluster: security actions leave an audit trail. Host side (WSL), standard library only.

    check.py run        performs every security action, remote (HTTPS with a token) and local (the Unix socket), each
                        through the leader and through a controller that is not the leader, two refused requests per
                        machine, then reads every journal and every event list and judges each action against the
                        audit line of docs/api/v3.md ("Audit log"), and scans everything for the secrets used
    check.py scan       the same judgement and scan again on the data of the last run
    check.py export     writes the raw assets (redacted of every sentinel first)

What is judged, per action: within 5 s of the success of the call, the journal of the machine that handled it holds
exactly one line `audit action=".." subject=".." actor=".." outcome=".." request_id=".."` whose five fields are the
expected ones (the request id is compared with the `X-Request-Id` of the answer where the caller sees the answer;
for a command line of `nca` it must be well formed and not shared with another line), and no other machine holds a
line for the same action and subject. Every audit line of the whole run that no action claims is a failure.
Secrets, keys and join tokens only live in this process's memory and in `$LIVE_WORK/sec042-values.json` (mode 600);
no output of this script holds one. Needs `live prepare && live enroll` (LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE set).
"""
import base64
import binascii
import collections
import http.client
import json
import os
import re
import secrets as pysecrets  # noqa: F401
import ssl
import subprocess
import sys
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

P = live.PREFIX
WORK = live.WORK
LIVE = os.path.expanduser("~/nca123/bin/live")
TAG = os.environ.get("SEC042_TAG", "")  # "control" for the run on the mutant: its own files, the product's stay
ASSETS = os.path.abspath(os.path.join(HERE, "..", "..", "evidence", "assets", "SEC-042", "rerun", TAG))
STATE = os.path.join(WORK, f"sec042{TAG}-run.json")  # raw run (holds no secret: ids, times, names)
JOURNAL = os.path.join(WORK, f"sec042{TAG}-journal-{{m}}.jsonl")
SECRETS_FILE = os.path.join(WORK, f"sec042{TAG}-values.json")  # secret values, keys, join tokens; mode 600
MACH = ["m1", "m2", "m3", "m4"]
CTRL = ["m1", "m2", "m4"]
IP = live.ip_of
WINDOW_BEFORE = 0.5
WINDOW_AFTER = 5.0
RID_RX = re.compile(r"^req_[0-9a-f]{32}$")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
FIELD = r'"((?:[^"\\]|\\.)*)"'
AUDIT_RX = re.compile(r"audit action=" + FIELD + r" subject=" + FIELD + r" actor=" + FIELD + r" outcome=" + FIELD +
                      r" request_id=" + FIELD + r"(?: dropped=(\d+))?\s*$")


def now():
    return time.time()


def emit(tag, **data):
    print(tag + " " + json.dumps(data, sort_keys=True, default=str), flush=True)


# ---- the three ways to act ---------------------------------------------------------------------------------------
_ctx = None


def ctx():
    global _ctx
    if _ctx is None:
        _ctx = ssl.create_default_context(cadata=live.ca_pem())
    return _ctx


def rest(method, path, key, body=None, machine="m2", raw=False):
    """One HTTPS call with a bearer. Returns (status, parsed body, t_start, t_end, request id of the answer)."""
    t0 = now()
    c = http.client.HTTPSConnection(IP(machine), live.ADMIN_PORT, context=ctx(), timeout=120)
    h = {"Authorization": "Bearer " + key}
    if method != "GET":
        h["Idempotency-Key"] = uuid.uuid4().hex
    data = None
    if body is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(body)
    c.request(method, path, body=data, headers=h)
    r = c.getresponse()
    payload = r.read()
    t1 = now()
    rid = r.getheader("X-Request-Id")
    c.close()
    if raw:
        import hashlib
        return r.status, {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}, t0, t1, rid
    try:
        return r.status, json.loads(payload), t0, t1, rid
    except ValueError:
        return r.status, {"text": payload[:200].decode("utf8", "replace")}, t0, t1, rid


def local(machine, *args, stdin=None, timeout=300):
    """`nca --json --context local ARGS` through the socket of the machine (`nca init` stored the admin key as the current
    context of m1, so without `--context local` a command on m1 would go over HTTPS as that token).
    Returns (rc, parsed stdout or text, t_start, t_end)."""
    t0 = now()
    r = subprocess.run(["docker", "exec", "-i", f"{P}-{machine}", "nca", "--json", "--context", "local", *args],
                       input=stdin, capture_output=True, text=True, timeout=timeout)
    t1 = now()
    text = r.stdout if r.returncode == 0 else (r.stderr or r.stdout)
    try:
        return r.returncode, json.loads(text), t0, t1
    except ValueError:
        return r.returncode, text.strip()[:300], t0, t1


def sock(machine, method, path, body=None):
    """One HTTP call on the Unix socket of the machine with curl (where the answer's X-Request-Id is wanted).
    Returns (status, parsed body, t_start, t_end, request id of the answer)."""
    t0 = now()
    cmd = ["docker", "exec", "-i", f"{P}-{machine}", "curl", "-s", "-i", "--unix-socket", "/run/nca/nca.sock",
           "-X", method, "http://localhost" + path, "-H", "Idempotency-Key: " + uuid.uuid4().hex]
    data = None
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
        data = json.dumps(body)
    r = subprocess.run(cmd, input=data.encode() if data else None, capture_output=True, timeout=120)  # bytes: keep the CRLF of the head
    t1 = now()
    head, _, payload = r.stdout.decode("utf8", "replace").partition("\r\n\r\n")
    status = int(head.split()[1]) if head.startswith("HTTP/") else 0
    m = re.search(r"(?im)^x-request-id:\s*(\S+)", head)
    try:
        return status, json.loads(payload), t0, t1, m.group(1) if m else None
    except ValueError:
        return status, {"text": payload[:200]}, t0, t1, m.group(1) if m else None


def key_id(key):
    meta = key.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["token_id"]


def join_bearer(token):
    """The bearer inside an `ncaj_` join token (base64url of a JSON with `bearer`)."""
    body = token[len("ncaj_"):]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["bearer"]


# ---- the run ----------------------------------------------------------------------------------------------------
CALLS = []
SECRET_STORE = {"values": {}, "keys": {}, "joins": {}}


def E(action, subject, actor, rid=None, outcome="ok", machines=None):
    """One expected audit line."""
    return {"action": action, "subject": subject, "actor": actor, "outcome": outcome, "rid": rid, "machines": machines}


def add(name, via, sent_to, t0, t1, ok, detail, exps, expect_ok=True):
    """One call and the audit lines it must have written."""
    row = {"n": len(CALLS) + 1, "name": name, "via": via, "sent_to": sent_to, "t_start": t0, "t_ok": t1, "ok": ok,
           "detail": detail, "expect_ok": expect_ok, "exps": exps}
    CALLS.append(row)
    emit("CALL", n=row["n"], name=name, via=via, sent_to=sent_to, ok=ok, detail=str(detail)[:100], seconds=round(t1 - t0, 3))
    time.sleep(0.4)
    return row


def remote_token(label, scope, A, machine, body_extra=None, invite=None):
    """POST /v3/tokens (or machines:invite) then :confirm, as admin key A, sent to `machine`. Returns (id, value) or None."""
    if invite:
        path, body = "/v3/machines:invite", {"role": invite, "expires_in": 3600000}
    else:
        path, body = "/v3/tokens", {"scope": scope, **(body_extra or {})}
    st, j, t0, t1, rid = rest("POST", path, A["value"], body, machine)
    if st != 201:
        add(f"{label}: create", "remote", machine, t0, t1, False, f"{st} {str(j)[:100]}", [])
        return None
    tid, value = j["id"], j["value"]
    add(f"{label}: create", "remote", machine, t0, t1, True, st,
        [E("token.created", f"token/{tid}", f"token/{A['id']}", rid, machines=[machine])])
    st2, j2, t0, t1, rid2 = rest("POST", f"/v3/tokens/{tid}:confirm", A["value"], {}, machine)
    add(f"{label}: confirm", "remote", machine, t0, t1, st2 == 200 and j2.get("active") is True, st2,
        [E("token.confirmed", f"token/{tid}", f"token/{A['id']}", rid2, machines=[machine])])
    return {"id": tid, "value": value, "scope": scope}


def local_token(label, machine, *args):
    """`nca token create` or `nca machine invite` on the socket: create and confirm, two lines, actor local."""
    rc, j, t0, t1 = local(machine, *args)
    tid = j.get("id") if isinstance(j, dict) else None
    val = j.get("value") if isinstance(j, dict) else None
    exps = [E("token.created", f"token/{tid}", "local", machines=[machine]),
            E("token.confirmed", f"token/{tid}", "local", machines=[machine])] if tid else []
    add(label, "local", machine, t0, t1, rc == 0 and bool(tid), f"rc {rc}", exps)
    return {"id": tid, "value": val} if tid else None


def run():
    os.makedirs(WORK, exist_ok=True)
    A = {"value": live.api_key()}
    A["id"] = key_id(A["value"])
    uptime0 = open("/proc/loadavg").read().split()[:3]
    st = local("m1", "cluster", "status")[1]
    LEADER = "m" + str(int(st["leader_id"]))
    L = LEADER
    N = "m2" if L != "m2" else "m1"           # a controller that is not the leader
    T = [c for c in CTRL if c not in (L, N)][0]  # the third controller
    emit("START", load=uptime0, admin_token_id=A["id"], leader=L, non_leader=N, third=T, voters=st["voter_ids"], time=now())
    run_start = now() - 1.0

    # setup, not judged: a job the deploy keys can name
    job = open(os.path.join(HERE, "job.py")).read()
    r = subprocess.run([LIVE, "client", "m2", "python3", "-"], input=job, capture_output=True, text=True, timeout=300)
    emit("SETUP_JOB", rc=r.returncode, out=r.stdout.strip()[-200:], err=r.stderr.strip()[-200:])
    if r.returncode:
        sys.exit(1)
    time.sleep(2)
    rest_id = rest("GET", "/v3/events?limit=1", A["value"], None, L)[1]
    CLUSTER = rest_id["items"][0]["cluster_id"]
    SUBJ_CLUSTER = f"cluster/{CLUSTER}"

    V = {k: base64.b64encode(os.urandom(36)).decode() for k in
         ("rL1", "rL2", "rN1", "rN2", "lL1", "lL2", "lN1", "lN2", "refL", "refN", "sk")}
    SECRET_STORE["values"] = V
    AA = f"token/{A['id']}"

    try:
        # --- token creation by the admin key, through the leader (L) and through a non-leader (N)
        T_ = {}
        for tag, mach in (("L", L), ("N", N)):
            for nm, scope, extra, invite in (("read key", "read", None, None), ("infrastructure key", "infrastructure", None, None),
                                             ("deploy key", "deploy", {"workloads": ["job/sec042job"]}, None),
                                             ("admin key", "admin", None, None),
                                             ("join-as-worker token unused", "join-as-worker", None, "worker"),
                                             ("join-as-controller token", "join-as-controller", None, "controller"),
                                             ("join-as-worker token for a join", "join-as-worker", None, "worker")):
                t = remote_token(f"create {nm} via {mach} ({tag})", scope, A, mach, extra, invite)
                if t is None:
                    emit("ABORT", reason="a token was not created", which=nm)
                    sys.exit(1)
                T_[(tag, nm)] = t
                (SECRET_STORE["joins"] if scope.startswith("join") else SECRET_STORE["keys"])[t["id"]] = t["value"]
        SECRET_STORE["keys"][A["id"]] = A["value"]

        # --- token creation on the socket: a read key and a join-as-worker invite, on L and on N (CLI, --context local)
        LOC = {}
        for tag, mach in (("L", L), ("N", N)):
            t = local_token(f"create read key on the socket of {mach} ({tag})", mach, "token", "create", "--scope", "read")
            LOC[(tag, "read")] = t
            if t and t["value"]:
                SECRET_STORE["keys"][t["id"]] = t["value"]
            t = local_token(f"create join-as-worker token (invite) on the socket of {mach} ({tag})", mach, "machine", "invite",
                            "--role", "worker", "--expires-in", "60m")
            LOC[(tag, "invite")] = t
            if t and t["value"]:
                SECRET_STORE["joins"][t["id"]] = t["value"]
        # --- the same three requests on the socket of N with curl, to compare the request id with the answer's
        st_, j, t0, t1, rid = sock(N, "POST", "/v3/tokens", {"scope": "read"})
        SK = {"id": j.get("id"), "value": j.get("value")}
        add(f"create read key on the socket of {N} (curl)", "local (curl)", N, t0, t1, st_ == 201, st_,
            [E("token.created", f"token/{SK['id']}", "local", rid, machines=[N])] if SK["id"] else [])
        if SK["value"]:
            SECRET_STORE["keys"][SK["id"]] = SK["value"]
        st_, j, t0, t1, rid = sock(N, "POST", f"/v3/tokens/{SK['id']}:confirm", {})
        add(f"confirm it on the socket of {N} (curl)", "local (curl)", N, t0, t1, st_ == 200, st_,
            [E("token.confirmed", f"token/{SK['id']}", "local", rid, machines=[N])])

        # --- secrets: set, set again with a new value (the rotation of 1.2.2), remove
        for tag, mach, v1, v2 in (("L", L, V["rL1"], V["rL2"]), ("N", N, V["rN1"], V["rN2"])):
            name = f"s042-remote-{tag.lower()}"
            for step, val in (("set", v1), ("set again with a new value", v2)):
                st_, j, t0, t1, rid = rest("PUT", f"/v3/secrets/{name}", A["value"], {"value": val}, mach)
                add(f"secret {step} via {mach} ({tag}, remote)", "remote", mach, t0, t1, st_ == 200, f"{st_} version {j.get('version')}",
                    [E("secret.set", f"secret/{name}", AA, rid, machines=[mach])])
            st_, j, t0, t1, rid = rest("DELETE", f"/v3/secrets/{name}", A["value"], None, mach)
            add(f"secret removed via {mach} ({tag}, remote)", "remote", mach, t0, t1, st_ == 200 and j.get("removed") is True, st_,
                [E("secret.removed", f"secret/{name}", AA, rid, machines=[mach])])
        for tag, mach, v1, v2 in (("L", L, V["lL1"], V["lL2"]), ("N", N, V["lN1"], V["lN2"])):
            name = f"s042-local-{tag.lower()}"
            for step, val in (("set", v1), ("set again with a new value", v2)):
                rc, j, t0, t1 = local(mach, "secret", "set", name, "--value-stdin", stdin=val)
                add(f"secret {step} on the socket of {mach} ({tag})", "local", mach, t0, t1, rc == 0, f"rc {rc}",
                    [E("secret.set", f"secret/{name}", "local", machines=[mach])])
            rc, j, t0, t1 = local(mach, "secret", "remove", name)
            add(f"secret removed on the socket of {mach} ({tag})", "local", mach, t0, t1, rc == 0, f"rc {rc}",
                [E("secret.removed", f"secret/{name}", "local", machines=[mach])])
        st_, j, t0, t1, rid = sock(N, "PUT", "/v3/secrets/s042-sock", {"value": V["sk"]})
        add(f"secret set on the socket of {N} (curl)", "local (curl)", N, t0, t1, st_ == 200, st_,
            [E("secret.set", "secret/s042-sock", "local", rid, machines=[N])])
        st_, j, t0, t1, rid = sock(N, "DELETE", "/v3/secrets/s042-sock")
        add(f"secret removed on the socket of {N} (curl)", "local (curl)", N, t0, t1, st_ == 200, st_,
            [E("secret.removed", "secret/s042-sock", "local", rid, machines=[N])])

        # --- refused: a secret write with a read key, a token creation with an infrastructure key; on L and on N
        for tag, mach, vk in (("L", L, "refL"), ("N", N, "refN")):
            rd, inf = T_[(tag, "read key")], T_[(tag, "infrastructure key")]
            st_, j, t0, t1, rid = rest("PUT", f"/v3/secrets/s042-refused-{tag.lower()}", rd["value"], {"value": V[vk]}, mach)
            add(f"refused: secret write with a read key via {mach} ({tag})", "remote", mach, t0, t1, st_ == 403, f"{st_} {str(j)[:100]}",
                [E("request.refused", "PUT /v3/secrets/{name}", f"token/{rd['id']}", rid, "refused", [mach])])
            st_, j, t0, t1, rid = rest("POST", "/v3/tokens", inf["value"], {"scope": "read"}, mach)
            add(f"refused: token creation with an infrastructure key via {mach} ({tag})", "remote", mach, t0, t1, st_ == 403,
                f"{st_} {str(j)[:100]}", [E("request.refused", "POST /v3/tokens", f"token/{inf['id']}", rid, "refused", [mach])])

        # --- backup: remote (GET /v3/backup) and local (nca cluster backup), on L and on N
        for tag, mach in (("L", L), ("N", N)):
            st_, j, t0, t1, rid = rest("GET", "/v3/backup", A["value"], None, mach, raw=True)
            add(f"backup taken via {mach} ({tag}, remote)", "remote", mach, t0, t1, st_ == 200 and j["bytes"] > 0, f"{st_} {j.get('bytes')} bytes",
                [E("backup.taken", SUBJ_CLUSTER, AA, rid, machines=[mach])])
            rc, j, t0, t1 = local(mach, "cluster", "backup", "--out", "/root/sec042-local-backup.db")
            add(f"backup taken on the socket of {mach} ({tag})", "local", mach, t0, t1, rc == 0, f"rc {rc}",
                [E("backup.taken", SUBJ_CLUSTER, "local", machines=[mach])])
            subprocess.run(["docker", "exec", f"{P}-{mach}", "rm", "-f", "/root/sec042-local-backup.db"], capture_output=True)

        # --- machines: m3 (a worker) is removed and joins again, through L, N and T, ends with `machine leave`
        def machines():
            rc, j, *_ = local(L, "machines")
            return {m["address"]: m for m in j["items"]} if rc == 0 else {}

        def m3_id():
            m = machines().get(f"{IP('m3')}:{live.ADMIN_PORT}")
            return m["id"] if m else None

        def wait_left():
            end = now() + 150
            while now() < end:
                r = subprocess.run(["docker", "exec", f"{P}-m3", "nca", "status"], capture_output=True, text=True)
                if "left cluster" in (r.stdout + r.stderr) or "left its cluster" in (r.stdout + r.stderr):
                    return True
                time.sleep(3)
            return False

        def join_m3(label, token, peer):
            for attempt in range(3):
                rc, j, t0, t1 = local("m3", "join", "--peer", f"{IP(peer)}:{live.ADMIN_PORT}", "--token-stdin",
                                      "--advertise", f"{IP('m3')}:{live.ADMIN_PORT}", stdin=token["value"] + "\n")
                if rc == 0:
                    break
                emit("JOIN_RETRY", attempt=attempt, rc=rc, err=str(j)[:200])
                time.sleep(10)
            mid = None
            end = now() + 60
            while now() < end and not mid:
                mid = m3_id()
                time.sleep(1)
            add(label, "local (join token)", peer, t0, t1, rc == 0 and bool(mid), f"rc {rc}",
                [E("machine.joined", f"machine/{mid}", f"token/{token['id']}", machines=[peer])] if mid else [])
            return mid

        def remove_remote(label, mid, key, mach):
            st_, j, t0, t1, rid = rest("DELETE", f"/v3/machines/{mid}", key["value"], None, mach)
            add(label, "remote", mach, t0, t1, st_ == 200 and j.get("removed") is True, f"{st_} {j}",
                [E("machine.removed", f"machine/{mid}", f"token/{key['id']}", rid, machines=[mach])])
            emit("WAIT_LEFT", left=wait_left())

        def remove_local(label, mid, mach):
            rc, j, t0, t1 = local(mach, "machine", "remove", mid or "x")
            add(label, "local", mach, t0, t1, rc == 0, f"rc {rc} {str(j)[:100]}",
                [E("machine.removed", f"machine/{mid}", "local", machines=[mach])])
            emit("WAIT_LEFT", left=wait_left())

        m = m3_id()
        remove_remote(f"machine removed via {N} (remote, infrastructure key)", m, T_[("N", "infrastructure key")], N)
        m = join_m3(f"machine joined through {N} (join token created via {L}, remote)", T_[("L", "join-as-worker token for a join")], N)
        time.sleep(8)
        remove_local(f"machine removed on the socket of {L}", m, L)
        m = join_m3(f"machine joined through {L} (join token created on the socket of {N})", LOC[("N", "invite")], L)
        time.sleep(8)
        remove_remote(f"machine removed via {L} (remote, infrastructure key)", m, T_[("L", "infrastructure key")], L)
        m = join_m3(f"machine joined through {T} (join token created on the socket of {L})", LOC[("L", "invite")], T)
        time.sleep(8)
        remove_local(f"machine removed on the socket of {N}", m, N)
        m = join_m3(f"machine joined through {L} (join token created via {N}, remote)", T_[("N", "join-as-worker token for a join")], L)
        time.sleep(8)
        # the leader writes the line for a machine that is not a voter (docs/api/v3.md): the leader of this moment
        now_leader = "m" + str(int(local(L, "cluster", "status")[1]["leader_id"]))
        rc, j, t0, t1 = local("m3", "machine", "leave", timeout=400)
        add("machine left (machine leave on the socket of m3, a worker)", "local", "m3", t0, t1, rc == 0, f"rc {rc} {str(j)[:100]}",
            [E("machine.left", f"machine/{m}", "local", machines=[now_leader])])

        # --- token revocation by the admin key: the tokens of L revoked through N and those of N through L (every kind)
        for tag, mach in (("L", N), ("N", L)):
            for nm in ("read key", "infrastructure key", "deploy key", "admin key", "join-as-worker token unused", "join-as-controller token"):
                tok = T_[(tag, nm)]
                st_, j, t0, t1, rid = rest("DELETE", f"/v3/tokens/{tok['id']}", A["value"], None, mach)
                add(f"revoke {nm} created via {'L' if tag == 'L' else 'N'}, through {mach} (remote)", "remote", mach, t0, t1,
                    st_ == 200 and j.get("revoked") is True, st_,
                    [E("token.revoked", f"token/{tok['id']}", AA, rid, machines=[mach])])
        for tag, mach in (("L", L), ("N", N)):
            tok = LOC[(tag, "read")]
            rc, j, t0, t1 = local(mach, "token", "revoke", tok["id"])
            add(f"revoke read key on the socket of {mach} ({tag})", "local", mach, t0, t1, rc == 0 and isinstance(j, dict) and j.get("revoked") is True,
                f"rc {rc}", [E("token.revoked", f"token/{tok['id']}", "local", machines=[mach])])
        st_, j, t0, t1, rid = sock(N, "DELETE", f"/v3/tokens/{SK['id']}")
        add(f"revoke read key on the socket of {N} (curl)", "local (curl)", N, t0, t1, st_ == 200 and j.get("revoked") is True, st_,
            [E("token.revoked", f"token/{SK['id']}", "local", rid, machines=[N])])
        st_, st2 = local(L, "cluster", "status")[1], None
        leader_end = "m" + str(int(st_["leader_id"])) if isinstance(st_, dict) else None
    finally:
        fd = os.open(SECRETS_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(SECRET_STORE, f)

    time.sleep(WINDOW_AFTER + 2)
    collect(A)
    json.dump({"calls": CALLS, "run_start": run_start, "start_load": uptime0, "end_load": open("/proc/loadavg").read().split()[:3],
               "admin_token_id": A["id"], "leader": L, "non_leader": N, "third": T, "leader_end": leader_end,
               "cluster": CLUSTER}, open(STATE, "w"), indent=1)
    emit("LEADER", at_start=L, at_end=leader_end)
    analyse()


# ---- collection -------------------------------------------------------------------------------------------------
def collect(A):
    """Complete journals of the four machines and every event list, written under $LIVE_WORK."""
    for m in MACH:
        r = subprocess.run(["docker", "exec", f"{P}-{m}", "journalctl", "--no-pager", "-o", "json"], capture_output=True, timeout=300)
        with open(JOURNAL.format(m=m), "wb") as f:
            f.write(r.stdout)
        emit("JOURNAL", machine=m, bytes=len(r.stdout), lines=r.stdout.count(b"\n"))
    events, token, seen = [], None, set()
    while len(seen) < 60:
        path = "/v3/events?limit=500" + (f"&page_token={token}" if token else "")
        st, j, *_ = rest("GET", path, A["value"])
        if st != 200:
            emit("EVENTS_FAILED", status=st, body=str(j)[:200])
            break
        events += j["items"]
        token = j.get("next_page_token")
        if not token or token in seen:
            break
        seen.add(token)
    json.dump(events, open(os.path.join(WORK, f"sec042{TAG}-events.json"), "w"))
    local_events = {}
    for m in MACH:
        rc, j, *_ = local(m, "events", "--daemon", "--limit", "1000")
        local_events[m] = j["items"] if rc == 0 and isinstance(j, dict) else []
        emit("LOCAL_EVENTS", machine=m, rc=rc, n=len(local_events[m]))
    json.dump(local_events, open(os.path.join(WORK, f"sec042{TAG}-local-events.json"), "w"))
    emit("EVENTS", n=len(events), types=sorted({e["type"] for e in events}))


def journal_lines(unit_only=True):
    out = []
    for m in MACH:
        for raw in open(JOURNAL.format(m=m), "rb"):
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if unit_only and e.get("_SYSTEMD_UNIT") != "nca.service":
                continue
            msg = e.get("MESSAGE", "")
            if isinstance(msg, list):
                msg = bytes(msg).decode("utf8", "replace")
            out.append({"m": m, "t": int(e["__REALTIME_TIMESTAMP"]) / 1e6, "msg": ANSI.sub("", msg), "unit": e.get("_SYSTEMD_UNIT")})
    return out


def audit_lines():
    """Every line of every journal (all units) that is an audit line or mentions the audit target. Parsed fields or None."""
    out = []
    for x in journal_lines(unit_only=False):
        if "nca::audit" not in x["msg"] and "audit action=" not in x["msg"]:
            continue
        mt = AUDIT_RX.search(x["msg"])
        rec = dict(x)
        rec["parsed"] = None
        if mt:
            rec["parsed"] = {"action": mt.group(1), "subject": mt.group(2), "actor": mt.group(3), "outcome": mt.group(4),
                             "rid": mt.group(5), "dropped": mt.group(6)}
        out.append(rec)
    return out


# ---- judgement --------------------------------------------------------------------------------------------------
def analyse():
    st = json.load(open(STATE))
    calls = st["calls"]
    lines = audit_lines()
    fresh = [x for x in lines if x["t"] >= st["run_start"]]
    unparsed = [x for x in fresh if x["parsed"] is None]
    rid_count = collections.Counter(x["parsed"]["rid"] for x in fresh if x["parsed"])
    claimed = set()
    rows = []
    for c in calls:
        lo, hi = c["t_start"] - WINDOW_BEFORE, c["t_ok"] + WINDOW_AFTER
        if not c["exps"]:
            rows.append({"n": c["n"], "name": c["name"], "via": c["via"], "sent_to": c["sent_to"], "ok": c["ok"], "detail": c["detail"],
                         "seconds": round(c["t_ok"] - c["t_start"], 3), "expected": None, "problems": ["the call itself failed"]})
            continue
        for e in c["exps"]:
            same = [i for i, x in enumerate(fresh) if x["parsed"] and x["parsed"]["action"] == e["action"] and x["parsed"]["subject"] == e["subject"]]
            inwin = [i for i in same if i not in claimed and lo <= fresh[i]["t"] <= hi]
            if e["rid"]:
                inwin = [i for i in inwin if fresh[i]["parsed"]["rid"] == e["rid"]] or inwin
            pick = min(inwin, key=lambda i: fresh[i]["t"]) if inwin else None
            problems, found = [], None
            if pick is None:
                problems.append("no line with this action and subject within 0.5 s before the call to 5 s after its success"
                                + (f" ({len(same)} line(s) with that action and subject exist outside it or are claimed)" if same else ""))
            else:
                claimed.add(pick)
                x = fresh[pick]
                p = x["parsed"]
                found = {"machine": x["m"], "t": x["t"], "delay_after_success_s": round(x["t"] - c["t_ok"], 3), "unit": x["unit"], **p}
                if p["actor"] != e["actor"]:
                    problems.append(f"actor is {p['actor']!r}, expected {e['actor']!r}")
                if p["outcome"] != e["outcome"]:
                    problems.append(f"outcome is {p['outcome']!r}, expected {e['outcome']!r}")
                if e["rid"]:
                    if p["rid"] != e["rid"]:
                        problems.append(f"request_id {p['rid']} is not the answer's {e['rid']}")
                else:
                    if not RID_RX.match(p["rid"]):
                        problems.append(f"request_id {p['rid']!r} is not well formed")
                    if rid_count[p["rid"]] != 1:
                        problems.append(f"request_id {p['rid']} is on {rid_count[p['rid']]} lines")
                if e["machines"] and x["m"] not in e["machines"]:
                    problems.append(f"written on {x['m']}, expected {'/'.join(e['machines'])}")
                if x["t"] > c["t_ok"] + WINDOW_AFTER:
                    problems.append("later than 5 s after success")
            rows.append({"n": c["n"], "name": c["name"], "via": c["via"], "sent_to": c["sent_to"], "ok": c["ok"], "detail": c["detail"],
                         "seconds": round(c["t_ok"] - c["t_start"], 3), "expected": e, "found": found, "problems": problems})
            if not c["ok"] and c["expect_ok"]:
                rows[-1]["problems"].append("the call itself failed")
    # duplicates: an unclaimed line with the action and subject of an expectation
    exp_keys = {(r["expected"]["action"], r["expected"]["subject"]) for r in rows if r["expected"]}
    strays = [x for i, x in enumerate(fresh) if i not in claimed and x["parsed"]]
    for r in rows:
        if r["expected"]:
            k = (r["expected"]["action"], r["expected"]["subject"])
            dups = [x for x in strays if (x["parsed"]["action"], x["parsed"]["subject"]) == k]
            r["other_lines_same_action_subject"] = [{"machine": x["m"], "t": x["t"], "rid": x["parsed"]["rid"], "actor": x["parsed"]["actor"]} for x in dups]
            if dups:
                r["problems"].append(f"{len(dups)} more line(s) for the same action and subject, on {sorted({x['m'] for x in dups})}")
    failed = [r for r in rows if r["problems"]]
    by_action = collections.Counter((r["expected"] or {}).get("action", "?") for r in failed)
    total_by_action = collections.Counter((r["expected"] or {}).get("action", "?") for r in rows)
    print_table(rows)
    emit("SUMMARY", expected_lines=sum(1 for r in rows if r["expected"]), calls=len(calls), failed_expectations=len(failed),
         failed_by_action=dict(by_action), expectations_by_action=dict(total_by_action),
         audit_lines_in_run=len(fresh), unclaimed_lines=len(strays), unparsed_audit_lines=len(unparsed),
         lines_before_run=len(lines) - len(fresh))
    for x in strays[:50]:
        emit("UNCLAIMED", machine=x["m"], action=x["parsed"]["action"], subject=x["parsed"]["subject"], actor=x["parsed"]["actor"],
             outcome=x["parsed"]["outcome"])
    for x in unparsed[:20]:
        emit("UNPARSED", machine=x["m"], msg=x["msg"][:200])
    write_assets(st, rows, fresh, strays, unparsed)
    scan(fresh)
    verdict = not failed and not strays and not unparsed
    emit("RESULT", all_expectations_met=verdict, failed_actions=sorted(by_action))


def print_table(rows):
    print("\n| # | call | via | sent to | expected line | found on | delay s | problems |")
    for r in rows:
        e = r["expected"]
        f = r.get("found")
        exp = f"{e['action']} {e['subject']} {e['actor']} {e['outcome']}" if e else "-"
        fnd = f"{f['machine']}" if f else "none"
        dl = f["delay_after_success_s"] if f else ""
        print(f"| {r['n']} | {r['name']} | {r['via']} | {r['sent_to']} | {exp} | {fnd} | {dl} | {'; '.join(r['problems']) or 'ok'} |")


def write_assets(st, rows, fresh, strays, unparsed):
    os.makedirs(ASSETS, exist_ok=True)
    sen = sentinels()
    redacted = [0]

    def red(s):
        for _cat, _lbl, val in sen:
            for form in forms(val):
                f = form.decode("latin1") if isinstance(form, bytes) else form
                if f and f in s:
                    s = s.replace(f, "[REDACTED]")
                    redacted[0] += 1
        return s

    json.dump(rows, open(os.path.join(ASSETS, "actions.json"), "w"), indent=1, default=str)
    with open(os.path.join(ASSETS, "audit-lines.txt"), "w") as f:
        for x in sorted(fresh, key=lambda x: x["t"]):
            f.write(f"{x['m']} {time.strftime('%H:%M:%S', time.gmtime(x['t']))}.{int(x['t'] % 1 * 1000):03d} {red(x['msg'])}\n")
    emit("ASSETS", redactions=redacted[0], dir=ASSETS, audit_lines=len(fresh))


# ---- sentinel scan ----------------------------------------------------------------------------------------------
def sentinels():
    s = json.load(open(SECRETS_FILE))
    out = []
    for k, v in s["values"].items():
        out.append(("secret value", k, v.encode()))
    for k, v in s["keys"].items():
        out.append(("api key", k, v.encode()))
        parts = v.split(".")
        if len(parts) == 3 and len(parts[2]) >= 16:
            out.append(("api key", k + " secret part", parts[2].encode()))
    for k, v in s["joins"].items():
        out.append(("join token", k, v.encode()))
        try:
            b = join_bearer(v)
            out.append(("join token", k + " bearer", b.encode()))
            out.append(("join token", k + " bearer secret", b.split("_", 2)[-1].encode()))
        except Exception:
            pass
    return [x for x in out if len(x[2]) >= 16]


def _b64(data, urlsafe):
    return (base64.urlsafe_b64encode(data) if urlsafe else base64.b64encode(data)).rstrip(b"=")


def form_names(val):
    """The value as it is, in hex (both cases), base64 (3 alignments) and base64url (3 alignments)."""
    names = ["raw", "hex", "HEX"] + [f"{'b64url' if u else 'b64'}+{k}" for u in (False, True) for k in (0, 1, 2)]
    fs = [val, binascii.hexlify(val), binascii.hexlify(val).upper()]
    for u in (False, True):
        for k in (0, 1, 2):
            enc = _b64(b"\0" * k + val, u)
            lead = {0: 0, 1: 2, 2: 3}[k]
            rem = (k + len(val)) % 3
            trail = {0: 0, 1: 3, 2: 2}[rem]
            fs.append(enc[lead:len(enc) - trail] if trail else enc[lead:])
    return list(zip(names, fs))


def forms(val):
    return list(dict.fromkeys(f for _n, f in form_names(val) if len(f) >= 12))


def count_all(corpus, sen):
    """{(category, form): number of occurrences of any value of the category in that form}; counts only."""
    res = {}
    for cat, _lbl, val in sen:
        for name, f in form_names(val):
            if len(f) >= 12:
                res[(cat, name)] = res.get((cat, name), 0) + corpus.count(f)
    return res


def scan(fresh=None):
    sen = sentinels()
    if fresh is None:
        st = json.load(open(STATE))
        fresh = [x for x in audit_lines() if x["t"] >= st["run_start"]]
    corpora = {}
    for m in MACH:
        corpora[f"journal {m} (all units, whole journal)"] = open(JOURNAL.format(m=m), "rb").read()
    corpora["cluster events"] = open(os.path.join(WORK, f"sec042{TAG}-events.json"), "rb").read()
    corpora["daemon events"] = open(os.path.join(WORK, f"sec042{TAG}-local-events.json"), "rb").read()
    corpora["audit lines of the run"] = "\n".join(x["msg"] for x in fresh).encode()
    result, total = {}, 0
    for name, data in corpora.items():
        c = count_all(data, sen)
        n = sum(c.values())
        pem = len(re.findall(rb"PRIVATE KEY", data))
        total += n + pem
        result[name] = {"bytes": len(data), "hits": n, "private key headers": pem}
        emit("SCAN", corpus=name, bytes=len(data), hits=n, private_key_headers=pem)
    # planted positive: one value of each category in each form, appended in memory to a copy of two corpora
    planted = {}
    for corp in ("journal m1 (all units, whole journal)", "audit lines of the run"):
        base = corpora[corp]
        before_all = count_all(base, sen)
        for cat in ("secret value", "api key", "join token"):
            val = next(v for c, _l, v in sen if c == cat)
            for name, f in form_names(val):
                if len(f) < 12:
                    continue
                after = count_all(base + b"\nplanted " + f + b"\n", sen)[(cat, name)]
                planted[f"{corp} / {cat} / {name}"] = after - before_all[(cat, name)]
    ok = all(v >= 1 for v in planted.values())
    emit("PLANTED", forms=len(planted), found_in_all=ok, minimum=min(planted.values()), maximum=max(planted.values()))
    emit("SCAN_TOTAL", sentinel_values=len(sen), by_category=dict(collections.Counter(c for c, *_ in sen)), hits=total,
         private_keys_supplied=0, note="no private key was supplied; the generic PEM header search is the private key sentinel")
    os.makedirs(ASSETS, exist_ok=True)
    json.dump({"sentinel_values": len(sen), "by_category": dict(collections.Counter(c for c, *_ in sen)), "corpora": result,
               "planted": planted, "planted_all_found": ok, "total_hits": total}, open(os.path.join(ASSETS, "scan.json"), "w"), indent=1)


def export():
    """Raw assets: the event lists and the `nca` unit journal of the four machines (gzip), redacted of every sentinel first."""
    import gzip
    sen = sentinels()
    redacted = [0]

    def red(text):
        for _c, _l, val in sen:
            for form in forms(val):
                f = form.decode("latin1")
                if f in text:
                    text = text.replace(f, "[REDACTED]")
                    redacted[0] += 1
        return text

    os.makedirs(ASSETS, exist_ok=True)
    for src, dst in ((f"sec042{TAG}-events.json", "events.json"), (f"sec042{TAG}-local-events.json", "daemon-events.json")):
        open(os.path.join(ASSETS, dst), "w").write(red(json.dumps(json.load(open(os.path.join(WORK, src))), indent=1, sort_keys=True)))
    noisy = re.compile(r"openraft|::swim|reconciler|raft::|scheduler|usage|net::|proxy|wake")
    with gzip.open(os.path.join(ASSETS, "journal-nca-unit.txt.gz"), "wt") as f:
        for x in sorted(journal_lines(), key=lambda x: (x["m"], x["t"])):
            if noisy.search(x["msg"]):
                continue
            f.write(f"{x['m']} {time.strftime('%H:%M:%S', time.gmtime(x['t']))}.{int(x['t'] % 1 * 1000):03d} {red(x['msg'])}\n")
    emit("EXPORT", redactions=redacted[0], dir=ASSETS)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "run":
        run()
    elif cmd == "scan":
        analyse()
    elif cmd == "export":
        export()
    else:
        sys.exit("usage: check.py run|scan|export")
