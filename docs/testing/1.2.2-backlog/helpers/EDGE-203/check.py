#!/usr/bin/env python3
"""EDGE-203: a deploy that cannot be admitted commits nothing (live cluster of 3 controllers and 1 worker, admin API v3).

    LIVE_PREFIX=nca-bl-edge203 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3 python3 check.py [--out DIR] [--control]

The expectations and the definitions (written before the run) are in ``EXPECTATIONS.md``. Exit 0 when every expectation holds.
Nothing secret is used: the check makes no secret and prints no key. ``--control`` runs the same check against the build that
accepts an image it cannot resolve; a send that the build accepts is observed for 25 s (its pods), then its apps are removed.
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from lib203 import (CONTROLLERS, LOCK, MACHINES, REGISTRY, EventTap, Raw, Snap, changed, cli, containers_all, errors, live, nca,  # noqa: E402
                    raw_once, runtime_delta, sdk, settled, wait_until)

SEED = 203001
parser = argparse.ArgumentParser()
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "EDGE-203" / "run"))
parser.add_argument("--control", action="store_true")
parser.add_argument("--only", default="", help="comma-separated cell names (dup-first, tag-mid, repo-last, unreach-last, L): run only these")
ARGS = parser.parse_args()
ONLY = {x for x in ARGS.only.split(",") if x}


def wanted(name):
    return not ONLY or name in ONLY
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
RNG = random.Random(SEED)

FAILURES: list[str] = []
CHECKS = [0]
ROWS: list[dict] = []
FIXED: list[dict] = []
CL: dict = {}
LEADER = [None]
LC = [None]  # the SDK client of the leader
TAP: list = [None]
PIN = [None]  # the digest-pinned reference of the fixture image
PROBLEM = [None]
TERM = ["sh", "-c", "trap 'exit 0' TERM; sleep 100000 & wait"]  # a process that leaves at once on SIGTERM
POSITIONS = [("first", 0), ("mid", 2), ("last", 4)]
PREFIX = live.PREFIX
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


def sh(*cmd, timeout=300):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


# ------------------------------------------------------------------------------------------------------------------ registry
def registry_port():
    return sh("docker", "port", f"{PREFIX}-registry", "5000/tcp")[1].splitlines()[0]


def push(repository, tag):
    """Make ``<repository>:<tag>`` exist in the fixture registry (a copy of the fixture image)."""
    ref = f"{registry_port()}/live/{repository}:{tag}"
    sh("docker", "tag", "busybox:stable", ref)
    rc, _, err = sh("docker", "push", ref)
    PUSHED.append(ref)
    return rc == 0, err


PUSHED: list[str] = []


def tags_of(repository):
    rc, out, _ = sh("curl", "-s", "--max-time", "10", f"http://{registry_port()}/v2/live/{repository}/tags/list")
    try:
        return json.loads(out).get("tags") or []
    except ValueError:
        return None


def reachable(machine):
    """Can the machine's Docker host reach the fixture registry's address and port (a TCP connect)?"""
    r = subprocess.run(["docker", "exec", live.container(machine), "bash", "-c", f"timeout 6 bash -c '</dev/tcp/{REGISTRY.split(':')[0]}/5000'"],
                       capture_output=True, text=True)
    return r.returncode == 0


# ------------------------------------------------------------------------------------------------------------------ batches
def app(i, image, **kw):
    kw.setdefault("env", {"E203": i})
    return nca.App(i, image=image, port=None, command=TERM, scale=1, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", **kw)


def resources(apps):
    return [{"kind": "app", "spec": a.to_dict()} for a in apps]


def body_of(apps):
    return {"resources": resources(apps), "refresh_images": False, "dry_run": False, "adopt": []}


class Cell:
    """One batch of 5 apps with one offending element at index ``p``."""

    def __init__(self, cause, pos, p):
        self.cause, self.pos, self.p = cause, pos, p
        self.name = f"{cause}-{pos}"
        self.ids = [f"e203-{cause}-{pos}-{k}" for k in range(1, 6)]  # ascending: request order is also the daemon's resolution order
        self.q = (p + 1) % 5  # the element whose id the offender repeats (cause "dup")
        self.index = max(p, self.q)  # the index of the second occurrence: where the daemon names the error
        self.offender_image = {"tag": f"{REGISTRY}/live/busybox:absent-{pos}", "unreach": f"{REGISTRY}/live/busybox:unreach-{pos}",
                               "repo": f"{REGISTRY}/live/norepo-{pos}:stable"}.get(cause)

    def valid_image(self):
        return PIN[0] if self.cause == "unreach" else f"{REGISTRY}/live/busybox:stable"

    def batch(self, fixed=False):
        apps = []
        for k in range(5):
            if k == self.p and not fixed:
                if self.cause == "dup":
                    apps.append(app(self.ids[self.q], self.valid_image(), env={"E203": "the repeated id"}))
                else:
                    apps.append(app(self.ids[k], self.offender_image))
            elif k == self.p and fixed and self.cause != "dup":
                apps.append(app(self.ids[k], self.offender_image))  # same bytes: the cause is fixed outside the call
            else:
                apps.append(app(self.ids[k], self.valid_image()))
        return apps

    def expect(self):
        """What a refusal of this cell must be: (HTTP status, code, SDK class, path or None, text the message contains)."""
        if self.cause == "dup":
            return 400, "invalid", "ValidationError", f"resources[{self.index}]", "duplicate"
        if self.cause == "unreach":
            return 503, "unavailable", "UnavailableError", None, self.offender_image
        return 400, "invalid", "ValidationError", f"resources[{self.p}].image", self.offender_image

    def fix(self):
        """Make the cause go away: the image tag exists, the repository exists, the registry answers (done by the caller for
        ``unreach``); for a repeated id the fixed batch has its own id on the element."""
        if self.cause == "tag":
            return push("busybox", f"absent-{self.pos}")
        if self.cause == "repo":
            return push(f"norepo-{self.pos}", "stable")
        return True, ""


# ------------------------------------------------------------------------------------------------------------------ one send
def send(transport, machine, apps):
    """One ``POST /v3/deploy`` of ``apps`` through one transport on one controller."""
    r = dict(transport=transport, machine=machine, ok=None, exc=None, status=None, code=None, message=None, path=None, rc=None, body=None)
    t0 = time.time()
    if transport == "sdk":
        try:
            d = CL[machine].deploy(*apps)
            r.update(ok=True, status=200, body=dict(id=d.id, revision=d.revision, changes=len(d.changes)))
        except errors.ContainerAppsError as e:
            r.update(ok=False, exc=type(e).__name__, status=e.status, code=e.code, message=e.message, path=getattr(e, "path", None))
    elif transport == "raw":
        c = Raw(machine).connect()
        try:
            status, body, _, _ = c.call("POST", "/v3/deploy", body_of(apps))
        finally:
            c.close()
        err = body.get("error", {}) if isinstance(body, dict) else {}
        r.update(ok=status == 200, status=status, code=err.get("code"), message=err.get("message"), path=err.get("path"))
        if status == 200:
            r["body"] = dict(id=body.get("id"), revision=body.get("revision"), changes=len(body.get("changes", [])))
    else:
        rc, out, err = cli(machine, "deploy", "-f", "-", stdin=json.dumps({"resources": resources(apps)}))
        m = _ERR.match(err.strip())
        r.update(ok=rc == 0, rc=rc, code=m.group(1) if m else None, message=m.group(2) if m else err.strip()[:300])
        if rc == 0:
            r["body"] = dict(stdout=out.strip()[:200])
    r["secs"] = round(time.time() - t0, 3)
    return r


def judge(cell, r):
    """The record's documented error for this cell, for this transport. Returns a list of (name, ok, detail)."""
    status, code, exc, path, needle = cell.expect()
    msg = str(r["message"])
    out = [("not accepted", not r["ok"], f"status={r['status']} rc={r['rc']}")]
    if r["transport"] == "sdk":
        out.append((f"raised {exc}", r["exc"] == exc, r["exc"]))
        out.append((f"code {code}", r["code"] == code, r["code"]))
        out.append(("status", r["status"] == status or (cell.cause == "dup" and r["status"] is None), r["status"]))
        if path is not None:
            out.append((f"path {path}", r["path"] == path, r["path"]))
    elif r["transport"] == "raw":
        out.append((f"HTTP {status} {code}", r["status"] == status and r["code"] == code, f"{r['status']} {r['code']}"))
        if path is not None:
            out.append((f"path {path}", r["path"] == path, r["path"]))
    else:
        out.append((f"exit 1 and error: {code}", r["rc"] == 1 and r["code"] == code, f"rc={r['rc']} code={r['code']}"))
        if path is not None:
            out.append((f"message has the path {path}", path in msg, msg[:200]))
    out.append((f"message contains {needle!r}", needle in msg, msg[:240]))
    return out


