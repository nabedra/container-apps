#!/usr/bin/env python3
"""EDGE-306: invalid handler declarations are rejected whole.

Runs on the WSL host against the cluster of ``live prepare`` + ``live enroll`` (prefix and subnet from ``LIVE_PREFIX`` and
``LIVE_SUBNET_PREFIX``). The table, the reading of the record on 1.2.2 and the pass rules are in ``expectations.md`` and were fixed
before the run. Usage: ``check.py --out DIR [--rows 1,2,...]``. The admin key is read in memory and never printed. Exit 0 when every
invocation meets its expectation, 1 otherwise.
"""

from __future__ import annotations

import argparse
import copy
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from lib import Raw, Snap, jdump, live, nca  # noqa: E402

errors = nca.errors
IMG = lib.IMAGE
BASE = dict(image=IMG, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s")
RAW_NODE, SDK_NODE = "m2", "m1"
META = False  # --meta: also dump state_meta by key before and after each invocation (diagnosis only; changes no expectation)


# ------------------------------------------------------------------------------------------------------------- declarations
def J(id, gen="1", **k):
    return {"kind": "job", "spec": {"id": id, **BASE, "labels": {"gen": gen}, **k}}


def A(id, gen="1", **k):
    return {"kind": "app", "spec": {"id": id, **BASE, "port": None, "scale": 0, "labels": {"gen": gen}, **k}}


def without(entry, *keys):
    e = copy.deepcopy(entry)
    for k in keys:
        e["spec"].pop(k, None)
    return e


V = "volume.create"
VOLS = {"/data": {"name": "d", "type": "persistent"}}


def route(t):
    return [{"domain": f"{t}.edge306.test", "path": "/", "https": False}]


# Each row: raw(t) -> entries sent; expect "reject"/"accept"; path (for a rejection, relative to resources[0]); base(t) -> baseline
# entries; sdk(t) -> optional constructor form (rows 3 and 12 use the string durations of the SDK).
def rows():
    jb = lambda t: [J(t, "0", on=["volume.resize"])]  # noqa: E731
    ab = lambda t: [A(t, "0")]  # noqa: E731
    return [
        dict(n=1, name="duplicate exact type", expect="reject", path="on[1]", raw=lambda t: [J(t, on=[V, V])], base=jb),
        dict(n=2, name="duplicate volume.*", expect="reject", path="on[1]", raw=lambda t: [J(t, on=["volume.*", "volume.*"])], base=jb),
        dict(n=3, name="timeout 0s", expect="reject", path="timeout", raw=lambda t: [J(t, on=[V], timeout=0)], base=jb,
             sdk=lambda t: [nca.Job(t, image=IMG, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", labels={"gen": "1"},
                                    on=[V], timeout="0s")]),
        dict(n=4, name="PodSpec without image", expect="reject", path="image", raw=lambda t: [without(J(t, on=[V]), "image")], base=jb),
        dict(n=5, name="app with neither pod_spec nor handlers", expect="reject", path="image",
             raw=lambda t: [{"kind": "app", "spec": {"id": t}}], base=ab),
        dict(n=6, name="handler-only app with scale=2", expect="reject", path="scale", raw=lambda t: [J(t, on=[V], scale=2)], base=jb),
        dict(n=7, name="handler-only app with routes", expect="reject", path="routes", raw=lambda t: [J(t, on=[V], routes=route(t))],
             base=jb),
        dict(n=8, name="handler-only app with volumes", expect="reject", path="volumes", raw=lambda t: [J(t, on=[V], volumes=VOLS)],
             base=jb),
        dict(n=9, name="exact type plus covering pattern in one job", expect="reject", path="on[1]",
             raw=lambda t: [J(t, on=[V, "volume.*"])], base=jb, record_says="accept"),
        dict(n=10, name="app plus event job", expect="accept", raw=lambda t: [A(t), J(t + "-h", on=[V])],
             base=lambda t: [A(t, "0"), J(t + "-h", "0", on=["volume.resize"])]),
        dict(n=11, name="three handlers, different types", expect="accept",
             raw=lambda t: [J(t, on=[V, "volume.attach", "volume.detach"])], base=jb),
        dict(n=12, name="timeout 10m", expect="accept", raw=lambda t: [J(t, on=[V], timeout=600000)], base=jb,
             sdk=lambda t: [nca.Job(t, image=IMG, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", labels={"gen": "1"},
                                    on=[V], timeout="10m")]),
        dict(n=13, name="two jobs, exact and pattern", expect="accept", raw=lambda t: [J(t, on=[V]), J(t + "-p", on=["volume.*"])],
             base=lambda t: [J(t, "0", on=["volume.resize"]), J(t + "-p", "0", on=["volume.resize"])], added=True),
        dict(n=14, name="app document with handlers", expect="reject", path="handlers",
             raw=lambda t: [A(t, handlers=[{"event": V}])], base=ab, added=True),
    ]


def sdk_objects(entries):
    out = []
    for e in entries:
        cls = nca.Job if e["kind"] == "job" else nca.App
        out.append(cls.from_dict(copy.deepcopy(e["spec"])))
    return out


# ------------------------------------------------------------------------------------------------------------- helpers
def post(raw, entries, **kw):
    body = {"resources": entries, "refresh_images": False, "dry_run": False, "adopt": [], **kw}
    status, parsed, t0, t1 = raw.call("POST", "/v3/deploy", body)
    return status, parsed, t0, t1


def ids_of(entries):
    return [e["spec"]["id"] for e in entries]


def wait_settled(client):
    """Dumps 3 s apart until two are equal (60 s at most); the settled dump."""
    return lib.settled(client, limit=60, every=3)


def versions(client, ids):
    out = {}
    for i in ids:
        try:
            out[i] = client.apps.get(i).version
        except errors.NotFoundError:
            try:
                out[i] = client.jobs.get(i).version
            except errors.NotFoundError:
                out[i] = None
    return out


def short(x, n=200):
    s = x if isinstance(x, str) else jdump(x)
    return s if len(s) <= n else s[:n] + "..."


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def owner_ids(key):
    """The id a state key is about (``apps/r1``, ``jobs/r1-h``, ``app_status/r1`` ...), or None for ``status/revision``."""
    return key.split("/", 1)[1] if "/" in key and not key.startswith("status/") else None


# ------------------------------------------------------------------------------------------------------------- one invocation
def invoke(row, layer, mode, c, raw, log):
    n = row["n"]
    t, s = f"r{n}", f"s{n}"
    base = row["base"](t) + [A(s, "0")]
    status, parsed, _, _ = post(raw, base)
    if status != 200:
        return dict(ok=False, why=f"baseline deploy answered {status}: {short(parsed)}")
    entries = row["raw"](t)
    second = [A(s, "1")] if mode == "batch" else []
    declared = entries + second
    ids = ids_of(declared)
    watched = sorted(set(ids_of(row["base"](t)) + ids + [s]))

    snap_b = wait_settled(c)
    meta_b = lib.meta_all() if META else None
    rev_b = c.status().revision
    ver_b = versions(c, watched)
    list_b = sorted([a.id for a in c.apps.list()] + [j.id for j in c.jobs.list()])

    answer = {}
    t0 = time.time()
    if layer == "raw":
        status, parsed, t_send, t_ans = post(raw, declared)
        if status == 200:
            answer = dict(kind="accepted", status=200, action=parsed.get("action"), revision=parsed.get("revision"), id=parsed.get("id"))
        else:
            err = parsed.get("error", {}) if isinstance(parsed, dict) else {}
            answer = dict(kind="refused", status=status, code=err.get("code"), path=err.get("path"), message=err.get("message"),
                          stage="daemon")
    else:
        try:
            objs = (row["sdk"](t) if "sdk" in row else sdk_objects(entries)) + (sdk_objects(second) if second else [])
            stage = "daemon"
        except errors.ValidationError as e:
            answer = dict(kind="refused", status=e.status, code=e.code, path=e.path, message=e.message, stage="sdk-construct")
            objs = None
        except Exception as e:  # noqa: BLE001
            answer = dict(kind="other", error=f"{type(e).__name__}: {e}")
            objs = None
        if objs is not None:
            try:
                d = c.deploy(*objs)
                answer = dict(kind="accepted", status=200, action=d.action, revision=d.revision, id=d.id)
            except errors.ValidationError as e:
                answer = dict(kind="refused", status=e.status, code=e.code, path=e.path, message=e.message, stage="daemon")
            except Exception as e:  # noqa: BLE001
                answer = dict(kind="other", error=f"{type(e).__name__}: {e}")
    t1 = time.time()
    answer["seconds"] = round(t1 - t0, 3)

    log(f"row {n:2d} {layer:3s} {mode:5s} answer {short(answer, 260)}")
    unreadable = None
    try:
        snap_a = lib.Snap(c)
        meta_a = lib.meta_all() if META else None
        rev_a = c.status().revision
        ver_a = versions(c, watched)
        list_a = sorted([a.id for a in c.apps.list()] + [j.id for j in c.jobs.list()])
    except errors.ContainerAppsError as e:
        # The SDK refuses to read a declaration it finds malformed (a daemon that stored overlapping patterns): the diff of the API
        # state is then impossible; read the declared ids through the raw route instead and say so.
        unreadable = f"{type(e).__name__}: {e}"
        snap_a, meta_a, list_a = None, None, None
        rev_a = c.status().revision
        ver_a = {}
        stored_raw = {}
        for i in watched:
            for path in (f"/v3/jobs/{i}", f"/v3/apps/{i}"):
                st, body, _, _ = raw.call("GET", path)
                if st == 200:
                    ver_a[i] = body.get("version")
                    stored_raw[i] = body.get("on")
                    break
            else:
                ver_a[i] = None
    if snap_a is not None:
        api_diff, stored_diff = snap_a.diff(snap_b)
        if api_diff or stored_diff:  # background change or a real change: take a second dump and say which
            time.sleep(3)
            snap_a2 = lib.Snap(c)
            late = snap_a2.diff(snap_a)
        else:
            late = ([], {})
        idem = lib.idem_delta(snap_b.stored, snap_a.stored)
    else:
        api_diff, stored_diff, late, idem = None, None, None, None

    rec = dict(row=n, name=row["name"], layer=layer, mode=mode, expect=row["expect"], answer=answer, revision_before=rev_b,
               revision_after=rev_a, versions_before=ver_b, versions_after=ver_a, apps_list_unchanged=list_a == list_b,
               api_changed=api_diff, stored_changed=stored_diff, changed_again_after_3s=late, idempotency_rows_added=idem,
               settled_before=snap_b.ok, api_state_unreadable_by_sdk=unreadable,
               stored_on_by_raw_route=stored_raw if unreadable else None, controllers_equal_before=len({jdump(snap_b.stored[m]) for m in lib.CONTROLLERS}) == 1)
    problems = []
    if row["expect"] == "reject":
        if answer["kind"] != "refused" or answer.get("code") != "invalid":
            problems.append(f"expected a validation error, got {short(answer)}")
        elif layer == "raw" and answer.get("status") != 400:
            problems.append(f"expected 400, got {answer.get('status')}")
        elif row.get("path") and not (answer.get("path") or "").endswith(row["path"]):
            problems.append(f"expected the path to end in {row['path']!r}, got {answer.get('path')!r}")
        if unreadable:
            problems.append(f"state after the deploy unreadable by the SDK: {unreadable}")
        if api_diff:
            problems.append(f"API state changed: {api_diff}")
        if stored_diff:
            problems.append(f"stored state changed: {stored_diff}")
        if rev_a != rev_b:
            problems.append(f"cluster revision {rev_b} -> {rev_a}")
        if ver_a != ver_b:
            problems.append(f"versions {ver_b} -> {ver_a}")
        if list_a != list_b:
            problems.append("apps or jobs list changed")
    else:
        if answer["kind"] != "accepted":
            problems.append(f"expected a commit, got {short(answer)}")
        else:
            if rev_a != rev_b + 1:
                problems.append(f"revision {rev_b} -> {rev_a}, expected +1 for one deploy")
            if answer.get("revision") != rev_a:
                problems.append(f"receipt revision {answer.get('revision')} != cluster revision {rev_a}")
            for e in declared:
                sp = e["spec"]
                got = c.apps.get(sp["id"]) if e["kind"] == "app" else c.jobs.get(sp["id"])
                if got.version != rev_a:
                    problems.append(f"{sp['id']}: version {got.version} != revision {rev_a}")
                if dict(got.labels).get("gen") != "1":
                    problems.append(f"{sp['id']}: labels {dict(got.labels)}")
                if e["kind"] == "job":
                    if sorted(got.on) != sorted(sp["on"]):
                        problems.append(f"{sp['id']}: on {list(got.on)} != {sp['on']}")
                    if parse_ms(got.timeout) != sp.get("timeout", 3_600_000):
                        problems.append(f"{sp['id']}: timeout {got.timeout}")
            stray = [k for k in (api_diff or []) if owner_ids(k) is not None and owner_ids(k) not in ids]
            if stray:
                problems.append(f"changed keys outside the declared ids: {stray}")
        if any(v is None for v in ver_a.values()):
            problems.append("a declared id is missing after the deploy")
    if META:
        rec["state_meta_changes"] = lib.meta_changes(meta_b, meta_a) if meta_a else None
    rec["ok"] = not problems
    rec["problems"] = problems
    log(f"row {n:2d} {layer:3s} {mode:5s} expect {row['expect']:6s} -> {answer.get('kind'):8s} "
        f"{('stage ' + str(answer.get('stage')) + ' ' + str(answer.get('status')) + ' ' + str(answer.get('code')) + ' ' + str(answer.get('path'))) if answer.get('kind') == 'refused' else ''} "
        f"rev {rev_b}->{rev_a} {'OK' if rec['ok'] else 'FAIL ' + '; '.join(problems)}")
    return rec


def parse_ms(text):
    from nabedra_container_apps._units import parse_duration_ms
    return parse_duration_ms(text)


# ------------------------------------------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--rows", default="")
    ap.add_argument("--meta", action="store_true")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    only = {int(x) for x in args.rows.split(",") if x}
    global META
    META = args.meta
    logf = open(out / "check.log", "a")

    def log(msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        logf.write(line + "\n")
        logf.flush()

    log(f"uptime {uptime()}")
    c = lib.sdk(SDK_NODE)
    raw = Raw(RAW_NODE).connect()
    info = live.cli("m1", "cluster", "status")
    log("cluster status (m1): " + short(info, 400))
    records = []
    t_start = time.time()
    for row in rows():
        if only and row["n"] not in only:
            continue
        for layer in ("raw", "sdk"):
            for mode in ("alone", "batch"):
                try:
                    rec = invoke(row, layer, mode, c, raw, log)
                except Exception as e:  # noqa: BLE001
                    rec = dict(row=row["n"], layer=layer, mode=mode, ok=False, problems=[f"harness: {type(e).__name__}: {e}"])
                    log(f"row {row['n']} {layer} {mode} HARNESS ERROR {type(e).__name__}: {e}")
                    try:
                        raw.close()
                    except Exception:  # noqa: BLE001
                        pass
                    raw = Raw(RAW_NODE).connect()
                records.append(rec)
        log(f"uptime {uptime()}")
    (out / "records.json").write_text(json.dumps(records, indent=1, sort_keys=True, default=str))
    bad = [r for r in records if not r.get("ok")]
    log(f"invocations {len(records)}, meeting the expectation {len(records) - len(bad)}, not {len(bad)}; {time.time() - t_start:.0f} s")
    for r in bad:
        log(f"  not met: row {r['row']} {r['layer']} {r['mode']}: {'; '.join(r.get('problems', []))[:300]}")
    log(f"uptime {uptime()}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
