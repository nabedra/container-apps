#!/usr/bin/env python3
"""EDGE-014: size limits at the boundary, live cluster of 3 controllers (m1, m2, m4) and a worker (m3).
Expectations: EXPECTATIONS.txt (fixed before the counted run).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... LIVE_WORK=... python3 check.py OUT_DIR [--mode product|control]

Part A: deploy bodies of 4,194,304 and 4,194,305 bytes through each controller (raw), the SDK and the CLI.
Part B: an environment entry of 131,072 and 131,073 bytes, 3 pods, printenv in each container, five refusals on an
existing app and five on a new one, a dry-run table.
Exit status 1 when any judged line fails (the control is expected to).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--mode", default="product")
ARGS = ap.parse_args()

import lib14 as L  # noqa: E402
from lib14 import expect, info, say  # noqa: E402

L.configure(["m1", "m2", "m4"], ["m1", "m2", "m3", "m4"], ARGS.out)
nca = L.nca
live = L.live
CONTROL = ARGS.mode == "control"

T = 4_194_304          # 4 MiB
VAL = 131_000          # bytes of each filler env value
PER_APP = 4            # env entries per app
ENTRY_MAX = 131_072    # NAME=value plus the terminating byte
NAME = "EDGE14_ENTRY"
WORK = Path(live.WORK)
ALPH = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789=$ `'#%&+/"
CMD_B = ["sh", "-c", f'printenv {NAME} | sha256sum; trap "exit 0" TERM; while :; do sleep 1; done']


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def pseudo(seed: str, n: int) -> str:
    out: list[str] = []
    ctr = 0
    while len(out) < n:
        d = hashlib.sha256(f"{seed}:{ctr}".encode()).digest()
        ctr += 1
        out += [ALPH[b % len(ALPH)] for b in d]
    s = out[:n]
    if n >= 1:
        s[0] = "A"
    if n >= 2:
        s[-1] = "Z"
    return "".join(s)


def enc(body) -> bytes:
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def body_dict(apps, dry: bool = False) -> dict:
    return {"resources": [{"kind": "app", "spec": a.to_dict()} for a in apps], "refresh_images": False, "dry_run": dry, "adopt": []}


def raw_len(apps) -> int:
    return len(enc(body_dict(apps)))


def cli_text(apps) -> str:
    return json.dumps({"resources": [{"kind": "app", "spec": a.to_dict()} for a in apps]}, separators=(",", ":"), ensure_ascii=False,
                      sort_keys=True)


def cli_file_len(apps) -> int:
    return len(cli_text(apps).encode("utf-8"))


def cli_body_len(apps) -> int:
    """What `nca deploy -f` sends: the file's object re-serialized with the four fields the CLI adds (daemon/src/cli/mod.rs
    `deploy`; serde_json writes the keys in this order and without spaces)."""
    r = json.dumps([{"kind": "app", "spec": a.to_dict()} for a in apps], separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return len(('{"adopt":[],"dry_run":false,"refresh_images":false,"resources":' + r + ',"review_token":null}').encode("utf-8"))


class Doc:
    """A deploy document of scale-0 apps: M env entries of VAL bytes (PER_APP per app), the last one tuned so that
    `measure(apps)` equals the target. `apps(extra)` makes the last value `extra` characters (bytes: ASCII) longer."""

    def __init__(self, tag: str, total: int, measure=raw_len):
        self.tag, self.total, self.measure = tag, total, measure
        self.cache: dict[int, str] = {}
        self.M = 1
        self.r = 1
        self._fit()

    def full(self, i: int) -> str:
        if i not in self.cache:
            self.cache[i] = pseudo(f"{self.tag}:{i}", VAL)
        return self.cache[i]

    def apps(self, extra: int = 0):
        out = []
        for j in range((self.M + PER_APP - 1) // PER_APP):
            env = {}
            for i in range(j * PER_APP, min(self.M, (j + 1) * PER_APP)):
                last = i == self.M - 1
                env[f"E{i:02d}"] = pseudo(f"{self.tag}:last", self.r + extra) if last else self.full(i)
            out.append(L.App(f"e14-{self.tag}-{j:02d}", image=L.FIX, command=["sleep", "3600"], port=None, reserved_cpu=0.05,
                             reserved_memory="16Mi", scale=0, env=env))
        return out

    def _fit(self) -> None:
        m0 = max(1, self.total // (VAL + 20) - 1)
        for M in range(m0, m0 + 6):
            self.M, self.r = M, 1
            r = self.total - self.measure(self.apps()) + 1
            if 2 <= r <= VAL - 2:
                self.r = r
                break
        else:
            raise RuntimeError("no fit")
        got = self.measure(self.apps())
        if got != self.total:
            raise RuntimeError(f"fit {got} != {self.total}")

    @property
    def napps(self) -> int:
        return (self.M + PER_APP - 1) // PER_APP

    def ids(self) -> list[str]:
        return [f"e14-{self.tag}-{j:02d}" for j in range(self.napps)]


# ── judging helpers ──────────────────────────────────────────────────────────────────────────────────────

def stable_snapshot(watch=None, limit: float = 90.0):
    s, secs = L.wait_equal(watch, limit=limit)
    return s, secs


def read_back(doc_apps, label: str) -> None:
    """Every env entry of every app, read through all 3 controllers, equals what was sent (sha256 of the compared values)."""
    n_entries, bad = 0, []
    for m in L.CTRL:
        for a in doc_apps:
            r = L.raw(m, "GET", f"/v3/apps/{a.id}")
            if r["status"] != 200:
                bad.append(f"{m}:{a.id}:{r['status']}")
                continue
            got = json.loads(r["text"]).get("env", {})
            want = a.to_dict()["env"]
            for k, v in want.items():
                n_entries += 1
                if got.get(k) != v:
                    bad.append(f"{m}:{a.id}:{k}")
    expect(label[0], not bad, f"{label[1]}: {n_entries} env entries of {len(doc_apps)} apps read through 3 controllers equal what was sent",
           f"differ: {bad[:6]}" if bad else "")


def refused(res: dict) -> tuple[bool, str]:
    code, msg = L.err_of(res)
    return res["status"] == 400 and code == "invalid", f"status={res['status']} code={code} msg={msg[:110]}"


def judge_unchanged(tag: str, where: str, before: dict, after: dict, ev_window: dict | None = None) -> None:
    d = L.diff_snap(before, after)
    x = L.across(after)
    a = after[L.CTRL[0]]["api"]
    expect(tag, not d, f"{where}: cluster revision, apps.list, events and stored state of m1, m2, m4 equal to before",
           f"differs: {d[:8]}" if d else f"revision {a['revision']} apps {a['apps'][0]} events {a['events']}")
    expect(tag, not x, f"{where}: the three controllers agree after the call", f"differs: {x[:8]}" if x else "")
    if ev_window is not None:
        n = L.container_event_count(ev_window)
        bad_rc = [m for m, v in ev_window.items() if v["rc"] != 0]
        expect(tag, n == 0 and not bad_rc, f"{where}: 0 container events on m1..m4 in the window", f"events {n} rc!=0 {bad_rc}")


def post_commit(m: str, body: bytes) -> dict:
    """A deploy that is expected to commit. An answer 504 `unknown_outcome` (a leader change during the call) says nothing
    about the product's limit: the call is repeated once with the same Idempotency-Key, and both answers are logged."""
    idem = uuid.uuid4().hex
    res = L.raw_bytes(m, "POST", "/v3/deploy", body, idem=idem)
    if res["status"] == 504 and L.err_of(res)[0] == "unknown_outcome":
        info("504 unknown_outcome on a commit; repeated once with the same Idempotency-Key", first=res["text"][:200], leader=L.leader_machine(), uptime=uptime())
        res2 = L.raw_bytes(m, "POST", "/v3/deploy", body, idem=idem)
        res2["first_status"] = 504
        return res2
    return res