class Series:
    """A run of sends compared on a chain: the dump after one is the dump before the next (nothing else happens in between)."""

    def __init__(self):
        self.resettle("first dump")

    def resettle(self, tag):
        self.snap = settled(LC[0], TAP[0])
        check("E-dump", f"{tag}: the dump is settled (two equal dumps 3 s apart)", getattr(self.snap, "ok", False))


def batch_pods(after, ids):
    """Pod rows of the batch's apps in the pod lists of all four machines, and how many of them are pending."""
    rows = []
    for m in MACHINES:
        for p in json.loads(after.api[f"machine_pods/{m}"]):
            if len(p) >= 5 and p[1] in ids:
                rows.append(p)
    return rows


def refuse(series, cell, transport, machine, apps, phase=""):
    before = series.snap
    r = send(transport, machine, apps)
    time.sleep(3)  # a pod would be created by the next scheduler pass: look after it
    after = Snap(LC[0], TAP[0])
    a_ch, t_ch, c_ch = before.diff(after)
    rt = runtime_delta(before.events, after.events)
    series.snap = after
    label = f"{cell.name}{phase} {transport}@{machine}"
    bits = []
    for name, ok, detail in judge(cell, r):
        bits.append(int(check(cell.name, f"{label}: {name}", ok, detail)))
    s5 = check(cell.name, f"{label}: API state identical before and after (revision, apps, pods, events, lists)", not a_ch, a_ch[:8])
    s6 = check(cell.name, f"{label}: stored state identical before and after on m1, m2 and m4", not t_ch, t_ch)
    starts = sum(v["start"] for v in rt.values())
    creates = sum(v["create"] for v in rt.values())
    s7 = check(cell.name, f"{label}: the runtime start counter is unchanged on all 4 machines (create {creates}, start {starts})",
               starts == 0 and creates == 0 and not c_ch, f"{rt} containers_changed={c_ch}")
    rows = batch_pods(after, set(cell.ids))
    rb = Raw(LEADER[0]).connect()
    try:
        gone = [rb.call("GET", f"/v3/apps/{i}/pods")[0] for i in cell.ids] + [rb.call("GET", f"/v3/apps/{i}")[0] for i in cell.ids]
    finally:
        rb.close()
    s8 = check(cell.name, f"{label}: no pod record of any app of the batch on any machine (none pending), every app and pod read is 404",
               not rows and all(g == 404 for g in gone), f"rows={rows[:3]} reads={gone}")
    ev = (before.api["events/count"], after.api["events/count"], before.api["events/last"], after.api["events/last"])
    s9 = check(cell.name, f"{label}: no event is emitted (count {ev[0]} to {ev[1]}, last cursor {ev[2]} to {ev[3]})",
               ev[0] == ev[1] and ev[2] == ev[3] and "event" not in {t for ts in t_ch.values() for t in ts}, ev)
    ROWS.append(dict(cell=cell.name, cause=cell.cause, position=cell.pos, index=cell.p, transport=transport, controller=machine,
                     leader=LEADER[0], phase=phase.strip(), accepted=bool(r["ok"]), status=r["status"], code=r["code"], exc=r["exc"],
                     rc=r["rc"], path=r["path"], secs=r["secs"], load1=load1(), revision_before=before.api["status/revision"],
                     revision_after=after.api["status/revision"], api_keys_changed=len(a_ch), tables_changed=json.dumps(t_ch),
                     containers_changed=int(c_ch), runtime_create=creates, runtime_start=starts, batch_pod_rows=len(rows),
                     events_before=ev[0], events_after=ev[1], suspected_events_in_window=int(after.api["bg/suspected"]) - int(before.api["bg/suspected"]), bits="".join(map(str, bits + [int(x) for x in (s5, s6, s7, s8, s9)])),
                     message=str(r["message"])[:240]))
    if r["ok"]:
        say("ACCEPTED", cell=cell.name, transport=transport, machine=machine, body=r["body"])
        observe_accepted(series, cell)
    return r


