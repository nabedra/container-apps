#!/usr/bin/env python3
"""PYCMP-002, live part: six provoked error codes on the Docker cluster, SDK against curl, request ids against a recording proxy.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3.11 live_check.py [--sdk SRC] [--out DIR] [--name LABEL]

Expectations are in expectations.md ("Live part"), written before the first run. Cluster: ``~/nca123/bin/live`` (controllers m1,
m2, m4, worker m3). The SDK client is attached to m2 through a recording proxy on this host (TLS terminating, forwards every
request with its headers and the real key to m2:7400 and returns the daemon's answer byte for byte; it logs status, the
X-Request-Id header and the body's request_id of every answer). The SDK's key is a copy of the real key whose CA is the proxy's.
The same request is replayed from the proxy's log with ``curl`` straight to m2:7400; its answer is the reference for code and
status. Keys are never printed or written to a committed file (the curl header file lives in the cluster's work directory, mode
0600, and is deleted at once).
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

ROOT = HERE.parents[4]
ap = argparse.ArgumentParser()
ap.add_argument("--sdk", default=os.environ.get("NCA_SDK_SRC") or str(ROOT / "sdk" / "python" / "src"))
ap.add_argument("--out", default=None)
ap.add_argument("--name", default="product")
ap.add_argument("--no-outage", action="store_true", help="harness smoke test only: skip L6 (the two controllers are not stopped)")
ARGS = ap.parse_args()
sys.path.insert(0, ARGS.sdk)
import endpoint as E  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402

ER = sys.modules["nabedra_container_apps.errors"]
OUT = Path(ARGS.out) if ARGS.out else None
LOG = open(OUT / "live.log", "w") if OUT and OUT.is_dir() else None
FAILS: list[str] = []
ROWS: list[dict] = []
M2 = live.ip_of("m2")
REGISTRY = f"{live.SUBNET}.29:5000"
IMAGE = f"{REGISTRY}/live/busybox:stable"
APP = "pycmp2-app"
MISSING = "pycmp2-missing"


def say(text: str = "") -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def check(passed, what: str, detail: str = "") -> bool:
    if not passed:
        FAILS.append(what + (f": {detail}" if detail else ""))
    say(f"{'ok  ' if passed else 'FAIL'} {what}" + (f"  [{detail}]" if detail else ""))
    return bool(passed)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def tree_hash() -> str:
    pkg = Path(nca.__file__).resolve().parent
    import hashlib
    h = hashlib.sha256()
    for path in sorted(pkg.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        h.update(str(path.relative_to(pkg)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


# -- keys ----------------------------------------------------------------------------------------------------------------
def meta_of(text: str) -> tuple[str, dict, str]:
    prefix, meta_part, secret = text.strip().split(".")
    return prefix, json.loads(base64.urlsafe_b64decode(meta_part + "=" * (-len(meta_part) % 4))), secret


class Recorder:
    """TLS-terminating, recording proxy in front of m2."""

    def __init__(self, cluster_id: str):
        self.ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.ep = E.Endpoint(cluster_id=cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.ep.start()
        self.keys: dict[str, str] = {}  # proxied key text -> real key text (memory only)
        self.answers: list[dict] = []
        self.lock = threading.Lock()

    def proxied(self, real: str) -> str:
        prefix, meta, secret = meta_of(real)
        meta["ca_certificate"] = self.ep.ca_pem
        part = base64.urlsafe_b64encode(json.dumps(meta, separators=(",", ":")).encode()).decode().rstrip("=")
        text = f"{prefix}.{part}.{secret}"
        self.keys[text] = real
        return text

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        auth = request.header("authorization") or ""
        bearer = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
        headers["Authorization"] = "Bearer " + self.keys.get(bearer, bearer)
        entry = dict(method=request.method, target=request.target, body=request.body, t_req=time.time(),
                     headers={k: v for k, v in headers.items() if k != "Authorization"})
        conn = http.client.HTTPSConnection(M2, live.ADMIN_PORT, context=self.ctx, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body or None, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        except OSError as error:
            entry.update(status=0, hdr_rid=None, body_rid=None, code=None, message=f"proxy: {type(error).__name__}", t_resp=time.time())
            with self.lock:
                self.answers.append(entry)
            return E.raw(b"", close=True)
        finally:
            conn.close()
        hdr_rid = next((v for k, v in back.items() if k.lower() == "x-request-id"), None)
        code = message = body_rid = None
        try:
            envelope = json.loads(body).get("error") if status >= 400 else None
            if isinstance(envelope, dict):
                code, message, body_rid = envelope.get("code"), envelope.get("message"), envelope.get("request_id")
        except (ValueError, AttributeError):
            pass
        entry.update(status=status, hdr_rid=hdr_rid, body_rid=body_rid, code=code, message=message, t_resp=time.time())
        with self.lock:
            self.answers.append(entry)
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)


def curl_replay(entry: dict, real_key: str, tag: str) -> dict:
    """The request of ``entry`` sent with curl straight to m2. Returns status, code, message, header id, body id."""
    work = Path(live.WORK)
    hdr_file = work / f"curl-{tag}.hdr"
    ca_file = work / "ca.pem"
    ca_file.write_text(live.ca_pem())
    fd = os.open(hdr_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"Authorization: Bearer {real_key}\n")
    out_hdr, out_body, in_body = work / f"curl-{tag}.out.hdr", work / f"curl-{tag}.out.body", work / f"curl-{tag}.in.body"
    cmd = ["curl", "-sS", "--max-time", "120", "--cacert", str(ca_file), "-X", entry["method"], "-H", f"@{hdr_file}",
           "-D", str(out_hdr), "-o", str(out_body), "-w", "%{http_code}"]
    for name, value in entry["headers"].items():
        if name.lower() in ("idempotency-key", "x-request-id", "user-agent"):
            continue
        cmd += ["-H", f"{name}: {value}"]
    if entry["method"] != "GET":
        cmd += ["-H", f"Idempotency-Key: curl-{tag}"]
    if entry["body"]:
        in_body.write_bytes(entry["body"])
        cmd += ["--data-binary", f"@{in_body}"]
    cmd.append(f"https://{M2}:{live.ADMIN_PORT}{entry['target']}")
    try:
        done = subprocess.run(cmd, capture_output=True, text=True)
        status = int(done.stdout.strip() or 0)
        headers = out_hdr.read_text(errors="replace").lower().splitlines() if out_hdr.exists() else []
        hdr_rid = next((line.split(":", 1)[1].strip() for line in headers if line.startswith("x-request-id:")), None)
        raw = out_body.read_bytes() if out_body.exists() else b""
        code = message = body_rid = None
        try:
            envelope = json.loads(raw).get("error") if status >= 400 else None
            if isinstance(envelope, dict):
                code, message, body_rid = envelope.get("code"), envelope.get("message"), envelope.get("request_id")
        except (ValueError, AttributeError):
            pass
        return dict(status=status, code=code, message=message, hdr_rid=hdr_rid, body_rid=body_rid, curl_exit=done.returncode)
    finally:
        for p in (hdr_file, out_hdr, out_body, in_body):
            try:
                p.unlink()
            except FileNotFoundError:
                pass


# -- cases ------------------------------------------------------------------------------------------------------------------
JOURNAL_IDS: list[tuple[str, str]] = []


def run_case(name, label, rec, key, call, expect_cls, expect_code, expect_status, prep=None):
    """``prep(client)`` runs on the new client before the measured call (its answers are not part of the case)."""
    cl = nca.Cluster(rec.ep.url, api_key=rec.proxied(key))
    if prep is not None:
        prep(cl)
    n0 = len(rec.answers)
    t0 = time.time()
    exc = result = None
    try:
        result = call(cl)
    except BaseException as error:  # noqa: BLE001
        exc = error
    t1 = time.time()
    cl.close()
    answers = list(rec.answers[n0:])  # every answer of the call, the handshake's (GET /v3/info) too: the SDK sends it first
    last = answers[-1] if answers else None
    ref = curl_replay(last, key, name) if last else None
    obs_cls = type(exc).__name__ if exc is not None else "(returned)"
    row = dict(case=name, call=label, route=last and f"{last['method']} {last['target'].split('?')[0]}", expected_class=expect_cls, observed_class=obs_cls, expected_code=expect_code,
               expected_status=expect_status, exc_code=getattr(exc, "code", None), exc_status=getattr(exc, "status", None),
               exc_request_id=getattr(exc, "request_id", None), exc_message=getattr(exc, "message", None),
               answers_seen_by_proxy=len(answers), proxy_status=last and last["status"], proxy_hdr_id=last and last["hdr_rid"],
               proxy_body_id=last and last["body_rid"], proxy_message=last and last["message"],
               curl_status=ref and ref["status"], curl_code=ref and ref["code"], curl_hdr_id=ref and ref["hdr_rid"],
               curl_body_id=ref and ref["body_rid"], elapsed_s=round(t1 - t0, 1), load=load(), t_req=last and round(last["t_req"], 3),
               t_resp=last and round(last["t_resp"], 3))
    ROWS.append(row)
    say(f"CASE {name}: {label}: the last answer was to {row['route']}; raised {obs_cls} code={row['exc_code']} status={row['exc_status']} rid={row['exc_request_id']}; "
        f"proxy answers {len(answers)}, last {row['proxy_status']} hdr-id {row['proxy_hdr_id']} body-id {row['proxy_body_id']}; "
        f"curl {row['curl_status']} {row['curl_code']} hdr-id {row['curl_hdr_id']} body-id {row['curl_body_id']}; "
        f"{row['elapsed_s']} s; load {row['load']}")
    for a in answers:
        if a["hdr_rid"]:
            JOURNAL_IDS.append((name, a["hdr_rid"]))
    if ref and ref["hdr_rid"]:
        JOURNAL_IDS.append((name + " (curl)", ref["hdr_rid"]))
    if expect_cls is None:  # reported only
        return row
    check(exc is not None and type(exc) is getattr(ER, expect_cls) and type(exc).__module__ == "nabedra_container_apps.errors",
          f"{name}: the SDK raises exactly {expect_cls}", f"raised {obs_cls}: {row['exc_message']}")
    check(ref is not None and ref["status"] == expect_status and ref["code"] == expect_code,
          f"{name}: curl gets {expect_status} {expect_code}", f"curl {ref and ref['status']} {ref and ref['code']}")
    check(exc is not None and ref is not None and row["exc_code"] == ref["code"] and row["exc_status"] == ref["status"],
          f"{name}: exception code and status equal curl's", f"{row['exc_code']} {row['exc_status']} vs {ref and ref['code']} {ref and ref['status']}")
    check(last is not None and row["proxy_hdr_id"] and row["proxy_hdr_id"] == row["proxy_body_id"] == row["exc_request_id"],
          f"{name}: the exception's request_id equals the header id and the body id of the answer the proxy logged",
          f"exception {row['exc_request_id']} header {row['proxy_hdr_id']} body {row['proxy_body_id']}")
    check(last is not None and row["exc_message"] == row["proxy_message"], f"{name}: the exception's message equals the answer's",
          f"{row['exc_message']!r} vs {row['proxy_message']!r}")
    ids = [a["hdr_rid"] for a in answers]
    check(len(ids) == len(set(ids)), f"{name}: the {len(ids)} answer(s) of the call have distinct ids")
    if ref:
        say(f"     info: curl's own ids: header {ref['hdr_rid']}, body {ref['body_rid']}; header==body {ref['hdr_rid'] == ref['body_rid']}; "
            f"differs from the SDK's {ref['hdr_rid'] != row['exc_request_id']}")
    return row


def outage(rec, direct, real) -> None:
    """L6: m1 and m4 stopped, the client attached to m2, which stays up. The daemons are started again at the end."""
    try:
        live.mx("m1", "systemctl", "stop", "nca")
        live.mx("m4", "systemctl", "stop", "nca")
        say("L6: systemctl stop nca on m1 and m4 (m2 stays up)")
        seen = None
        for _ in range(40):
            try:
                seen = direct.status().quorum_available
            except Exception as error:  # noqa: BLE001
                seen = type(error).__name__
            if seen is False:
                break
            time.sleep(2)
        say(f"L6: quorum_available as m2 reports it: {seen}")
        run_case("L6a", "apps.start (repeatable write) with 2 of 3 controllers stopped", rec, real, lambda c: c.apps.start(APP),
                 "UnavailableError", "unavailable", 503)
        run_case("L6b", "apps.restart (non-repeatable write) with 2 of 3 controllers stopped", rec, real,
                 lambda c: c.apps.restart(APP), "UnavailableError", "unavailable", 503)
        row = run_case("L6c", "(reported) apps.get (read) with 2 of 3 controllers stopped", rec, real,
                       lambda c: c.apps.get(APP), None, None, None)
        if row["curl_status"] and row["curl_status"] >= 400:
            want = {"unavailable": "UnavailableError"}.get(row["curl_code"])
            say(f"L6c: curl answered {row['curl_status']} {row['curl_code']}; SDK raised {row['observed_class']} (class for that code: {want})")
            check(want is None or row["observed_class"] == want, "L6c: the read's class follows curl's code")
        else:
            say(f"L6c: curl answered {row['curl_status']}: the read succeeds without a quorum; the SDK returned: {row['observed_class']}")
    finally:
        live.mx("m1", "systemctl", "start", "nca", check=False)
        live.mx("m4", "systemctl", "start", "nca", check=False)
        say("L6: systemctl start nca on m1 and m4")


def main() -> int:
    say(f"PYCMP-002 live part ({ARGS.name}); python {sys.version.split()[0]}; sdk {nca.__version__} tree sha256 {tree_hash()}")
    say(f"load at the start: {load()}; uptime: {os.popen('uptime').read().strip()}")
    binary = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    say(f"binary on m1 sha256 {binary[:16]}; version {live.mx('m1', 'nca', '--version').strip()}")
    real = live.api_key()
    _p, meta, _s = meta_of(real)
    direct = nca.Cluster(f"https://{M2}:{live.ADMIN_PORT}", api_key=real)
    st = direct.status()
    say(f"cluster: voters {len(st.voter_ids)}, leader {st.leader_id}, quorum {st.quorum_available}, machines {st.machine_count}; client attached to m2 ({M2})")
    check(len(st.voter_ids) == 3 and st.leader_id and st.quorum_available, "preflight: 3 voters, a leader, quorum")
    rec = Recorder(meta["cluster_id"])
    start = time.time()

    # -- fixtures (made with the direct admin client; not cases) ------------------------------------------------------------
    direct.deploy(nca.App(APP, image=IMAGE, scale=0, reserved_cpu=0.1, reserved_memory="32Mi")).wait_ready(timeout="2m")
    direct.deploy(nca.App(APP, image=IMAGE, scale=0, reserved_cpu=0.1, reserved_memory="32Mi",
                          labels={"pycmp2": ARGS.name})).wait_ready(timeout="2m")
    version = direct._transport.request("GET", f"/v3/apps/{APP}")["version"]
    stale = version - 1  # the app's own version is the precondition (status.py: "Conditional operations use the fetched resource's own version")
    check(version >= 2 and stale >= 1, "fixture: the app was changed at least once, so version - 1 is stale", f"version {version}, stale {stale}")
    read_key = direct.tokens.create(scope="read", expires_in="2h")
    dead = direct.tokens.create(scope="read", expires_in="2h")
    direct.tokens.revoke(dead.id)
    later = direct.tokens.create(scope="read", expires_in="2h")  # revoked in the middle of a session (L1b)
    dead_key, read_key_text = dead.value, read_key.value
    state_before = dict(app=json.dumps(direct._transport.request("GET", f"/v3/apps/{APP}"), sort_keys=True),
                        revision=direct.status().revision)
    say(f"fixtures: app {APP} (scale 0) deployed twice; a read key; a key issued and revoked; cluster revision {state_before['revision']}")
    live.wait_until("the revoked key is refused", lambda: curl_replay(
        dict(method="GET", target=f"/v3/apps/{APP}", body=b"", headers={}), dead_key, "probe")["status"] == 401, 30, 1)

    # -- L1..L5 and L7: all three controllers up --------------------------------------------------------------------------------
    run_case("L1a", "apps.get with a key revoked before the client's first call (the handshake GET /v3/info is the answer)", rec,
             dead_key, lambda c: c.apps.get(APP), "AuthenticationError", "unauthenticated", 401)

    def revoke_later(cl):
        cl.apps.get(APP)  # the handshake and one call succeed with the key
        direct.tokens.revoke(later.id)
        live.wait_until("the key revoked in the session is refused", lambda: curl_replay(
            dict(method="GET", target=f"/v3/apps/{APP}", body=b"", headers={}), later.value, "probe2")["status"] == 401, 30, 1)

    run_case("L1b", "apps.get with a key revoked in the middle of the client's session (the answer is that of GET /v3/apps/{id})",
             rec, later.value, lambda c: c.apps.get(APP), "AuthenticationError", "unauthenticated", 401, prep=revoke_later)
    run_case("L2", "apps.restart with a read key", rec, read_key_text, lambda c: c.apps.restart(APP),
             "ForbiddenError", "forbidden", 403)
    run_case("L3", "apps.get of an app that does not exist", rec, real, lambda c: c.apps.get(MISSING),
             "NotFoundError", "not_found", 404)
    run_case("L4", "apps.remove with a stale if_version", rec, real, lambda c: c.apps.remove(APP, if_version=stale),
             "ConflictError", "conflict", 409)
    run_case("L5", "cluster.deploy of an image tag the registry does not have", rec, real,
             lambda c: c.deploy(nca.App("pycmp2-bad", image=f"{REGISTRY}/live/busybox:pycmp2-no-such-tag", scale=0,
                                        reserved_cpu=0.1, reserved_memory="32Mi")),
             "ValidationError", "invalid", 400)
    run_case("L7", "(extra) apps.logs of an app that does not exist: the error that opens a stream", rec, real,
             lambda c: list(c.apps.logs(MISSING)), "NotFoundError", "not_found", 404)

    # -- L6: m1 and m4 stopped, client attached to m2 -----------------------------------------------------------------------------
    if ARGS.no_outage:
        say("L6 skipped (--no-outage: harness smoke test)")
    else:
        outage(rec, direct, real)
    d2 = nca.Cluster(f"https://{M2}:{live.ADMIN_PORT}", api_key=real)

    def settled():
        s = d2.status()
        ms = d2.machines.list()
        return len(ms) == 4 and all(m.state == "active" for m in ms) and len(s.voter_ids) == 3 and s.leader_id and s.quorum_available

    live.wait_until("cluster settled after L6", settled, 300, 3)
    after = dict(app=json.dumps(d2._transport.request("GET", f"/v3/apps/{APP}"), sort_keys=True), revision=d2.status().revision)
    check(after["app"] == state_before["app"], "no case changed the app")
    say(f"cluster revision before {state_before['revision']} after {after['revision']}")
    try:
        d2.apps.get("pycmp2-bad")
        check(False, "the refused deploy of L5 committed nothing")
    except ER.NotFoundError:
        check(True, "the refused deploy of L5 committed nothing")

    # -- the request ids in the daemons' journals (reported) ------------------------------------------------------------------------
    found: dict[str, list[str]] = {}
    for m in ("m1", "m2", "m4"):
        text = live.mx(m, "journalctl", "-u", "nca", "--since", f"@{int(start) - 5}", "--no-pager", check=False)
        for name, rid in JOURNAL_IDS:
            if rid in text:
                found.setdefault(rid, []).append(m)
    say(f"journals of m1, m2, m4: {len(found)} of {len(JOURNAL_IDS)} request ids named in the daemons' logs")
    # cleanup of fixtures (the cluster is removed anyway)
    try:
        d2.tokens.revoke(read_key.id)
    except Exception:  # noqa: BLE001
        pass
    d2.close()
    direct.close()

    if OUT and OUT.is_dir():
        with open(OUT / "live_table.tsv", "w") as f:
            keys = list(ROWS[0])
            f.write("\t".join(keys) + "\tdaemon_logged_ids\n")
            for r in ROWS:
                ids = [rid for n, rid in JOURNAL_IDS if n == r["case"] and rid in found]
                f.write("\t".join(str(r[k]) for k in keys) + f"\t{len(ids)}\n")
    say(f"load at the end: {load()}; uptime: {os.popen('uptime').read().strip()}")
    say(f"{'PASS' if not FAILS else 'FAIL'}: {len(FAILS)} failing")
    for item in FAILS:
        say(f"  FAILED: {item}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