# ── part A ───────────────────────────────────────────────────────────────────────────────────────────────

def part_a(leader: str, followers: list[str]) -> None:
    info("part A start", uptime=uptime(), leader=leader, followers=followers)
    ctrls = [leader] + followers
    sdk_cl = L.Cl(leader)
    base, _ = stable_snapshot()
    a0 = base[leader]["api"]
    expect("A0", a0["revision"] == 0 and a0["apps"][0] == 0, "setup: a new cluster, revision 0, no app", f"revision {a0['revision']} apps {a0['apps'][0]}")
    cur = base
    for k, m in enumerate(ctrls):
        lead_now = L.leader_machine()
        role = "leader" if m == lead_now else "follower"
        L.jl(kind="role", controller=m, leader_at_call=lead_now)
        doc = Doc(f"k{k}", T)
        ok_body = enc(body_dict(doc.apps()))
        over1 = enc(body_dict(doc.apps(extra=1)))
        over2 = ok_body + b" "
        expect("A0", (len(ok_body), len(over1), len(over2)) == (T, T + 1, T + 1),
               f"{m} ({role}): bodies built: {len(ok_body)} / {len(over1)} / {len(over2)} bytes, {doc.napps} apps, {doc.M} entries",
               f"last entry {doc.r} bytes")
        # 4,194,305 bytes, two kinds: one more character in the last env value, one trailing space
        for name, body in (("one more env character", over1), ("one trailing space", over2)):
            before = cur
            t0 = time.time()
            res = L.raw_bytes(m, "POST", "/v3/deploy", body)
            ok, det = refused(res)
            expect("A2", res["sent"] == T + 1 and ok, f"{m} ({role}): body of {res['sent']} bytes ({name}) answers 400 invalid", det)
            after, _ = stable_snapshot()
            judge_unchanged("A2", f"{m} ({role}) {name}", before, after)
            L.jl(kind="call", where=f"raw/{m}/{name}", sent=res["sent"], status=res["status"], t0=res["t0"], t1=res["t1"], uptime=uptime())
            cur = after
        if k == 0:
            lo = enc(body_dict(doc.apps(extra=-1)))
            before = cur
            res = post_commit(m, lo)
            expect("A5", res["sent"] == T - 1 and res["status"] == 200, f"{m} ({role}): body of {res['sent']} bytes (one byte less) answers 200", f"status {res['status']} {res['text'][:100]}")
            after, secs = stable_snapshot()
            b, a = before[leader]["api"], after[leader]["api"]
            expect("A5", a["revision"] == b["revision"] + 1 and a["apps"][0] == b["apps"][0] + doc.napps,
                   f"{m}: revision {b['revision']} -> {a['revision']}, apps {b['apps'][0]} -> {a['apps'][0]} (+{doc.napps})")
            cur = after
        # 4,194,304 bytes
        before = cur
        t0 = time.time()
        res = post_commit(m, ok_body)
        t1 = time.time()
        try:
            ans = json.loads(res["text"])
        except ValueError:
            ans = {}
        ch = ans.get("changes") or []
        expect("A1", res["sent"] == T and res["status"] == 200, f"{m} ({role}): body of {res['sent']} bytes answers 200 with a deployment",
               f"status {res['status']} id {ans.get('id')} changes {len(ch)} {res['text'][:100] if res['status'] != 200 else ''}")
        after, secs = stable_snapshot()
        b, a = before[leader]["api"], after[leader]["api"]
        expect("A1", a["revision"] == b["revision"] + 1, f"{m} ({role}): cluster revision {b['revision']} -> {a['revision']} (one revision)")
        if k != 0:
            expect("A1", a["apps"][0] == b["apps"][0] + doc.napps and len(ch) == doc.napps,
                   f"{m} ({role}): apps.list {b['apps'][0]} -> {a['apps'][0]} (+{doc.napps}), {len(ch)} changes in the answer")
        else:
            expect("A1", a["apps"][0] == b["apps"][0] and len(ch) >= 1, f"{m} ({role}): apps.list unchanged at {a['apps'][0]} (the apps exist), {len(ch)} change(s) in the answer")
        expect("A1", a["events"][0] > b["events"][0], f"{m} ({role}): events {b['events']} -> {a['events']}")
        x = L.across(after)
        expect("A1", not x, f"{m} ({role}): the three controllers agree after the commit (settled in {secs:.1f} s)", f"differs: {x[:8]}" if x else "")
        read_back(doc.apps(), ("A1", f"{m} ({role}) applied document"))
        L.jl(kind="call", where=f"raw/{m}/ok", sent=res["sent"], status=res["status"], t0=round(t0, 3), t1=round(t1, 3), seconds=round(t1 - t0, 2), uptime=uptime())
        cur = after

    # SDK at the leader
    info("A3 sdk", uptime=uptime())
    doc = Doc("sdk", T)
    before = cur
    n0 = len(sdk_cl.sizes)
    try:
        sdk_cl.c.deploy(*doc.apps(extra=1))
        o = {"ok": True}
    except Exception as e:  # noqa: BLE001
        o = {"ok": False, "exact": type(e), "status": getattr(e, "status", None), "code": getattr(e, "code", None), "msg": str(e)[:160]}
    sizes = sdk_cl.sizes[n0:]
    expect("A3", not o["ok"] and o["exact"] is nca.ValidationError and sizes == [T + 1],
           f"SDK cluster.deploy of {sizes} bytes raises exactly ValidationError", f"{o}")
    after, _ = stable_snapshot()
    judge_unchanged("A3", "SDK 4,194,305", before, after)
    n0 = len(sdk_cl.sizes)
    d = sdk_cl.c.deploy(*doc.apps())
    sizes = sdk_cl.sizes[n0:]
    after2, secs = stable_snapshot()
    b, a = after[leader]["api"], after2[leader]["api"]
    expect("A3", sizes == [T] and a["revision"] == b["revision"] + 1 and a["apps"][0] == b["apps"][0] + doc.napps,
           f"SDK cluster.deploy of {sizes} bytes commits: revision {b['revision']} -> {a['revision']}, apps +{a['apps'][0] - b['apps'][0]} (deployment {d.id})")
    read_back(doc.apps(), ("A3", "SDK applied document"))
    cur = after2
    sdk_cl.close()

    # CLI at the leader
    info("A4 cli", uptime=uptime())
    L.add_cli_context("e14", leader)
    doc = Doc("cli", T, measure=cli_body_len)
    over_f, ok_f = WORK / "e14-cli-over.json", WORK / "e14-cli-ok.json"
    over_f.write_text(cli_text(doc.apps(extra=1)))
    ok_f.write_text(cli_text(doc.apps()))
    info("cli files", ok_file=ok_f.stat().st_size, over_file=over_f.stat().st_size, ok_body=cli_body_len(doc.apps()), over_body=cli_body_len(doc.apps(extra=1)))
    before = cur
    r = L.run_cli(["deploy", "-f", str(over_f)])
    expect("A4", r["rc"] == 1 and r["stderr"].startswith("error: invalid:"), "CLI `nca deploy -f` with a sent body of 4,194,305 bytes exits 1 with `error: invalid:`", f"rc {r['rc']} {r['stderr'][:140]!r}")
    after, _ = stable_snapshot()
    judge_unchanged("A4", "CLI 4,194,305", before, after)
    r = L.run_cli(["deploy", "-f", str(ok_f)])
    expect("A4", r["rc"] == 0, "CLI `nca deploy -f` with a sent body of 4,194,304 bytes exits 0", f"rc {r['rc']} {r['stdout'][:100]!r} {r['stderr'][:140]!r}")
    after2, secs = stable_snapshot()
    b, a = after[leader]["api"], after2[leader]["api"]
    expect("A4", a["revision"] == b["revision"] + 1 and a["apps"][0] == b["apps"][0] + doc.napps, f"CLI: revision {b['revision']} -> {a['revision']}, apps +{a['apps'][0] - b['apps'][0]}")
    read_back(doc.apps(), ("A4", "CLI applied document"))
    cur = after2
    # beside the record: the file sizes themselves
    docf = Doc("clf", T, measure=cli_file_len)
    f_exact, f_over = WORK / "e14-clf-exact.json", WORK / "e14-clf-over.json"
    f_exact.write_text(cli_text(docf.apps()))
    f_over.write_text(cli_text(docf.apps(extra=1)))
    before = cur
    r = L.run_cli(["deploy", "-f", str(f_exact)])
    info("B-side file of exactly 4,194,304 bytes", file_bytes=f_exact.stat().st_size, body_bytes=cli_body_len(docf.apps()), rc=r["rc"], stderr=r["stderr"][:200], stdout=r["stdout"][:100])
    after, _ = stable_snapshot()
    info("B-side file exact: snapshot differs", diff=L.diff_snap(before, after)[:6])
    cur = after
    before = cur
    r = L.run_cli(["deploy", "-f", str(f_over)])
    info("B-side file of 4,194,305 bytes", file_bytes=f_over.stat().st_size, rc=r["rc"], stderr=r["stderr"][:200], stdout=r["stdout"][:100])
    after, _ = stable_snapshot()
    info("B-side file over: snapshot differs", diff=L.diff_snap(before, after)[:6])
    cur = after
    for f in (over_f, ok_f, f_exact, f_over):
        f.unlink(missing_ok=True)