def observe_accepted(series, cell):
    """The build under control accepted a batch that no build may accept: what its apps and pods are for 25 s, then remove them."""
    t0 = time.monotonic()
    seen = {}
    while time.monotonic() - t0 < 25:
        for i in cell.ids:
            try:
                st = LC[0].apps.status(i)
                pods = LC[0].apps.pods(i)
                seen[i] = dict(state=st.state, ready=st.ready_pods, pods=[dict(state=p.state, message=str(getattr(p, "message", ""))[:160]) for p in pods])
            except errors.ContainerAppsError as e:
                seen[i] = dict(error=str(e)[:100])
        time.sleep(5)
    types = {}
    r = Raw(LEADER[0]).connect()
    try:
        cur = int(series.snap.api["events/last"])
        st, body, _, _ = r.call("GET", f"/v3/events?limit=1000&cursor={max(0, cur - 60)}")
        for e in (body or {}).get("items", []):
            types[e["type"]] = types.get(e["type"], 0) + 1
    finally:
        r.close()
    say("OBSERVED", cell=cell.name, apps=seen, recent_event_types=types)
    (OUT / f"accepted-{cell.name}.json").write_text(json.dumps(dict(apps=seen, recent_event_types=types), indent=1))
    cleanup(cell)
    series.resettle(f"{cell.name} after removing what the build accepted")


