#!/usr/bin/env python3
"""EDGE-010: a malformed declaration is refused whole.

Runs on the WSL host against the cluster of ``live prepare`` + ``live enroll`` (prefix and subnet from ``LIVE_PREFIX`` and
``LIVE_SUBNET_PREFIX``). The corpus (``corpus.py``), the reading of the record on 1.2.2 and the pass rules (``expectations.md``) were fixed
before the counted run. Usage: ``check.py --out DIR [--control] [--cases 1,2,...]``. The admin key is read in memory and never printed.
Exit 0 when every invocation meets its expectation, 1 otherwise.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import corpus  # noqa: E402
import lib  # noqa: E402
from lib import Raw, jdump, live, nca  # noqa: E402

errors = nca.errors
IMG, SUBNET = lib.IMAGE, live.SUBNET
MACHINES = ("m1", "m2", "m3", "m4")
CTL = lib.CONTROLLERS
SECRET = "edge010-secret"
LAYERS = ("raw", "cli", "sdk")


# ------------------------------------------------------------------------------------------------------------------ small helpers
def loadavg():
    return open("/proc/loadavg").read().split()[0]


def short(x, n=240):
    s = x if isinstance(x, str) else jdump(x)
    return s if len(s) <= n else s[:n] + "..."


def strip_request(msg):
    return re.sub(r" \(request req_[0-9a-f]+\)$", "", msg or "")


def names_path(got, p, f):
    full = f"resources[{p}].{f}"
    return bool(got) and (got == full or got.startswith(full + ".") or got.startswith(full + "["))


def inf_fill(x):
    if x == corpus.NONFINITE:
        return float("inf")
    if isinstance(x, list):
        return [inf_fill(v) for v in x]
    if isinstance(x, dict):
        return {k: inf_fill(v) for k, v in x.items()}
    return x


# ------------------------------------------------------------------------------------------------------------------ docker starts
class Starts:
    """One ``docker events`` (container ``start`` only) per machine, kept for the whole run; the count in a window is read from the files."""

    def __init__(self, out):
        self.procs, self.paths = {}, {}
        for m in MACHINES:
            path = out / f"docker-starts-{m}.log"
            f = open(path, "w")
            self.paths[m] = path
            self.procs[m] = subprocess.Popen(
                ["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container", "--filter", "event=start",
                 "--format", "{{.TimeNano}} {{.Actor.Attributes.name}}"], stdout=f, stderr=subprocess.DEVNULL)

    def count(self, t0_ns, t1_ns):
        """``{machine: [container names]}`` of the starts with ``t0_ns <= time <= t1_ns``."""
        out = {}
        for m in MACHINES:
            names = []
            for line in self.paths[m].read_text().splitlines():
                parts = line.split(" ", 1)
                if len(parts) == 2 and parts[0].isdigit() and t0_ns <= int(parts[0]) <= t1_ns:
                    names.append(parts[1])
            out[m] = names
        return out

    def stop(self):
        """Ends the listeners; returns ``{machine: True}`` for each one that was still running (a dead one saw nothing)."""
        alive = {m: p.poll() is None for m, p in self.procs.items()}
        for p in self.procs.values():
            p.terminate()
        return alive


# ------------------------------------------------------------------------------------------------------------------ transports
def post_text(rw, text):
    h = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3",
         "Idempotency-Key": uuid.uuid4().hex, "Content-Type": "application/json"}
    t0 = time.time()
    rw.conn.request("POST", "/v3/deploy", body=text.encode(), headers=h)
    resp = rw.conn.getresponse()
    data = resp.read()
    t1 = time.time()
    try:
        body = json.loads(data) if data else None
    except ValueError:
        body = data.decode(errors="replace")
    return resp.status, body, t1 - t0


def answer_of(status, body):
    if status == 200:
        return dict(kind="accepted", status=200, action=body.get("action") if isinstance(body, dict) else None,
                    revision=body.get("revision") if isinstance(body, dict) else None)
    err = body.get("error", {}) if isinstance(body, dict) else {}
    return dict(kind="refused", status=status, code=err.get("code"), path=err.get("path"), message=err.get("message"))


def do_raw(machine, raws, text, doc):
    try:
        status, body, secs = post_text(raws[machine], text)
    except Exception:  # noqa: BLE001  a closed connection: one new connection, one try
        raws[machine].close()
        raws[machine] = Raw(machine).connect()
        status, body, secs = post_text(raws[machine], text)
    a = answer_of(status, body)
    a["seconds"] = round(secs, 3)
    return a


def do_cli(machine, text, doc):
    t0 = time.time()
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", "deploy", "-f", "/dev/stdin"], input=text,
                       capture_output=True, text=True, timeout=300)
    secs = round(time.time() - t0, 3)
    if r.returncode == 0:
        try:
            body = json.loads(r.stdout)
        except ValueError:
            body = {}
        a = answer_of(200, body)
    else:
        try:
            err = json.loads(r.stderr).get("error", {})
        except ValueError:
            err = {"message": r.stderr.strip()[:300]}
        a = dict(kind="refused", status=None, code=err.get("code"), path=err.get("path"), message=strip_request(err.get("message")))
    a.update(exit=r.returncode, stdout_empty=(r.stdout == ""), seconds=secs)
    return a


def do_sdk(client, doc):
    body = {"resources": inf_fill(copy.deepcopy(doc["resources"])), "refresh_images": False, "dry_run": False, "adopt": []}
    t0 = time.time()
    try:
        data = client._transport.request("POST", "/v3/deploy", body, write="repeatable")
        a = dict(kind="accepted", status=200, action=(data or {}).get("action"), revision=(data or {}).get("revision"))
    except errors.ValidationError as e:
        a = dict(kind="refused", status=e.status, code=e.code, path=e.path, message=e.message, error_class="ValidationError")
    except Exception as e:  # noqa: BLE001
        a = dict(kind="other", error=f"{type(e).__name__}: {str(e)[:200]}")
    a["seconds"] = round(time.time() - t0, 3)
    return a


# ------------------------------------------------------------------------------------------------------------------ events
def events_after(raw, cursor):
    out, cur = [], cursor
    while True:
        status, body, _, _ = raw.call("GET", f"/v3/events?cursor={cur}&limit=1000")
        items = (body or {}).get("items", []) if status == 200 else []
        if not items:
            return out
        out.extend(items)
        cur = items[-1]["id"]


def foreground(items):
    return [e for e in items if e["type"] not in lib.BACKGROUND_EVENTS]


# ------------------------------------------------------------------------------------------------------------------ cleanup
def cleanup(c, ids, log):
    for i in ids:
        for what, fn in (("app", lambda: c.apps.remove(i, disconnect=True)), ("job", lambda: c.jobs.remove(i)),
                         ("webhook", lambda: c.webhooks.remove(i))):
            try:
                fn()
            except errors.NotFoundError:
                pass
            except Exception as e:  # noqa: BLE001
                log(f"cleanup {what} {i}: {type(e).__name__}: {str(e)[:120]}")


def exists(c, kind, i):
    try:
        {"app": c.apps.get, "job": c.jobs.get, "webhook": c.webhooks.get}[kind](i)
        return True
    except errors.NotFoundError:
        return False


def quiet(env, log, limit=180, calm=6):
    """Waits until no pod container of the corpus exists on any machine and no event has come for ``calm`` seconds (added after the counted
    run, where three cases began while the pods of the case before were still being stopped). ``(seconds waited, reached)``."""
    t0, calm_since = time.monotonic(), None
    while time.monotonic() - t0 < limit:
        left = sum(len(live.mx(m, "docker", "ps", "-aq", "--filter", r"name=^nca-e[0-9]{2}[abc]-").split()) for m in MACHINES)
        evs = events_after(env["raws"]["m1"], env.get("last", 0))
        if evs:
            env["last"] = evs[-1]["id"]
        if evs or left:
            calm_since = None
        elif calm_since is None:
            calm_since = time.monotonic()
        elif time.monotonic() - calm_since >= calm:
            return round(time.monotonic() - t0, 1), True
        time.sleep(2)
    log("quiet: not reached")
    return round(time.monotonic() - t0, 1), False


# ------------------------------------------------------------------------------------------------------------------ one case
def run_case(cs, env, log):
    c1, raws, clients, starts = env["c1"], env["raws"], env["clients"], env["starts"]
    n, p = cs["n"], corpus.position(cs)
    bad, _ = corpus.document(cs, True, IMG, SUBNET)
    good, _ = corpus.document(cs, False, IMG, SUBNET)
    text_bad, text_good = corpus.dumps(bad), corpus.dumps(good)
    ids = corpus.ids(n)
    cleanup(c1, ids, log)
    quiet_s, quiet_ok = quiet(env, log)
    before = lib.settled(c1, limit=60, every=3)
    last = env.get("last", 0)
    cursor = max([last] + [e["id"] for e in events_after(raws["m1"], last)])
    env["last"] = cursor
    t_start_ns = time.time_ns()
    prev = before
    seen_max = last  # the newest event seen before the settled dump (events that came during it count as "above the previous dump")
    recs = []
    for k, layer in enumerate(LAYERS):
        ctl = CTL[(n + k) % 3]
        load0 = loadavg()
        if layer == "raw":
            a = do_raw(ctl, raws, text_bad, bad)
        elif layer == "cli":
            a = do_cli(ctl, text_bad, bad)
        else:
            a = do_sdk(clients[ctl], bad)
        log(f"case {n:2d} {cs['cls']} {layer:3s} via {ctl} answer {short(a, 300)}")
        problems = []
        if a["kind"] != "refused" or a.get("code") != "invalid":
            problems.append(f"expected a refusal with code invalid, got {short(a)}")
        elif layer == "raw" and a.get("status") != 400:
            problems.append(f"expected status 400, got {a.get('status')}")
        elif layer == "cli" and (a.get("exit") != 1 or not a.get("stdout_empty")):
            problems.append(f"expected exit 1 and an empty stdout, got exit {a.get('exit')} stdout_empty {a.get('stdout_empty')}")
        elif layer == "sdk" and (a.get("status") != 400 or a.get("error_class") != "ValidationError"):
            problems.append(f"expected ValidationError 400, got {short(a)}")
        named = names_path(a.get("path"), p, cs["f"])
        if a["kind"] == "refused" and not named:
            problems.append(f"path not named: got {a.get('path')!r}, expected resources[{p}].{cs['f']} or below it")
        raw_a = recs[0]["answer"] if recs else None
        if layer == "cli" and raw_a and raw_a["kind"] == "refused" and a["kind"] == "refused":
            if a.get("path") != raw_a.get("path") or a.get("message") != raw_a.get("message"):
                problems.append(f"CLI answer differs from the raw one: path {a.get('path')!r} vs {raw_a.get('path')!r}, "
                                f"message {short(a.get('message'), 100)!r} vs {short(raw_a.get('message'), 100)!r}")
        after = lib.Snap(c1)
        t_end_ns = time.time_ns()
        api_diff, stored_diff = after.diff(prev)
        if api_diff:
            problems.append(f"API state changed: {api_diff}")
        if stored_diff:
            problems.append(f"stored state changed: {stored_diff}")
        rev_b, rev_a = prev.api["status/revision"], after.api["status/revision"]
        if rev_b != rev_a:
            problems.append(f"cluster revision {rev_b} -> {rev_a}")
        lists = {k2: sorted(x.id for x in getattr(c1, k2).list()) for k2 in ("apps", "jobs", "webhooks")}
        lists_before = {k2: sorted(k3.split("/", 1)[1] for k3 in prev.api if k3.startswith(k2 + "/")) for k2 in ("apps", "jobs", "webhooks")}
        if lists != lists_before:
            problems.append(f"lists changed: {lists_before} -> {lists}")
        new_events = events_after(raws["m1"], cursor)
        fg = foreground(new_events)
        if fg:
            problems.append(f"events after the cursor {cursor}: {[e['type'] for e in fg][:8]}")
        # state_meta by key: every key that differs from the dump before this refusal is named. The counters the daemon moves without a
        # request (lib.COUNTER_KEYS) are accepted only when an event came above the previous dump; any other key is a problem.
        meta_diff = after.meta_diff(prev)
        window = events_after(raws["m1"], seen_max)
        moved = sorted({k for ch in meta_diff.values() for k in ch})
        bad_keys = [k for k in moved if k not in lib.COUNTER_KEYS or not window]
        if bad_keys:
            problems.append(f"state_meta keys changed: { {m: {k: v for k, v in ch.items() if k in bad_keys} for m, ch in meta_diff.items()} }"
                            f" (events above the previous dump: {len(window)})")
        seen_max = max([seen_max] + [e["id"] for e in window])
        time.sleep(0.5)
        st = starts.count(t_start_ns, t_end_ns)
        n_starts = sum(len(v) for v in st.values())
        if n_starts:
            problems.append(f"container starts since the dump before: {st}")
        idem = lib.idem_delta(prev.stored, after.stored)
        rec = dict(case=n, cls=cs["cls"], label=cs["label"], layer=layer, controller=ctl, position=p, expected_path=f"resources[{p}].{cs['f']}",
                   answer=a, path_named=named, path_exact=a.get("path") == f"resources[{p}].{cs['f']}", revision_before=rev_b,
                   revision_after=rev_a, lists_equal=lists == lists_before, api_changed=api_diff, stored_changed=stored_diff,
                   state_meta_changed=meta_diff, state_meta_events_in_window=len(window),
                   idempotency_rows_added=idem, events_after_cursor=len(new_events), foreground_events=len(fg), container_starts=n_starts,
                   settled_before=before.ok, quiet_seconds=quiet_s, quiet_reached=quiet_ok, controllers_equal_before=len({jdump(after.stored[m]) for m in CTL}) == 1, load_1m=load0,
                   problems=problems, ok=not problems)
        recs.append(rec)
        log(f"case {n:2d} {cs['cls']} {layer:3s} rev {rev_b}->{rev_a} named {named} exact {rec['path_exact']} events {len(new_events)}"
            f"({len(fg)}) starts {n_starts} load {load0} {'OK' if rec['ok'] else 'FAIL ' + '; '.join(problems)[:300]}")
        prev = after
    # the twin
    ctl = CTL[n % 3]
    rev_b = c1.status().revision
    t0_ns = time.time_ns()
    a = do_raw(ctl, raws, text_good, good)
    problems = []
    if a["kind"] != "accepted":
        problems.append(f"twin refused: {short(a)}")
    rev_a = c1.status().revision
    if a["kind"] == "accepted":
        if rev_a != rev_b + 1:
            problems.append(f"twin: revision {rev_b} -> {rev_a}, expected +1")
        for item in good["resources"]:
            i = item["spec"]["id"]
            if not exists(c1, item["kind"], i):
                problems.append(f"twin: {item['kind']} {i} missing after the deploy")
    time.sleep(1.5)
    st = starts.count(t0_ns, time.time_ns())
    rec = dict(case=n, cls=cs["cls"], label=cs["label"], layer="twin", controller=ctl, answer=a, revision_before=rev_b, revision_after=rev_a,
               container_starts=sum(len(v) for v in st.values()), starts_by_machine={m: len(v) for m, v in st.items()}, load_1m=loadavg(),
               problems=problems, ok=not problems)
    recs.append(rec)
    log(f"case {n:2d} {cs['cls']} twin via {ctl} answer {short(a, 200)} rev {rev_b}->{rev_a} starts {rec['container_starts']} "
        f"{'OK' if rec['ok'] else 'FAIL ' + '; '.join(problems)[:300]}")
    cleanup(c1, ids, log)
    return recs


# ------------------------------------------------------------------------------------------------------------------ main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--control", action="store_true")
    ap.add_argument("--cases", default="")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    logf = open(out / "check.log", "a")

    def log(msg):
        line = f"{time.strftime('%H:%M:%S')} {msg}"
        print(line, flush=True)
        logf.write(line + "\n")
        logf.flush()

    log(f"uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    c1 = lib.sdk("m1")
    raws = {m: Raw(m).connect() for m in CTL}
    clients = {m: lib.sdk(m) for m in CTL}
    status = live.cli("m1", "cluster", "status")
    log("cluster status (m1): " + short(status, 500))
    c1.secrets.set(SECRET, os.urandom(12).hex())
    starts = Starts(out)
    time.sleep(1)
    env = dict(c1=c1, raws=raws, clients=clients, starts=starts)
    chosen = ({int(x) for x in args.cases.split(",") if x} if args.cases else set(corpus.CONTROL) if args.control else None)
    records = []
    t_start = time.time()
    for cs in corpus.CASES:
        if chosen is not None and cs["n"] not in chosen:
            continue
        try:
            records.extend(run_case(cs, env, log))
        except Exception as e:  # noqa: BLE001
            log(f"case {cs['n']} HARNESS ERROR {type(e).__name__}: {e}")
            records.append(dict(case=cs["n"], layer="harness", ok=False, problems=[f"harness: {type(e).__name__}: {e}"]))
            cleanup(c1, corpus.ids(cs["n"]), log)
            for m in CTL:
                try:
                    raws[m].close()
                except Exception:  # noqa: BLE001
                    pass
                raws[m] = Raw(m).connect()
    starts_total = {m: len(starts.count(0, time.time_ns())[m]) for m in MACHINES}
    listeners_alive = starts.stop()
    try:
        c1.secrets.remove(SECRET)
    except Exception as e:  # noqa: BLE001
        log(f"secret removal: {type(e).__name__}")
    (out / "records.json").write_text(json.dumps(records, indent=1, sort_keys=True, default=str))
    bad = [r for r in records if not r.get("ok")]
    log(f"docker start events seen in the whole run, by machine: {starts_total}; listeners still running at the end: {listeners_alive}")
    log(f"invocations {len(records)}, meeting the expectation {len(records) - len(bad)}, not {len(bad)}; {time.time() - t_start:.0f} s")
    for r in bad:
        log(f"  not met: case {r['case']} {r.get('layer')}: {'; '.join(r.get('problems', []))[:300]}")
    log(f"uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