# ── part B ───────────────────────────────────────────────────────────────────────────────────────────────

def entry_value(name: str, total: int) -> str:
    """A text of exactly total - len(name) - 2 bytes in UTF-8, with 2-, 3- and 4-byte characters, no NUL, no newline, no quote."""
    want = total - len(name) - 2
    cyc = ["\u00e9", "\u65e5", "\U0001F642", "a", "=", "$", "b", "`", "c", "'"]
    out, used, i = ["A"], 1, 0
    while want - used > 0:
        ch = cyc[i % len(cyc)]
        i += 1
        n = len(ch.encode())
        if used + n > want - 1:
            ch, n = "z", 1
        out.append(ch)
        used += n
    s = "".join(out)
    assert len(s.encode()) == want, (len(s.encode()), want)
    return s


def mkenv(app_id: str, scale: int, value: str, name: str = NAME):
    return L.App(app_id, image=L.FIX, command=CMD_B, port=None, reserved_cpu=0.05, reserved_memory="16Mi", scale=scale, env={name: value})


def deploy_raw(m: str, apps, dry: bool = False) -> dict:
    return L.raw_bytes(m, "POST", "/v3/deploy", enc(body_dict(apps, dry)))


def deploy_cli(apps, fname: str) -> dict:
    f = WORK / fname
    f.write_text(cli_text(apps))
    try:
        return L.run_cli(["deploy", "-f", str(f)])
    finally:
        f.unlink(missing_ok=True)