def cleanup(cell):
    for i in cell.ids:
        try:
            LC[0].apps.remove(i)
        except errors.ContainerAppsError:
            pass
    ok = wait_until(lambda: not any(a.id in cell.ids for a in LC[0].apps.list()) and
                    not any(n.startswith(tuple(f"nca-{i}-" for i in cell.ids)) for names in containers_all().values() for n in names), 120, 2)
    check("H-clean", f"{cell.name}: the 5 apps and their containers are gone within 120 s", ok)


# ------------------------------------------------------------------------------------------------------------------ the fixed batch
def commit_fixed(series, cell, transport, machine):
    """The same batch after the cause is fixed: one commit of all 5 apps, one revision."""
    ok, err = cell.fix()
    check(cell.name, f"{cell.name}: the cause is fixed ({cell.cause})", ok, err[:200])
    series.resettle(f"{cell.name} before the fixed batch")
    rev0 = int(series.snap.api["status/revision"])
    ev0 = TAP[0].counts()
    r = send(transport, machine, cell.batch(fixed=True))
    rev1 = LC[0].status().revision
    check(cell.name, f"fixed {transport}@{machine}: accepted", r["ok"], f"status={r['status']} code={r['code']} msg={str(r['message'])[:200]}")
    check(cell.name, f"fixed: the cluster revision rose by exactly 1 ({rev0} to {rev1})", rev1 == rev0 + 1, f"{rev0} {rev1}")
    if transport != "cli" and r["body"]:
        check(cell.name, f"fixed: one deployment receipt for the revision, with 5 changes (revision {r['body']['revision']}, changes {r['body']['changes']})",
              r["body"]["revision"] == rev1 and r["body"]["changes"] == 5, r["body"])
    have = []
    for i in cell.ids:
        try:
            have.append(LC[0].apps.get(i).id)
        except errors.ContainerAppsError:
            pass
    check(cell.name, f"fixed: all 5 apps exist ({len(have)} of 5)", sorted(have) == sorted(cell.ids), have)
    ready = wait_until(lambda: all(LC[0].apps.status(i).ready_pods == 1 for i in cell.ids), 150, 2)
    rt = runtime_delta(ev0, TAP[0].counts())
    creates, starts = sum(v["create"] for v in rt.values()), sum(v["start"] for v in rt.values())
    check("H-counter", f"{cell.name}: the start counter sees the 5 pods of the committed batch (create {creates}, start {starts}, all ready: {ready})",
          creates >= 5 and starts >= 5 and ready, rt)
    FIXED.append(dict(cell=cell.name, cause=cell.cause, position=cell.pos, transport=transport, controller=machine, accepted=bool(r["ok"]),
                      revision_before=rev0, revision_after=rev1, receipt=r["body"], runtime_create=creates, runtime_start=starts,
                      all_ready=ready, load1=load1()))
    cleanup(cell)
    series.resettle(f"{cell.name} after removing the fixed batch")


