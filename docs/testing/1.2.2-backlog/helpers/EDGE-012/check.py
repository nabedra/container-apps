#!/usr/bin/env python3
"""EDGE-012: dangling references are refused (live cluster of 3 controllers and 1 worker, admin API v3).

    LIVE_PREFIX=nca-bl-edge012 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t4 python3 check.py [--out DIR] [--control]

The documents are in ``corpus.py``; the expectations and the definitions (written before the run) are in ``expectations.md``.
Exit 0 when every expectation holds. Never prints a secret value: every value is made up for the run and only names are logged.
``--control`` runs the same check against the build without the secret check and adds the observation C1 (the pods of the
accepted app).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import secrets as pysecrets
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from corpus import READS, app, cases, handler_job, kinds_of, target  # noqa: E402
from lib import (CONTROLLERS, IMAGE, Raw, Snap, changed, cli, dangling_api, dangling_stored, declarations_all, errors,  # noqa: E402
                 idem_delta, jdump, live, nca, sdk, secret_names_in, settled, wait_until)

parser = argparse.ArgumentParser()
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "EDGE-012" / "run"))
parser.add_argument("--control", action="store_true")
parser.add_argument("--only", default="", help="comma-separated case ids: run only these cases (no facts, image or in-document sections)")
ARGS = parser.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

FAILURES: list[str] = []
CHECKS = [0]
LOCK = threading.Lock()
VALUES: list[str] = []  # the secret values made up for this run: only used to scan the evidence for them
ROWS: list[dict] = []  # one row per send of a document that names a missing reference
TWINS: list[dict] = []
CL: dict = {}  # one SDK client per controller
LEADER = [None]
LC = [None]  # the client of the leader
_ERR = re.compile(r"^error: (\w+): (.*?)(?: \(request (\S+)\))?\s*$", re.S)


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def check(eid, name, cond, detail=""):
    CHECKS[0] += 1
    say("CHECK", id=eid, name=name, ok=bool(cond), detail=str(detail)[:700])
    if not cond:
        with LOCK:
            FAILURES.append(f"{eid} {name}: {str(detail)[:300]}")
    return bool(cond)


def load1():
    return open("/proc/loadavg").read().split()[0]


def made_up():
    v = "e012-" + pysecrets.token_hex(8)
    VALUES.append(v)
    return v


def mname(machine_id):
    return f"m{int(machine_id)}"


def role_order():
    """Leader first, then the two followers."""
    st = CL["m1"].status()
    leader = mname(st.leader_id)
    LEADER[0], LC[0] = leader, CL[leader]
    return [leader] + [m for m in CONTROLLERS if m != leader]


def app_ready(c, i):
    try:
        return c.apps.status(i).state == "ready"
    except errors.ContainerAppsError:
        return False


def body_of(doc, dry_run=False):
    return {"resources": kinds_of(doc), "refresh_images": False, "dry_run": dry_run, "adopt": []}


# --------------------------------------------------------------------------------------------------------------- one send
def send(transport, machine, doc, dry_run=False):
    """One ``POST /v3/deploy`` of ``doc`` through one transport on one controller. Returns a dict with ``ok`` (accepted)."""
    r = dict(transport=transport, machine=machine, ok=None, exc=None, status=None, code=None, message=None, path=None, rc=None)
    t0 = time.time()
    if transport == "sdk":
        try:
            CL[machine].deploy(*doc, dry_run=dry_run)
            r.update(ok=True, status=200)
        except errors.ContainerAppsError as e:
            r.update(ok=False, exc=type(e).__name__, status=e.status, code=e.code, message=e.message, path=getattr(e, "path", None))
    elif transport == "raw":
        c = Raw(machine).connect()
        try:
            status, body, _, _ = c.call("POST", "/v3/deploy", body_of(doc, dry_run))
        finally:
            c.close()
        err = body.get("error", {}) if isinstance(body, dict) else {}
        r.update(ok=status == 200, status=status, code=err.get("code"), message=err.get("message"), path=err.get("path"))
    else:
        rc, out, err = cli(machine, "deploy", "-f", "-", *(["--dry-run"] if dry_run else []), stdin=json.dumps({"resources": kinds_of(doc)}))
        m = _ERR.match(err.strip())
        r.update(ok=rc == 0, rc=rc, status=None if rc == 0 else 1, code=m.group(1) if m else None,
                 message=m.group(2) if m else err.strip()[:300])
        r["path"] = None
    r["secs"] = round(time.time() - t0, 3)
    return r


def is_invalid(r):
    if r["transport"] == "sdk":
        return r["exc"] == "ValidationError" and r["status"] == 400 and r["code"] == "invalid"
    if r["transport"] == "raw":
        return r["status"] == 400 and r["code"] == "invalid"
    return r["rc"] == 1 and r["code"] == "invalid"


class Series:
    """A run of sends compared on the chain: the dump after one is the dump before the next (nothing else is sent in between)."""

    def __init__(self):
        self.snap = settled(LC[0])
        check("E-dump", "the first dump of the series is settled (two equal dumps 3 s apart)", getattr(self.snap, "ok", False))

    def resettle(self, tag):
        self.snap = settled(LC[0])
        check("E-dump", f"{tag}: the dump is settled (two equal dumps 3 s apart)", getattr(self.snap, "ok", False))


def refuse(series, case, transport, machine, doc, dry_run=False, tag=""):
    """One send of a document with a dangling reference and the checks R1 to R7."""
    before = series.snap
    r = send(transport, machine, doc, dry_run=dry_run)
    after = Snap(LC[0])
    api_ch, tab_ch = before.diff(after)
    idem = idem_delta(before.stored, after.stored)
    series.snap = after
    label = f"{case.id}{tag} {transport}@{machine}"
    msg = str(r["message"])
    r1 = check(case.id, f"{label}: not accepted", not r["ok"], f"status={r['status']} rc={r['rc']}")
    r2 = check(case.id, f"{label}: answer is invalid", is_invalid(r),
               f"exc={r['exc']} status={r['status']} code={r['code']} rc={r['rc']} msg={msg[:200]}")
    r3 = check(case.id, f"{label}: the message contains the missing name {case.names}", any(n in msg for n in case.names), msg[:240])
    if case.path is not None:
        want = case.path
        got = (want in msg) if transport == "cli" else (r["path"] == want)
    else:
        got = case.path_has in str(r["path"]) or case.path_has in msg
    r4 = check(case.id, f"{label}: the referring field is named ({case.path or case.path_has})", got, f"path={r['path']} msg={msg[:200]}")
    r5 = check(case.id, f"{label}: API state identical before and after", not api_ch, api_ch[:8])
    r6 = check(case.id, f"{label}: stored state identical before and after on m1, m2 and m4", not tab_ch, tab_ch)
    exist = [i for i in case.new_ids if any(f"{k}/{i}" in after.api for k in ("apps", "jobs", "webhooks"))]
    r7 = check(case.id, f"{label}: nothing of the document exists afterwards", not exist, exist)
    ROWS.append(dict(case=case.id, kind=case.kind, tag=tag, transport=transport, controller=machine, leader=LEADER[0], dry_run=dry_run,
                     accepted=bool(r["ok"]), status=r["status"], code=r["code"], rc=r["rc"], path=r["path"], secs=r["secs"],
                     load1=load1(), api_keys_changed=len(api_ch), tables_changed=json.dumps(tab_ch),
                     idempotency_rows_added=json.dumps(idem), r=[int(x) for x in (r1, r2, r3, r4, r5, r6, r7)], message=msg[:240]))
    return r


# ---------------------------------------------------------------------------------------------------------------- twin
def set_secret(name):
    LC[0].secrets.set(name, made_up())


def resolve(case):
    steps = []
    for step in case.resolve:
        if step[0] == "secret":
            set_secret(step[1])
            steps.append(f"secret {step[1]} set")
        elif step[0] == "deploy":
            decl = step[1]()
            LC[0].deploy(*decl)
            steps.append("deployed " + ",".join(d.id for d in decl))
        elif step[0] == "handler":
            if "d12vh" not in {j.id for j in LC[0].jobs.list()}:
                LC[0].deploy(handler_job())
            steps.append("volume handler d12vh deployed")
    return steps


_COLL = {"apps": lambda c, i: c.apps.get(i), "jobs": lambda c, i: c.jobs.get(i), "webhooks": lambda c, i: c.webhooks.get(i)}
_OF = {nca.App: "apps", nca.Job: "jobs", nca.Webhook: "webhooks"}


def exists(coll, ident):
    try:
        _COLL[coll](LC[0], ident)
        return True
    except errors.NotFoundError:
        return False


def twin(series, case, idx, doc):
    """The same document after the reference resolves: T1 to T5."""
    steps = resolve(case)
    series.resettle(f"{case.id} twin after {steps}")
    rev0 = int(series.snap.api["status/revision"])
    transport = ["sdk", "raw", "cli"][idx % 3]
    if transport == "cli" and not case.cli:
        transport = "sdk"
    machine = [LEADER[0]] + [m for m in CONTROLLERS if m != LEADER[0]]
    machine = machine[(idx + 1) % 3]
    r = send(transport, machine, doc)
    check(case.id, f"twin {transport}@{machine}: accepted", r["ok"], f"status={r['status']} code={r['code']} msg={str(r['message'])[:200]}")
    rev1 = LC[0].status().revision
    check(case.id, f"twin: the cluster revision rose by exactly 1 ({rev0} to {rev1})", rev1 == rev0 + 1, f"{rev0} {rev1}")
    for res in doc:
        coll = _OF[type(res)]
        check(case.id, f"twin: {coll[:-1]} {res.id} exists", exists(coll, res.id))
    for coll, ident, name in case.refs:
        try:
            spec = jdump(_COLL[coll](LC[0], ident).to_dict())
        except errors.NotFoundError:
            spec = ""
        check(case.id, f"twin: the declaration of {ident} names {name}", name in spec)
    if case.ready:
        ok = wait_until("ready", lambda: app_ready(LC[0], case.ready), 180)
        check(case.id, f"twin: app {case.ready} is ready within 180 s", ok, LC[0].apps.status(case.ready).state)
    dang = dangling_api(LC[0])
    check(case.id, "twin: no declaration in the API names a missing secret or app", not dang, dang[:6])
    TWINS.append(dict(case=case.id, steps=steps, transport=transport, controller=machine, accepted=bool(r["ok"]), revision_before=rev0,
                      revision_after=rev1, load1=load1()))
    series.resettle(f"{case.id} after twin")


# ---------------------------------------------------------------------------------------------------------------- C1
def observe_pods(case, r):
    """The app of a document that the build accepted although its secret is missing: do its pods start?"""
    ident = case.ready
    t0 = time.monotonic()
    states = []
    while time.monotonic() - t0 < 60:
        try:
            st = LC[0].apps.status(ident)
            pods = LC[0].apps.pods(ident)
            states = [(p.state, str(getattr(p, "message", ""))[:160]) for p in pods]
            if st.ready_pods:
                break
        except errors.ContainerAppsError:
            pass
        time.sleep(3)
    st = LC[0].apps.status(ident)
    pods = LC[0].apps.pods(ident)
    desc = [dict(state=p.state, message=str(getattr(p, "message", ""))[:200]) for p in pods]
    say("C1", app=ident, status_state=st.state, status_message=str(st.message)[:240], ready=st.ready_pods, running=st.running_pods,
        pods=desc, waited=round(time.monotonic() - t0))
    check("C1", f"{ident} was accepted with a missing secret and has no ready pod after the wait", st.ready_pods == 0 and bool(desc),
          f"ready={st.ready_pods} state={st.state} pods={desc}")
    check("C1", f"{ident}: no pod is running or ready, and a pod is failed or carries a message",
          bool(desc) and all(p["state"] not in ("running", "ready") for p in desc) and any(p["state"] == "failed" or p["message"] not in ("", "None") for p in desc),
          desc)
    (OUT / "c1-pods.json").write_text(json.dumps(dict(app=ident, status=st.state, message=st.message, pods=desc), indent=1, default=str))
    LC[0].apps.remove(ident)
    wait_until("removed", lambda: not exists("apps", ident), 60)


# ---------------------------------------------------------------------------------------------------------------- one case
def run_case(series, case, idx, order, phase="both"):
    """``phase`` ``refuse`` sends the document, ``twin`` resolves it and sends it again, ``both`` does the two in a row."""
    if phase == "twin":
        twin(series, case, idx, case.doc())
        return
    say("CASE", id=case.id, kind=case.kind, title=case.title, load1=load1())
    if case.pre:
        pre = case.pre()
        have = {s.id for s in LC[0].secrets.list()}
        for res in pre:
            for name in secret_names_in(res.to_dict()):
                if name not in have:
                    set_secret(name)
        LC[0].deploy(*pre)
        series.resettle(f"{case.id} pre-existing {[p.id for p in pre]}")
    doc = case.doc()
    accepted = None
    for m in order:
        r = refuse(series, case, "sdk", m, doc)
        accepted = accepted or (r["ok"] and r)
    r = refuse(series, case, "raw", order[idx % 3], doc, tag="")
    if case.cli:
        for m in order:
            refuse(series, case, "cli", m, doc)
    if case.id == "D01":
        refuse(series, case, "raw", order[0], doc, dry_run=True, tag=" (dry run)")
    if accepted and case.ready:
        observe_pods(case, accepted)
        series.resettle(f"{case.id} after the observation of the pods")
    if phase == "both":
        twin(series, case, idx, doc)


def sec_facts(series):
    """D19: the source of a connection is the workload that declares ``connects_to``: nothing else can name one."""
    say("CASE", id="D19", kind="connection-source", title="no document can name a source", load1=load1())
    probes = [
        ("kind connection", "POST", "/v3/deploy", {"resources": [{"kind": "connection", "spec": {"id": "d19", "source": "a", "target": "b"}}]},
         400, "invalid", "resources[0].kind"),
        ("source field on an app", "POST", "/v3/deploy",
         {"resources": [{"kind": "app", "spec": {**kinds_of([app("d19a")])[0]["spec"], "source": "d19x"}}]}, 400, "invalid",
         "resources[0].source"),
        ("GET connections", "GET", "/v3/connections", None, 404, "not_found", None),
        ("POST connections", "POST", "/v3/connections", {"source": "a", "target": "b"}, 404, "not_found", None),
    ]
    for name, method, path, body, status, code, epath in probes:
        before = series.snap
        c = Raw(LEADER[0]).connect()
        try:
            s, b, _, _ = c.call(method, path, body)
        finally:
            c.close()
        after = Snap(LC[0])
        series.snap = after
        err = b.get("error", {}) if isinstance(b, dict) else {}
        api_ch, tab_ch = before.diff(after)
        check("D19", f"{name}: {status} {code}", s == status and err.get("code") == code, f"{s} {err}")
        if epath:
            check("D19", f"{name}: path {epath}", err.get("path") == epath, err.get("path"))
        check("D19", f"{name}: state identical", not api_ch and not tab_ch, (api_ch[:6], tab_ch))
        ROWS.append(dict(case="D19", kind="connection-source", tag=f" ({name})", transport="raw", controller=LEADER[0], leader=LEADER[0],
                         dry_run=False, accepted=s == 200, status=s, code=err.get("code"), rc=None, path=err.get("path"), secs=None,
                         load1=load1(), api_keys_changed=len(api_ch), tables_changed=json.dumps(tab_ch), idempotency_rows_added="{}",
                         r=[], message=str(err.get("message"))[:240]))


def sec_image(series, idx):
    """I1, I2: an image is not a reference."""
    say("CASE", id="I", kind="image", title="an image is not a reference", load1=load1())
    c = LC[0]
    logins = [a.id for a in c.apps.list() if isinstance(c.apps.get(a.id).image, nca.PrivateImage)]
    check("I1", "a login exists in the cluster for the registry host of the fixture image (app d20a)", "d20a" in logins, logins)
    series.resettle("I1 before")
    rev0 = int(series.snap.api["status/revision"])
    doc = [app("i1a")]
    r = send("sdk", LEADER[0], doc)
    check("I1", "plain image on the host of a declared login: accepted", r["ok"], f"{r['code']} {str(r['message'])[:200]}")
    check("I1", "the cluster revision rose by exactly 1", c.status().revision == rev0 + 1, f"{rev0} {c.status().revision}")
    check("I1", "the app i1a exists and its image is the plain string", exists("apps", "i1a") and isinstance(c.apps.get("i1a").image, str))
    series.resettle("I1 after")
    doc2 = [app("i2a", image="nosuchregistry.example.test/acme/web:1")]
    for tr, m in (("sdk", LEADER[0]), ("raw", [x for x in CONTROLLERS if x != LEADER[0]][0])):
        before = series.snap
        r = send(tr, m, doc2)
        after = Snap(LC[0])
        series.snap = after
        api_ch, tab_ch = before.diff(after)
        msg = str(r["message"]).lower()
        check("I2", f"{tr}@{m}: an image on an unknown host is refused as 503 unavailable, not as a missing login",
              not r["ok"] and r["status"] == 503 and r["code"] == "unavailable", f"{r['status']} {r['code']} {msg[:200]}")
        check("I2", f"{tr}@{m}: the message names no login, credential or secret",
              not any(w in msg for w in ("login", "credential", "secret")), msg[:200])
        check("I2", f"{tr}@{m}: state identical, i2a not created", not api_ch and not tab_ch and "apps/i2a" not in after.api,
              (api_ch[:6], tab_ch))
        ROWS.append(dict(case="I2", kind="image", tag="", transport=tr, controller=m, leader=LEADER[0], dry_run=False,
                         accepted=bool(r["ok"]), status=r["status"], code=r["code"], rc=None, path=r["path"], secs=r["secs"],
                         load1=load1(), api_keys_changed=len(api_ch), tables_changed=json.dumps(tab_ch),
                         idempotency_rows_added="{}", r=[], message=str(r["message"])[:240]))


def sec_indoc(series):
    """D22: the target is declared in the same document as its source: the state the document would leave resolves."""
    say("CASE", id="D22", kind="extra", title="source and target in one document", load1=load1())
    series.resettle("D22 before")
    rev0 = int(series.snap.api["status/revision"])
    doc = [app("d22s", connects_to=["d22t"]), target("d22t")]
    r = send("sdk", LEADER[0], doc)
    check("D22", "source and target in one document: accepted", r["ok"], f"{r['code']} {str(r['message'])[:200]}")
    check("D22", "the cluster revision rose by exactly 1", LC[0].status().revision == rev0 + 1, f"{rev0}")
    check("D22", "the target lists the source", "d22s" in [s.id for s in LC[0].apps.sources("d22t")],
          [(s.kind, s.id) for s in LC[0].apps.sources("d22t")])
    series.resettle("D22 after")


# ------------------------------------------------------------------------------------------------------------------ main
def main():
    for m in CONTROLLERS:
        CL[m] = sdk(m)
    order = role_order()
    say("ROLES", leader=order[0], followers=order[1:], control=ARGS.control, load1=load1())
    c = LC[0]
    st = c.status()
    check("E1", "4 active machines, 3 voters, a leader, a quorum",
          len(c.machines.list()) == 4 and all(m.state == "active" for m in c.machines.list()) and len(st.voter_ids) == 3 and st.quorum_available,
          f"voters {st.voter_ids} leader {st.leader_id}")
    series = Series()
    cs = cases()
    only = [x for x in ARGS.only.split(",") if x]
    check("E2", "the corpus has at least 12 documents", len(cs) >= 12, len(cs))
    first = [x for x in cs if not x.last and (not only or x.id in only)]
    last = [x for x in cs if x.last and (not only or x.id in only)]
    idx = 0
    for case in first:
        run_case(series, case, idx, order)
        idx += 1
        if case.id == "D20" and not only:
            sec_image(series, idx)
    if not only:
        sec_facts(series)
        sec_indoc(series)
    # The cases of the volume handler: every document is sent before the handler is deployed (by the first twin).
    for k, case in enumerate(last):
        run_case(series, case, idx + k, order, phase="refuse")
    for k, case in enumerate(last):
        run_case(series, case, idx + k, order, phase="twin")
    # the end: nothing dangles in any controller
    got, equal = declarations_all(30)
    check("E-end", "the stored declarations of m1, m2 and m4 are equal", equal)
    for m in CONTROLLERS:
        dang = dangling_stored(got[m])
        check("E-end", f"{m}: no stored declaration names a missing secret or app", not dang, dang[:6])
    dang = dangling_api(c)
    check("E-end", "the API holds no declaration that names a missing secret or app", not dang, dang[:6])


try:
    main()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    FAILURES.append(f"harness: {e!r}")
finally:
    with (OUT / "refusals.tsv").open("w", newline="") as f:
        cols = ["case", "kind", "tag", "transport", "controller", "leader", "dry_run", "accepted", "status", "code", "rc", "path", "secs",
                "load1", "api_keys_changed", "tables_changed", "idempotency_rows_added", "r", "message"]
        w = csv.DictWriter(f, cols, delimiter="\t", extrasaction="ignore")
        w.writeheader()
        for row in ROWS:
            w.writerow({**row, "r": "".join(map(str, row.get("r", [])))})
    (OUT / "twins.json").write_text(json.dumps(TWINS, indent=1))
    leaked = [p.name for p in OUT.iterdir() if p.is_file() and any(v in p.read_text(errors="replace") for v in VALUES)]
    check("E-scan", "no made-up secret value is in any output file", not leaked, leaked)
    n = len(ROWS)
    summary = dict(control=ARGS.control, checks=CHECKS[0], failures=len(FAILURES), sends=n, accepted=sum(1 for r in ROWS if r["accepted"]),
                   idempotency_rows=sum(sum(json.loads(r["idempotency_rows_added"]).values()) for r in ROWS if r["idempotency_rows_added"]))
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
    for f in FAILURES[:60]:
        print("FAILED", f)
    print(("PASS" if not FAILURES else "FAIL") + f": {len(FAILURES)} failures of {CHECKS[0]} expectations")
    sys.exit(1 if FAILURES else 0)
