#!/usr/bin/env python3
"""EDGE-011: names outside the allowed alphabet or length are refused (live cluster of 3 controllers and 1 worker, admin API v3).

    LIVE_PREFIX=nca-bl-edge011 LIVE_SUBNET_PREFIX=172.31.235 LIVE_CLONE=t python3 check.py [--out DIR] [--control]

The expectations and definitions (written before the run) are in ``expectations.md``. Exit 0 when every expectation holds. Every secret
value is made up for the run and never logged; only names are. ``--control`` is the run against the build that keeps the last of two
duplicates (the same checks).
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
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib import (CONTROLLERS, IMAGE, KW, Raw, Snap, cli, errors, idem_delta, jdump, live, nca, sdk, settled,  # noqa: E402
                 wait_until)

parser = argparse.ArgumentParser()
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "EDGE-011" / "run"))
parser.add_argument("--control", action="store_true")
parser.add_argument("--only", default="", help="comma-separated duplicate documents to run alone (D1..D5): no accepted, refused or live part")
ARGS = parser.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

FAILURES: list[str] = []
CHECKS = [0]
LOCK = threading.Lock()
VALUES: list[str] = []
ROWS: list[dict] = []
CL: dict = {}
LEADER = [None]
LC = [None]
ORDER: list[str] = []
SENDS = [0]

ALPHA = "0123456789abcdefghijklmnopqrstuvwxyz"
SLEEP = ["sleep", "100000"]
SIG = "e011sig"  # the signing secret of the webhooks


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
    v = "e011-" + pysecrets.token_hex(8)
    VALUES.append(v)
    return v


def n(tag, length):
    """A name of ``length`` characters: ``e011<tag>-`` and then the alphabet repeated; starts with a letter, ends with a letter or a digit."""
    s = (f"e011{tag}-" + ALPHA * 3)[:length]
    assert len(s) == length and s[0].isalpha() and s[-1].isalnum(), s
    return s


FORMS = [("64 characters", None), ("empty", ""), ("Web", "Web"), ("a_b", "a_b"), ("a.b", "a.b"), ("a b", "a b"), ("-a", "-a"),
         ("a-", "a-"), ("2-byte UTF-8 letter", "caf\u00e9")]
KINDS = ["app", "job", "webhook", "volume", "secret", "secret-ref", "connects-to"]

# ------------------------------------------------------------------------------------------------------------------- documents


def app_spec(i, **kw):
    kw.setdefault("port", 8080)
    kw.setdefault("command", SLEEP)
    kw.setdefault("scale", 0)
    return nca.App(i, **{**KW, **kw}).to_dict()


def job_spec(i, **kw):
    kw.setdefault("command", SLEEP)
    return nca.Job(i, **{**KW, **kw}).to_dict()


def webhook_spec(i, url="https://hooks.example.test/e011"):
    return nca.Webhook(i, url=url, events=["certificate.*"], secret=nca.Secret(SIG)).to_dict()


def res(kind, spec):
    return {"kind": kind, "spec": spec}


def doc_for(vehicle, name):
    """(method, path, body) that carries ``name`` in the place of ``vehicle``. The valid ones are built with the SDK, then the name is put in
    the dictionary (the SDK itself refuses a bad name before it sends anything)."""
    if vehicle == "secret":
        return "PUT", f"/v3/secrets/{quote(name, safe='')}", {"value": made_up()}
    if vehicle == "app":
        r = [res("app", {**app_spec("e011x"), "id": name})]
    elif vehicle == "job":
        r = [res("job", {**job_spec("e011x"), "id": name})]
    elif vehicle == "webhook":
        r = [res("webhook", {**webhook_spec("e011x"), "id": name})]
    elif vehicle == "volume":
        spec = app_spec("e011vol", volumes={"/data": nca.Volume("e011x")})
        spec["volumes"] = {"/data": {**spec["volumes"]["/data"], "name": name}}
        r = [res("app", spec)]
    elif vehicle == "secret-ref":
        r = [res("app", {**app_spec("e011sr"), "env": {"K": {"secret": name}}})]
    elif vehicle == "connects-to":
        r = [res("app", {**app_spec("e011ct"), "connects_to": [name]})]
    else:
        raise ValueError(vehicle)
    return "POST", "/v3/deploy", {"resources": r, "refresh_images": False, "dry_run": False, "adopt": []}


CARRIER = {"app": None, "job": None, "webhook": None, "volume": "e011vol", "secret": None, "secret-ref": "e011sr", "connects-to": "e011ct"}


def exists_app(i):
    try:
        LC[0].apps.get(i)
        return True
    except errors.NotFoundError:
        return False


def send_raw(machine, method, path, body):
    """One write or read. An answer 503 or 504 (``unavailable``, ``unknown_outcome``: a leader change, a busy host) is sent again with the same
    body and the same ``Idempotency-Key``, the documented retry rule, up to 3 sends; the answer judged is the last one."""
    import uuid
    key = uuid.uuid4().hex
    attempts = 0
    while True:
        attempts += 1
        c = Raw(machine).connect()
        try:
            status, b, t0, t1 = c.call(method, path, body, headers={"Idempotency-Key": key})
        finally:
            c.close()
        if status in (503, 504) and attempts < 3:
            say("RETRY", machine=machine, method=method, path=path[:60], status=status, attempt=attempts)
            time.sleep(3)
            continue
        break
    err = b.get("error", {}) if isinstance(b, dict) else {}
    return dict(status=status, code=err.get("code"), message=err.get("message"), path=err.get("path"), secs=round(t1 - t0, 3), body=b, sends=attempts)


def next_machine():
    m = ORDER[SENDS[0] % 3]
    SENDS[0] += 1
    return m


# ------------------------------------------------------------------------------------------------------------------- series
class Series:
    def __init__(self):
        self.snap = settled(LC[0])
        check("E-dump", "the first dump of the series is settled (two equal dumps 3 s apart)", getattr(self.snap, "ok", False))

    def resettle(self, tag):
        self.snap = settled(LC[0])
        check("E-dump", f"{tag}: the dump is settled (two equal dumps 3 s apart)", getattr(self.snap, "ok", False))


def refuse(series, eid, label, machine, method, path, body, absent=()):
    before = series.snap
    r = send_raw(machine, method, path, body)
    after = Snap(LC[0])
    api_ch, tab_ch = before.diff(after)
    idem = idem_delta(before.stored, after.stored)
    series.snap = after
    check(eid, f"{label}@{machine}: refused (not 2xx)", not (200 <= r["status"] < 300), f"status={r['status']}")
    check(eid, f"{label}@{machine}: HTTP 400 and code invalid", r["status"] == 400 and r["code"] == "invalid",
          f"status={r['status']} code={r['code']} msg={str(r['message'])[:200]}")
    check(eid, f"{label}@{machine}: API state identical before and after", not api_ch, api_ch[:8])
    check(eid, f"{label}@{machine}: stored state identical on m1, m2 and m4", not tab_ch, tab_ch)
    gone = [i for i in absent if exists_app(i)]
    check(eid, f"{label}@{machine}: none of {list(absent)} exists afterwards", not gone, gone)
    ROWS.append(dict(id=eid, send=label, controller=machine, leader=LEADER[0], method=method, status=r["status"], code=r["code"], path=r["path"],
                     secs=r["secs"], load1=load1(), api_keys_changed=len(api_ch), tables_changed=json.dumps(tab_ch),
                     idempotency_rows_added=json.dumps(idem), sends=r.get("sends"), message=str(r["message"])[:240]))
    return r


# ------------------------------------------------------------------------------------------------------------------- accepted
def accept(series, vehicle, name):
    eid = f"A-{vehicle}"
    machine = next_machine()
    rev0 = LC[0].status().revision
    method, path, body = doc_for(vehicle, name)
    r = send_raw(machine, method, path, body)
    check(eid, f"63 characters ({len(name)}) accepted@{machine}", r["status"] == 200, f"status={r['status']} code={r['code']} msg={str(r['message'])[:200]}")
    rev1 = LC[0].status().revision
    if vehicle != "secret":
        check(eid, f"the cluster revision rose by exactly 1 ({rev0} to {rev1})", rev1 == rev0 + 1, f"{rev0} {rev1}")
    c = LC[0]
    got = None
    try:
        if vehicle == "app":
            got = c.apps.get(name).id
        elif vehicle == "job":
            got = c.jobs.get(name).id
        elif vehicle == "webhook":
            got = c.webhooks.get(name).id
        elif vehicle == "secret":
            got = c.secrets.get(name).id
        elif vehicle == "volume":
            got = next(iter(c.apps.get("e011vol").to_dict()["volumes"].values()))["name"]
        elif vehicle == "secret-ref":
            got = c.apps.get("e011sr").to_dict()["env"]["K"]["secret"]
        elif vehicle == "connects-to":
            got = c.apps.get("e011ct").to_dict()["connects_to"][0]
    except errors.ContainerAppsError as e:
        got = f"{type(e).__name__}: {e}"
    check(eid, f"read back by name: {len(str(got))} characters, equal to the name sent", got == name and len(got) == 63, got)
    ROWS.append(dict(id=eid, send="63 characters", controller=machine, leader=LEADER[0], method=method, status=r["status"], code=r["code"],
                     path=r["path"], secs=r["secs"], load1=load1(), api_keys_changed="", tables_changed="", idempotency_rows_added="",
                     sends=r.get("sends"), message=str(r["message"])[:240]))
    series.resettle(f"{eid} after the accepted send")


def phase_accept(series, names):
    # the secret first (the reference vehicle needs it), then the app (the connects-to vehicle needs it), then the rest
    for vehicle in ["secret", "app", "job", "webhook", "volume", "secret-ref", "connects-to"]:
        say("CASE", id=f"A-{vehicle}", load1=load1())
        accept(series, vehicle, names[vehicle])


# ------------------------------------------------------------------------------------------------------------------- refused
def phase_refuse(series):
    for vehicle in KINDS:
        for form, bad in FORMS:
            name = n({"app": "app", "job": "job", "webhook": "hook", "volume": "vol", "secret": "sec", "secret-ref": "ref",
                      "connects-to": "con"}[vehicle], 64) if bad is None else bad
            say("CASE", id=f"R-{vehicle}", form=form, name=name, load1=load1())
            method, path, body = doc_for(vehicle, name)
            absent = [CARRIER[vehicle]] if CARRIER[vehicle] and vehicle not in ("volume", "secret-ref", "connects-to") else []
            refuse(series, f"R-{vehicle}", f"{vehicle} / {form}", next_machine(), method, path, body, absent=absent)


# ------------------------------------------------------------------------------------------------------------------- extra rows
def phase_extra(series):
    """Second attempt: the empty secret name through GET, PUT and DELETE of ``/v3/secrets/`` on each controller, through the SDK and through
    the CLI. Reported apart (ids start with ``X-``)."""
    for method, eid in (("PUT", "X-secret-empty-put"), ("GET", "X-secret-empty-get"), ("DELETE", "X-secret-empty-delete")):
        for machine in ORDER:
            say("CASE", id=eid, controller=machine, load1=load1())
            body = {"value": made_up()} if method == "PUT" else None
            refuse(series, eid, f"{method} /v3/secrets/ (empty name)", machine, method, "/v3/secrets/", body)
    sdk_calls = (("X-sdk-secret-set", lambda: LC[0].secrets.set("", made_up())), ("X-sdk-secret-get", lambda: LC[0].secrets.get("")),
                 ("X-sdk-secret-remove", lambda: LC[0].secrets.remove("")))
    for eid, call in sdk_calls:
        say("CASE", id=eid, load1=load1())
        before = series.snap
        try:
            call()
            out = dict(ok=True, exc=None, code=None, message=None)
        except errors.ContainerAppsError as e:
            out = dict(ok=False, exc=type(e).__name__, code=getattr(e, "code", None), message=e.message)
        after = Snap(LC[0])
        series.snap = after
        api_ch, tab_ch = before.diff(after)
        check(eid, "SDK call with the empty name: raises ValidationError with code invalid", not out["ok"] and out["exc"] == "ValidationError"
              and out["code"] == "invalid", out)
        check(eid, "state identical (API and stored)", not api_ch and not tab_ch, (api_ch[:8], tab_ch))
        ROWS.append(dict(id=eid, send="SDK (client-side refusal, nothing sent)", controller=LEADER[0], leader=LEADER[0], method="SDK",
                         status="", code=out["code"], path="", secs="", load1=load1(), api_keys_changed=len(api_ch),
                         tables_changed=json.dumps(tab_ch), idempotency_rows_added="", sends=0, message=f"{out['exc']}: {str(out['message'])[:200]}"))
    cli_calls = (("X-cli-secret-set", ("secret", "set", "", "--value-stdin"), True), ("X-cli-secret-get", ("secret", "get", ""), False),
                 ("X-cli-secret-remove", ("secret", "remove", ""), False))
    for eid, args, with_stdin in cli_calls:
        say("CASE", id=eid, load1=load1())
        before = series.snap
        rc, so, se = cli("m1", *args, stdin=(made_up() + "\n") if with_stdin else None)
        after = Snap(LC[0])
        series.snap = after
        api_ch, tab_ch = before.diff(after)
        text = (so + se).strip()
        check(eid, "CLI call with the empty name: non-zero exit and the text invalid", rc != 0 and "invalid" in text.lower(), f"rc={rc} out={text[:200]}")
        check(eid, "state identical (API and stored)", not api_ch and not tab_ch, (api_ch[:8], tab_ch))
        ROWS.append(dict(id=eid, send="CLI (client-side refusal, nothing sent)", controller="m1", leader=LEADER[0], method="CLI", status=rc,
                         code="", path="", secs="", load1=load1(), api_keys_changed=len(api_ch), tables_changed=json.dumps(tab_ch),
                         idempotency_rows_added="", sends=0, message=text[:240]))


# ------------------------------------------------------------------------------------------------------------------- duplicates
DUPS = {
    "D1": dict(title="two apps with one id in one deploy", ids=["e011d1"],
               doc=lambda: [res("app", app_spec("e011d1", env={"X": "first"})), res("app", app_spec("e011d1", env={"X": "last"}))],
               twin=lambda: [res("app", app_spec("e011d1", env={"X": "last"}))]),
    "D2": dict(title="two jobs with one id in one deploy", ids=["e011d2"],
               doc=lambda: [res("job", job_spec("e011d2", command=["sleep", "1"])), res("job", job_spec("e011d2", command=["sleep", "2"]))],
               twin=lambda: [res("job", job_spec("e011d2", command=["sleep", "2"]))]),
    "D3": dict(title="two webhooks with one id in one deploy", ids=["e011d3"],
               doc=lambda: [res("webhook", webhook_spec("e011d3", "https://hooks.example.test/first")),
                            res("webhook", webhook_spec("e011d3", "https://hooks.example.test/last"))],
               twin=lambda: [res("webhook", webhook_spec("e011d3", "https://hooks.example.test/last"))]),
    "D4": dict(title="two volumes of one app with one name", ids=["e011d4"],
               doc=lambda: [res("app", {**app_spec("e011d4"), "volumes": {"/a": {**VOL, "name": "e011same"}, "/b": {**VOL, "name": "e011same"}}})],
               twin=lambda: [res("app", {**app_spec("e011d4"), "volumes": {"/b": {**VOL, "name": "e011same"}}})]),
    "D5": dict(title="one connects_to target named twice", ids=["e011d5"],
               doc=lambda: [res("app", {**app_spec("e011d5"), "connects_to": [APP63[0], APP63[0]]})],
               twin=lambda: [res("app", app_spec("e011d5", connects_to=[APP63[0]]))]),
}
APP63 = [None]
WHY = {"D1": "duplicate resource", "D2": "duplicate resource", "D3": "duplicate resource", "D4": "already used by", "D5": "connects_to[1]"}
VOL = nca.Volume("e011x").to_dict()  # an ephemeral volume as the SDK writes it (no retain member: the daemon refuses one on an ephemeral volume)


def body_of(resources):
    return {"resources": resources, "refresh_images": False, "dry_run": False, "adopt": []}


def kind_exists(kind, i):
    try:
        {"app": LC[0].apps, "job": LC[0].jobs, "webhook": LC[0].webhooks}[kind].get(i)
        return True
    except errors.NotFoundError:
        return False


def phase_dups(series, only=()):
    dups = {k: v for k, v in DUPS.items() if not only or k in only}
    for did, d in dups.items():
        say("CASE", id=did, title=d["title"], load1=load1())
        resources = d["doc"]()
        r = refuse(series, did, d["title"], next_machine(), "POST", "/v3/deploy", body_of(resources),
                   absent=[i for i in d["ids"] if resources[0]["kind"] == "app"])
        why = WHY[did]
        check(did, f"the refusal is for the repeated name ({why!r} in the message or the path)", why in f"{r['message']} {r['path']}",
              f"path={r['path']} msg={str(r['message'])[:200]}")
        gone = [(r["kind"], d["ids"][0]) for r in resources[:1] if kind_exists(r["kind"], d["ids"][0])]
        check(did, f"the id {d['ids'][0]} exists in no collection afterwards", not gone, gone)
    # D1 also through the SDK (it may refuse before it sends)
    if only and "D1" not in only:
        return twins(series, dups)
    say("CASE", id="D1-sdk", title="D1 through Cluster.deploy", load1=load1())
    machine = next_machine()
    before = series.snap
    try:
        CL[machine].deploy(nca.App("e011d1", **{**KW, "port": 8080, "command": SLEEP, "scale": 0, "env": {"X": "first"}}),
                           nca.App("e011d1", **{**KW, "port": 8080, "command": SLEEP, "scale": 0, "env": {"X": "last"}}))
        out = dict(ok=True, exc=None, status=200, code=None, message=None)
    except errors.ContainerAppsError as e:
        out = dict(ok=False, exc=type(e).__name__, status=getattr(e, "status", None), code=getattr(e, "code", None), message=e.message)
    after = Snap(LC[0])
    series.snap = after
    api_ch, tab_ch = before.diff(after)
    check("D1-sdk", f"Cluster.deploy(App, App) with one id@{machine}: refused with ValidationError", not out["ok"] and out["exc"] == "ValidationError", out)
    check("D1-sdk", "state identical (API and stored)", not api_ch and not tab_ch, (api_ch[:8], tab_ch))
    check("D1-sdk", "e011d1 does not exist afterwards", not exists_app("e011d1"))
    ROWS.append(dict(id="D1-sdk", send="Cluster.deploy(App, App)", controller=machine, leader=LEADER[0], method="SDK", status=out["status"],
                     code=out["code"], path="", secs="", load1=load1(), api_keys_changed=len(api_ch), tables_changed=json.dumps(tab_ch),
                     idempotency_rows_added="", sends=1, message=f"{out['exc']}: {str(out['message'])[:200]}"))
    twins(series, dups)


def twins(series, dups):
    """The twins: one copy of the document."""
    for did, d in dups.items():
        series.resettle(f"{did} before its twin")
        rev0 = int(series.snap.api["status/revision"])
        machine = next_machine()
        resources = d["twin"]()
        r = send_raw(machine, "POST", "/v3/deploy", body_of(resources))
        check(did, f"twin (one copy)@{machine}: accepted", r["status"] == 200, f"status={r['status']} code={r['code']} msg={str(r['message'])[:200]}")
        rev1 = LC[0].status().revision
        check(did, f"twin: the cluster revision rose by exactly 1 ({rev0} to {rev1})", rev1 == rev0 + 1, f"{rev0} {rev1}")
        check(did, f"twin: {d['ids'][0]} exists", kind_exists(resources[0]["kind"], d["ids"][0]))


# ------------------------------------------------------------------------------------------------------------------- live
def m_of(pod):
    return "m" + str(int(pod.machine_id))


def container_of(pod):
    m = m_of(pod)
    alloc_at = pod.id.rsplit(":", 1)[1]
    out = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={pod.app_id}/main/{pod.slot}",
                  "--filter", f"label=nca.allocated_at={alloc_at}").split()
    if len(out) != 1:
        raise RuntimeError(f"{pod.id}: {len(out)} containers on {m}")
    return m, out[0]


def phase_live():
    app63 = APP63[0]
    say("CASE", id="L", app=app63, load1=load1())
    t0 = time.time()
    LC[0].deploy(nca.App(app63, **{**KW, "port": 8080, "command": ["httpd", "-f", "-p", "8080"], "scale": 1}),
                 nca.App("e011q", **{**KW, "port": None, "command": SLEEP, "scale": 1, "connects_to": [app63]}))
    ok63 = wait_until("app63 ready", lambda: LC[0].apps.status(app63).state == "ready", 300, every=2)
    okq = wait_until("q ready", lambda: LC[0].apps.status("e011q").state == "ready", 300, every=2)
    check("L1", f"the app with the 63-character id ({len(app63)}) is ready within 300 s (waited {time.time() - t0:.0f} s)", ok63,
          LC[0].apps.status(app63).state)
    check("L1", "the querier app e011q is ready", okq, LC[0].apps.status("e011q").state)
    time.sleep(5)
    pods63 = [p for p in LC[0].apps.pods(app63)]
    ready63 = sorted(a for p in pods63 if p.state == "ready" and p.ready for a in p.addresses)
    say("L-pods", app=app63, pods=[dict(id=p.id, state=p.state, ready=p.ready, addresses=list(p.addresses), machine=m_of(p)) for p in pods63])
    check("L1", "the app has a ready pod with an address", bool(ready63), ready63)
    m63, c63 = container_of(next(p for p in pods63 if p.state == "ready"))
    host = live.mx(m63, "docker", "inspect", "-f", "{{.Config.Hostname}} {{.Name}}", c63, check=False).split()
    say("L-hostname", app=app63, machine=m63, hostname=host[0] if host else "", hostname_len=len(host[0]) if host else None,
        container_name=host[1] if len(host) > 1 else "")
    qpods = LC[0].apps.pods("e011q")
    check("L3", "e011q has one pod and the lookup is made from each of its pods", len(qpods) == 1, len(qpods))
    for p in qpods:
        m, cid = container_of(p)
        name = f"{app63}.internal"
        r = live.mx(m, "docker", "exec", cid, "nslookup", name, check=False)
        lines = r.splitlines()
        answer = []
        seen_name = False
        for ln in lines:
            if ln.startswith("Name:"):
                seen_name = True
            if seen_name:
                answer += re.findall(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b", ln)
        (OUT / "nslookup.txt").write_text(f"pod {p.id} on {m}, container {cid[:12]}, query {name}\n{r}\n")
        say("L-lookup", pod=p.id, machine=m, name_len=len(name), answer=sorted(set(answer)), expect=ready63, raw=lines[-6:])
        check("L2", f"nslookup of the 63-character id + .internal ({len(name)} characters) from the pod of e011q on {m}: answers exactly the "
                    f"ready pod addresses", sorted(set(answer)) == ready63 and bool(answer), f"answer={sorted(set(answer))} expected={ready63}")


# ------------------------------------------------------------------------------------------------------------------- main
def main():
    started = time.time()
    say("START", control=ARGS.control, load1=load1(), at=time.strftime("%H:%M:%S"))
    for m in CONTROLLERS:
        CL[m] = sdk(m)
    st = CL["m1"].status()
    leader = "m" + str(int(st.leader_id))
    LEADER[0], LC[0] = leader, CL[leader]
    ORDER[:] = [leader] + [m for m in CONTROLLERS if m != leader]
    check("E1", f"3 voters ({sorted(st.voter_ids)}), quorum, leader {leader}", len(st.voter_ids) == 3 and st.quorum_available, st)
    LC[0].secrets.set(SIG, made_up())
    names = {"app": n("app", 63), "job": n("job", 63), "webhook": n("hook", 63), "volume": n("vol", 63), "secret": n("sec", 63),
             "secret-ref": n("sec", 63), "connects-to": n("app", 63)}
    APP63[0] = names["app"]
    check("E2", "the six 63-character names are 63 characters and match the alphabet",
          all(len(v) == 63 and re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?", v) for v in names.values()), names)
    check("E2", "the 64-character forms are 64 characters", all(len(n(t, 64)) == 64 for t in ("app", "job", "hook", "vol", "sec", "ref", "con")))
    series = Series()
    if ARGS.only:
        phase_dups(series, tuple(ARGS.only.split(",")))
        return finish(started)
    phase_accept(series, names)
    phase_refuse(series)
    phase_extra(series)
    phase_dups(series)
    phase_live()
    return finish(started)


def finish(started):
    for f in OUT.glob("*.tsv"):
        f.unlink()
    with open(OUT / "sends.tsv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(ROWS[0]), delimiter="\t")
        w.writeheader()
        w.writerows(ROWS)
    (OUT / "summary.json").write_text(json.dumps(dict(checks=CHECKS[0], failures=len(FAILURES), control=ARGS.control, sends=len(ROWS),
                                                      leader=LEADER[0], order=ORDER, seconds=round(time.time() - started)), indent=1))
    say("DONE", checks=CHECKS[0], failures=len(FAILURES), load1=load1())
    for f in FAILURES:
        print("FAIL", f)
    # no made-up value in any output file
    leaked = [str(p) for p in OUT.glob("*") if p.is_file() and any(v in p.read_text(errors="replace") for v in VALUES)]
    print("secret-value scan of the output files:", "LEAK " + str(leaked) if leaked else "none found")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