def run_cell(series, cell, order, idx):
    """3 refusals (raw, SDK, CLI on 3 different controllers, in an order drawn from the seed), then the fixed batch."""
    say("CELL", cell=cell.name, load1=load1(), expect=cell.expect())
    trs = ["raw", "sdk", "cli"]
    RNG.shuffle(trs)
    ctl = list(order)
    RNG.shuffle(ctl)
    say("DRAW", cell=cell.name, seed=SEED, transports=trs, controllers=ctl)
    for tr, m in zip(trs, ctl):
        refuse(series, cell, tr, m, cell.batch())
    ftr = ["raw", "sdk", "cli"][idx % 3]
    return ftr, ctl[idx % 3]


# ------------------------------------------------------------------------------------------------------------------ part L
def part_live(series):
    """One app whose image tag does not exist in the fixture registry: the SDK, ``nca deploy -f FILE``, the revision, ``nca app pods``,
    ``docker ps``."""
    say("CASE", id="L", load1=load1())
    series.resettle("L before")
    image = f"{REGISTRY}/live/busybox:no-such-tag-live"
    a = app("e203-live", image)
    cell = Cell("tag", "live", 0)
    cell.ids = ["e203-live"]
    before = series.snap
    rev0 = LC[0].status().revision
    sdk_m, cli_m = [m for m in CONTROLLERS if m != LEADER[0]][0], LEADER[0]
    try:
        CL[sdk_m].deploy(a)
        e = None
    except errors.ContainerAppsError as ex:
        e = ex
    check("L", f"SDK@{sdk_m}: ValidationError (400 invalid)", e is not None and type(e).__name__ == "ValidationError" and e.status == 400 and e.code == "invalid",
          repr(e)[:200])
    check("L", "SDK: the path is resources[0].image", e is not None and e.path == "resources[0].image", getattr(e, "path", None))
    check("L", "SDK: the message names the image", e is not None and image in e.message, getattr(e, "message", None))
    sdk_msg = _strip(e.message) if e is not None else ""
    path = "/tmp/e203-live.json"
    subprocess.run(["docker", "exec", "-i", live.container(cli_m), "sh", "-c", f"cat > {path}"], input=json.dumps({"resources": resources([a])}),
                   text=True, check=True)
    rc, out, err = cli(cli_m, "deploy", "-f", path)
    m = _ERR.match(err.strip())
    cli_msg = _strip(m.group(2)) if m else err.strip()
    check("L", f"nca deploy -f FILE on {cli_m}: exit code is not 0 (rc {rc}) and the error is invalid", rc != 0 and bool(m) and m.group(1) == "invalid", err.strip()[:240])
    check("L", "nca deploy -f: the message is the SDK's message", cli_msg == sdk_msg and bool(sdk_msg), f"sdk={sdk_msg!r} cli={cli_msg!r}")
    check("L", "nca deploy -f: the message names the image", image in err, err.strip()[:240])
    time.sleep(3)
    after = Snap(LC[0], TAP[0])
    a_ch, t_ch, c_ch = before.diff(after)
    rev1 = LC[0].status().revision
    check("L", f"the cluster revision is unchanged ({rev0} to {rev1})", rev0 == rev1, (rev0, rev1))
    check("L", "the API state and the stored state of m1, m2 and m4 are identical before and after", not a_ch and not t_ch, (a_ch[:6], t_ch))
    rc2, out2, err2 = cli(LEADER[0], "app", "pods", "e203-live")
    rows = [ln for ln in out2.splitlines() if ln.strip() and not ln.startswith("ID")]
    check("L", f"nca app pods e203-live lists no pod (exit {rc2}, stdout rows {len(rows)}, stderr {err2.strip()[:90]!r})", not rows, (rc2, out2[:200], err2[:200]))
    names = {m_: [n for n in ns if "e203-live" in n] for m_, ns in after.containers.items()}
    check("L", "docker ps -a on the 4 machines lists no container of the app, and creates none", not any(names.values()) and not c_ch, names)
    rt = runtime_delta(before.events, after.events)
    check("L", "the runtime start counter is unchanged on the 4 machines", all(v["create"] == v["start"] == 0 for v in rt.values()), rt)
    rb = Raw(LEADER[0]).connect()
    try:
        pods_status = rb.call("GET", "/v3/apps/e203-live/pods")[0]
        pod_rows_ = [p for m_ in MACHINES for p in json.loads(after.api[f"machine_pods/{m_}"]) if len(p) >= 5 and p[1] == "e203-live"]
    finally:
        rb.close()
    check("L", f"GET /v3/apps/e203-live/pods is 404 (no app) and no machine lists a pod of it (rows {len(pod_rows_)})", pods_status == 404 and not pod_rows_, pods_status)
    say("LIVE", rev0=rev0, rev1=rev1, sdk_message=sdk_msg, cli_exit=rc, nca_app_pods_exit=rc2, nca_app_pods_stderr=err2.strip()[:160], load1=load1())
    series.snap = after
    if LC[0].apps.list() and any(x.id == "e203-live" for x in LC[0].apps.list()):  # a build that accepted it
        say("ACCEPTED", cell="L", transport="sdk/cli")
        cleanup(cell)
    series.resettle("L after")