def check_running(cl: L.Cl, app_id: str, want: str, scale: int, tag: str, how: str) -> None:
    """printenv in each container of the app returns the value byte for byte; the startup log line holds its sha256."""
    secs = L.settle(cl, app_id)
    pods = json.loads(L.raw(cl.m, "GET", f"/v3/apps/{app_id}/pods")["text"])["items"]
    ready = [p for p in pods if p.get("ready")]
    expect(tag, len(ready) == scale, f"{how}: {app_id} has {len(ready)} of {scale} pods ready after {secs:.1f} s", f"states {[p['state'] for p in pods]}")
    want_b = (want + "\n").encode()
    want_sha = hashlib.sha256(want_b).hexdigest()
    machines = sorted({f"m{int(p['machine_id'], 16)}" for p in ready if p.get("machine_id")})
    info(f"{app_id} pods", machines=machines, pods=[p["id"] for p in ready])
    seen = 0
    for mach in ("m1", "m2", "m3", "m4"):
        for cid, cname, status in L.containers_of(mach, app_id):
            if not status.startswith("Up"):
                continue
            rc, out, err = L.printenv_in(mach, cid, NAME)
            seen += 1
            expect(tag, rc == 0 and out == want_b and hashlib.sha256(out).hexdigest() == want_sha,
                   f"{how}: {app_id} on {mach} ({cname}): printenv returns {len(out)} bytes, sha256 {hashlib.sha256(out).hexdigest()[:16]} (sent {len(want_b)} bytes, {want_sha[:16]})",
                   f"rc {rc} {err}")
    expect(tag, seen == scale, f"{how}: {app_id}: {seen} running containers read, {scale} expected on machines {machines}")
    for p in ready:
        line = None
        for _ in range(30):
            with cl.c.apps.logs(app_id, pod_id=p["id"]) as lg:
                for x in lg:
                    if re.fullmatch(r"[0-9a-f]{64}  -", x.message):
                        line = x.message[:64]
            if line:
                break
            time.sleep(1)
        expect(tag, line == want_sha, f"{how}: {app_id} pod {p['id']}: the container's own `printenv | sha256sum` is {str(line)[:16]}, expected {want_sha[:16]}")
    got = json.loads(L.raw(cl.m, "GET", f"/v3/apps/{app_id}")["text"]).get("env", {}).get(NAME)
    expect(tag, got == want, f"{how}: {app_id}: apps.get returns the {len(want.encode())}-byte value byte for byte")