def _strip(text):
    t = re.sub(r"\s*\(request \S+\)\s*$", "", str(text).strip())
    return re.sub(r"^(error: )?invalid: ", "", t)


# ------------------------------------------------------------------------------------------------------------------ main
def main():
    for m in CONTROLLERS:
        CL[m] = sdk(m)
    c = CL["m1"]
    st = c.status()
    LEADER[0] = f"m{int(st.leader_id)}"
    LC[0] = CL[LEADER[0]]
    order = [LEADER[0]] + [m for m in CONTROLLERS if m != LEADER[0]]
    say("ROLES", leader=LEADER[0], followers=order[1:], control=ARGS.control, seed=SEED, load1=load1())
    ms = LC[0].machines.list()
    check("E1", "4 active machines, 3 voters, a leader, a quorum",
          len(ms) == 4 and all(m.state == "active" for m in ms) and len(st.voter_ids) == 3 and st.quorum_available, f"voters {st.voter_ids} leader {st.leader_id}")
    TAP[0] = EventTap(OUT).start()
    check("E1", "the Docker event stream of all 4 machines is being read", all(TAP[0].alive().values()), TAP[0].alive())
    prev = LC[0].deploy(app("e203-pin", f"{REGISTRY}/live/busybox:stable"), dry_run=True)
    pins = [ref for d in prev.resolved_images.values() for ref in d.values()]
    PIN[0] = pins[0] if pins and "@sha256:" in pins[0] else None
    check("H-pin", "the fixture image resolves to a digest reference (used by the valid apps of the unreachable-registry cells)", PIN[0] is not None, pins)
    series = Series()
    check("E2", "the cluster starts with no app and no pod", not LC[0].apps.list() and not any(containers_all().values()), LC[0].apps.list())

    # cause 1: a repeated app id; cause 2: a tag that does not exist (the 9 calls of the record, here 9 cells of 3 sends each)
    for n, (cause, (pos, p)) in enumerate((c_, pp) for c_ in ("dup", "tag") for pp in POSITIONS):
        cell = Cell(cause, pos, p)
        if wanted(cell.name):
            ftr, fm = run_cell(series, cell, order, n)
            commit_fixed(series, cell, ftr, fm)
    # extra: a repository that does not exist (the record names it with the tag), one send through the raw API per position
    for n, (pos, p) in enumerate(POSITIONS, 6):
        cell = Cell("repo", pos, p)
        if wanted(cell.name):
            say("CELL", cell=cell.name, load1=load1(), expect=cell.expect(), extra=True)
            m = order[n % 3]
            refuse(series, cell, "raw", m, cell.batch())
            commit_fixed(series, cell, "raw", m)
    # cause 3: an unreachable registry. The tags exist while the registry is up; it is stopped for the refusals and started for the fixed batches.
    cells = [Cell("unreach", pos, p) for pos, p in POSITIONS if wanted(f"unreach-{pos}")]
    for cell in cells:
        ok, err = push("busybox", f"unreach-{cell.pos}")
        check("H-push", f"{cell.name}: the tag unreach-{cell.pos} is in the registry before it is stopped", ok, err[:200])
    if cells:
        check("H-reach", "all 4 machines reach the registry before it is stopped", all(reachable(m) for m in MACHINES), [reachable(m) for m in MACHINES])
        series.resettle("before the registry is stopped")
        sh("docker", "stop", f"{PREFIX}-registry")
        trs_by_cell = {}
        try:
            check("H-reach", "no machine reaches the registry while it is stopped", not any(reachable(m) for m in MACHINES), [reachable(m) for m in MACHINES])
            for cell in cells:
                trs_by_cell[cell.name] = run_cell(series, cell, order, 9 + [p_ for p_, _ in POSITIONS].index(cell.pos))
        finally:
            sh("docker", "start", f"{PREFIX}-registry")
        check("H-reach", "all 4 machines reach the registry again", wait_until(lambda: all(reachable(m) for m in MACHINES), 60, 2))
        tags = tags_of("busybox") or []
        check("H-push", "the registry kept its tags across the stop", all(f"unreach-{c.pos}" in tags for c in cells), tags)
        for cell in cells:
            ftr, fm = trs_by_cell[cell.name]
            commit_fixed(series, cell, ftr, fm)
    if wanted("L"):
        part_live(series)
    # the end
    series.resettle("the end")
    check("E-end", "no app, no container of an app, no pod row is left", not LC[0].apps.list() and not any(containers_all().values()), LC[0].apps.list())
    tot = TAP[0].counts()
    say("TOTALS", docker_events=tot, load1=load1())
    check("E-end", "the event tap was alive to the end", all(TAP[0].alive().values()), TAP[0].alive())


try:
    main()
except Exception as e:  # noqa: BLE001
    import traceback
    traceback.print_exc()
    FAILURES.append(f"harness: {e!r}")
finally:
    if TAP[0]:
        TAP[0].stop()
    with (OUT / "refusals.tsv").open("w", newline="") as f:
        cols = ["cell", "cause", "position", "index", "transport", "controller", "leader", "phase", "accepted", "status", "code", "exc", "rc", "path",
                "secs", "load1", "revision_before", "revision_after", "api_keys_changed", "tables_changed", "containers_changed", "runtime_create",
                "runtime_start", "batch_pod_rows", "events_before", "events_after", "suspected_events_in_window", "bits", "message"]
        w = csv.DictWriter(f, cols, delimiter="\t", extrasaction="ignore")
        w.writeheader()
        w.writerows(ROWS)
    (OUT / "fixed.json").write_text(json.dumps(FIXED, indent=1, default=str))
    (OUT / "pushed-refs.txt").write_text("".join(f"{ref}\n" for ref in PUSHED))
    n = len(ROWS)
    summary = dict(control=ARGS.control, seed=SEED, checks=CHECKS[0], failures=len(FAILURES), sends=n, accepted=sum(1 for r in ROWS if r["accepted"]),
                   refused=sum(1 for r in ROWS if not r["accepted"]), fixed_batches=len(FIXED), fixed_accepted=sum(1 for r in FIXED if r["accepted"]))
    (OUT / "summary.json").write_text(json.dumps(summary, indent=1))
    for f in FAILURES[:80]:
        print("FAILED", f)
    print(("PASS" if not FAILURES else "FAIL") + f": {len(FAILURES)} failures of {CHECKS[0]} expectations")
    sys.exit(1 if FAILURES else 0)