def observe_failure(app_id: str, label: str) -> bool:
    """Control only: whether a container of the app fails to start, read for up to 60 s."""
    t_end = time.monotonic() + 60
    found = False
    while time.monotonic() < t_end:
        r = L.raw(L.CTRL[0], "GET", f"/v3/apps/{app_id}/pods")
        pods = json.loads(r["text"])["items"] if r["status"] == 200 else []
        states = [(p["state"], (p.get("message") or "")[:120]) for p in pods]
        failed_ev = [e for e in L.pages(L.CTRL[0], "/v3/events") if e.get("type") == "pod.failed" and e.get("app_id") == app_id]
        if any(s == "failed" for s, _ in states) or failed_ev:
            found = True
            info(f"{label}: container fails to start", pods=states, pod_failed_events=len(failed_ev), sample=(failed_ev[0].get("data") if failed_ev else None))
            break
        time.sleep(2)
    if not found:
        info(f"{label}: no failure seen in 60 s", pods=states)
    return found


def part_b(leader: str, followers: list[str]) -> None:
    info("part B start", uptime=uptime())
    ctrls = [leader] + followers
    cl = L.Cl(leader)
    V = entry_value(NAME, ENTRY_MAX)
    VBIG = V + "x"
    assert len(NAME) + 1 + len(V.encode()) + 1 == ENTRY_MAX and len(NAME) + 1 + len(VBIG.encode()) + 1 == ENTRY_MAX + 1
    info("values", value_bytes=len(V.encode()), value_chars=len(V), sha256_with_newline=hashlib.sha256((V + "\n").encode()).hexdigest(), big_bytes=len(VBIG.encode()))
    # B1: the entry of exactly 131,072 bytes
    t0 = time.time()
    d = cl.c.deploy(mkenv("e14-envs3", 3, V))
    info("B1 sdk deploy", deployment=d.id, revision=d.revision, seconds=round(time.time() - t0, 2))
    check_running(cl, "e14-envs3", V, 3, "B1", "SDK cluster.deploy at the leader")
    f1 = followers[0]
    res = deploy_raw(f1, [mkenv("e14-envraw", 1, V)])
    expect("B1", res["status"] == 200, f"raw deploy of the 131,072-byte entry through follower {f1} answers 200", f"status {res['status']} {res['text'][:100] if res['status'] != 200 else ''}")
    check_running(cl, "e14-envraw", V, 1, "B1", f"raw through {f1}")
    r = deploy_cli([mkenv("e14-envcli", 1, V)], "e14-env-cli.json")
    expect("B1", r["rc"] == 0, "`nca deploy -f` of the 131,072-byte entry exits 0", f"rc {r['rc']} {r['stdout'][:80]!r} {r['stderr'][:140]!r}")
    check_running(cl, "e14-envcli", V, 1, "B1", "CLI nca deploy -f at the leader")
    watch = ["e14-envs3", "e14-envraw", "e14-envcli", "e14-envnew"]
    cur, secs = stable_snapshot(watch)
    info("part B baseline", settled_s=round(secs, 1), revision=cur[leader]["api"]["revision"], events=cur[leader]["api"]["events"], pod_failed=cur[leader]["api"]["pod_failed"])
    expect("B1", cur[leader]["api"]["pod_failed"] == 0, "no pod.failed event in the cluster after the three accepted deployments", f"{cur[leader]['api']['pod_failed']}")

    accepted: list[tuple[str, str]] = []

    def five(app_id: str, tag: str, label: str, scale: int) -> None:
        nonlocal cur
        calls = [(f"raw/{m}", m) for m in ctrls] + [("sdk", leader), ("cli", leader)]
        for how, m in calls:
            before = cur
            t_from = time.time()
            if how.startswith("raw"):
                res = deploy_raw(m, [mkenv(app_id, scale, VBIG)])
                ok, det = refused(res)
                ok = ok and res["text"].find(f'resources[0].env[\\"{NAME}\\"]') >= 0
                det += f" path-in-answer={'resources[0].env' in res['text']}"
                status = res["status"]
                acc = status == 200
            elif how == "sdk":
                n0 = cl.n
                try:
                    cl.c.deploy(mkenv(app_id, scale, VBIG))
                    ok, det, status, acc = False, "accepted", 200, True
                except Exception as e:  # noqa: BLE001
                    acc = False
                    ok = type(e) is nca.ValidationError and getattr(e, "status", None) == 400 and NAME in str(getattr(e, "path", "") or "")
                    det = f"{type(e).__name__} status={getattr(e, 'status', None)} requests={cl.n - n0} {str(e)[:100]}"
                    status = getattr(e, "status", None)
            else:
                res = deploy_cli([mkenv(app_id, scale, VBIG)], "e14-env-cli-big.json")
                ok = res["rc"] == 1 and res["stderr"].startswith("error: invalid:")
                det = f"rc {res['rc']} {res['stderr'][:150]!r}"
                status = 400 if ok else res["rc"]
                acc = res["rc"] == 0
            expect(tag, ok, f"{label} {how}: entry of {ENTRY_MAX + 1} bytes is refused invalid", det)
            if acc:
                accepted.append((app_id, how))
            after, _ = stable_snapshot(watch, limit=60)
            ev = L.docker_events(t_from - 1, time.time() + 4)
            judge_unchanged(tag, f"{label} {how}", before, after, ev)
            ap_ = after[leader]["api"]
            expect(tag, ap_["pod_failed"] == 0, f"{label} {how}: 0 pod.failed events in the cluster", f"{ap_['pod_failed']}")
            L.jl(kind="call", where=f"{label}/{how}", status=status, t0=round(t_from, 3), t1=round(time.time(), 3), uptime=uptime())
            cur = after

    five("e14-envs3", "B2", "update of e14-envs3", 3)
    five("e14-envnew", "B3", "new app e14-envnew", 1)
    for m in ctrls:
        r = L.raw(m, "GET", "/v3/apps/e14-envnew")
        expect("B3", r["status"] == 404, f"{m}: GET /v3/apps/e14-envnew answers 404 (the app does not exist)", f"{r['status']}")
    names = [(mach, c[1]) for mach in ("m1", "m2", "m3", "m4") for c in L.containers_of(mach, "e14-envnew")]
    expect("B3", not names, "no container named for e14-envnew on m1..m4", f"{names}")
    if accepted:
        info("oversized entries were accepted", calls=accepted)
        if CONTROL:
            found = observe_failure("e14-envnew", "control e14-new") if any(a == "e14-envnew" for a, _ in accepted) else False
            expect("C2", found, "control: the container of the accepted oversized entry fails to start (pod failed or pod.failed event)")
            found = observe_failure("e14-envs3", "control e14-s3") if any(a == "e14-envs3" for a, _ in accepted) else False
            expect("C2", found, "control: the updated e14-s3 pods fail to start (pod failed or pod.failed event)")
    # B4: the boundary for three name lengths, as dry runs (nothing is committed)
    before_rev = L.raw(leader, "GET", "/v3/cluster/status")["text"]
    for n in (1, 13, 64):
        name = "E" if n == 1 else ("ENTRYNAME0123" if n == 13 else "N" * 64)
        for total, want in ((ENTRY_MAX, 200), (ENTRY_MAX + 1, 400)):
            val = "v" * (total - n - 2)
            res = deploy_raw(leader, [mkenv("e14-dry", 1, val, name)], dry=True)
            code, _ = L.err_of(res)
            expect("B4", res["status"] == want and (want == 200 or code == "invalid"), f"dry run: name of {n} bytes, entry of {total} bytes answers {want}", f"status {res['status']} {code}")
    after_rev = L.raw(leader, "GET", "/v3/cluster/status")["text"]
    expect("B4", json.loads(before_rev)["revision"] == json.loads(after_rev)["revision"] or CONTROL, "the dry runs commit nothing: cluster revision equal", f"{json.loads(before_rev)['revision']} -> {json.loads(after_rev)['revision']}")
    cl.close()


def main() -> int:
    info("start", mode=ARGS.mode, uptime=uptime())
    leader = L.leader_machine()
    followers = [m for m in L.CTRL if m != leader]
    info("leader", leader=leader, followers=followers)
    part_a(leader, followers)
    part_b(leader, followers)
    info("end", uptime=uptime())
    txt = L.summary_text()
    (Path(ARGS.out) / "summary.txt").write_text(txt + "\n")
    print(txt)
    return 1 if L.FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
