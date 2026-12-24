#!/usr/bin/env python3
"""COR-103: app and pod events follow causes. Run on the host against a live cluster (3 controllers + 1 worker).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py OUT_DIR [LABEL]

Everything is fixed before the run in EXPECTATIONS.md (same folder). Summary:

For each seed 1..20 (COR103_SEEDS overrides, for a shake-out) one scenario on three app ids of its own, all seeds at the
same time:
  A  deploy (2 pods) -> update (labels) -> one pod fails its ready probe for 60 s, then passes -> scale down to 1 ->
     apps.stop -> (after B and C) apps.remove
  B  a digest-pinned image that the registry does not hold (deployed after the stop of A)
  C  an image tag that cannot be resolved (must be refused, no event, no app)
The seed draws, for every call, the controller it goes through (m1, m2 or m4), the pause before each step (0..2 s), the
slot of the pod that fails its probe and the digest of B.  Events are read with GET /v3/events and judged per (type, subject).
"""
import collections
import gzip
import json
import os
import random
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import lib  # noqa: E402
from lib import call, CTRL, live  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
LABEL = sys.argv[2] if len(sys.argv) > 2 else "product"
os.makedirs(OUT, exist_ok=True)
SEEDS = [int(x) for x in os.environ.get("COR103_SEEDS", "").split(",") if x] or list(range(1, 21))
FAIL_FOR = 60.0          # the record: the ready probe fails for 60 s
SETTLE_AFTER_FAILED = 20.0   # watch B this long after its pod.failed (no second pod.failed may come)
IMG = f"{lib.REGISTRY}/live/busybox:stable"
LOG = open(os.path.join(OUT, "check.log"), "w")
RESULTS = {}
CALLS = []
CLOCK0 = time.time()
LOCK = threading.Lock()

HEALTH = r'''#!/bin/sh
case "$QUERY_STRING" in
  *probe=ready*) if [ -e /tmp/fail ]; then printf 'Status: 503 Service Unavailable\r\nContent-Type: text/plain\r\n\r\nfail\n'; exit 0; fi;;
esac
printf 'Status: 200 OK\r\nContent-Type: text/plain\r\n\r\nok\n'
'''
CMD = ('mkdir -p /www/cgi-bin; printf "%s" "$HEALTH_SH" > /www/cgi-bin/health; chmod +x /www/cgi-bin/health; '
       'trap "exit 0" TERM; httpd -p 8080 -h /www; while :; do sleep 1 & wait $!; done')


def say(*a):
    s = " ".join(str(x) for x in a)
    with LOCK:
        print(s, flush=True)
        LOG.write(s + "\n")
        LOG.flush()


def load():
    return open("/proc/loadavg").read().split()[0]


def check(name, ok, detail=""):
    RESULTS[name] = {"ok": bool(ok), "detail": detail}
    say(f"CHECK {'PASS' if ok else 'FAIL'}: {name}" + (f" -- {detail}" if detail else ""))


def api(seed, step, machine, method, path, body=None):
    st, j, raw, t_wall, dur = call(machine, method, path, body)
    with LOCK:
        CALLS.append({"seed": seed, "step": step, "controller": machine, "method": method, "path": path, "status": st,
                      "t_start": round(t_wall - CLOCK0, 3), "t_end": round(t_wall - CLOCK0 + dur, 3)})
    return st, j, raw


# --------------------------------------------------------------------------------------------- event collector
class Collector(threading.Thread):
    """Tails app.* and pod.* events through the three controllers in turn; every seed waits on what it has read."""

    def __init__(self):
        super().__init__(daemon=True)
        self.items, self.by_app, self.cursor = [], collections.defaultdict(list), 0
        self.stop, self.errors, self.turn = False, 0, 0

    def run(self):
        while not self.stop:
            m = CTRL[self.turn % 3]
            self.turn += 1
            try:
                new = lib.events(m, self.cursor)
            except Exception:
                self.errors += 1
                time.sleep(0.5)
                continue
            if new:
                with LOCK:
                    for e in new:
                        self.items.append(e)
                        if e.get("app_id"):
                            self.by_app[e["app_id"]].append(e)
                    self.cursor = new[-1]["id"]
            time.sleep(0.4)

    def count(self, app, typ, pod=None):
        with LOCK:
            return sum(1 for e in self.by_app.get(app, []) if e["type"] == typ and (pod is None or e["data"].get("pod_id") == pod))

    def first(self, app, typ, pod=None, after=0):
        with LOCK:
            for e in self.by_app.get(app, []):
                if e["type"] == typ and e["id"] > after and (pod is None or e["data"].get("pod_id") == pod):
                    return e
        return None


COL = Collector()


def wait_for(pred, timeout, every=0.5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        v = pred()
        if v:
            return v
        time.sleep(every)
    return pred()


def app_spec(app, scale, labels=None, image=None, plain=False):
    s = {"id": app, "image": image or IMG, "reserved_cpu": 0.02, "reserved_memory": 16 << 20, "scale": scale,
         "stop_timeout": 5000, "labels": labels or {}}
    if plain:
        s.update({"command": ["sleep", "3600"], "port": None})
    else:
        s.update({"command": ["sh", "-c", CMD], "env": {"HEALTH_SH": HEALTH}, "port": 8080, "health": "/cgi-bin/health"})
    return {"kind": "app", "spec": s}


# --------------------------------------------------------------------------------------------- one seed
def scenario(seed, res):
    rng = random.Random(seed)
    A, B, C = (f"c103-s{seed:02d}-{x}" for x in "abc")
    r = res[seed] = {"seed": seed, "A": A, "B": B, "C": C, "notes": [], "steps": {}}
    pick = lambda: rng.choice(CTRL)  # noqa: E731
    pause = lambda: time.sleep(rng.uniform(0, 2.0))  # noqa: E731
    fail_slot = rng.choice([0, 1])
    digest = "".join(rng.choice("0123456789abcdef") for _ in range(64))
    r["draw"] = {"fail_slot": fail_slot, "digest": digest}
    ctrl_used = []

    def mark(step):
        r["steps"][step] = round(time.time() - CLOCK0, 3)

    def via(step, method, path, body=None):
        m = pick()
        ctrl_used.append((step, m))
        return api(seed, step, m, method, path, body) + (m,)

    def note(s):
        r["notes"].append(s)
        say(f"seed {seed:02d}: {s}")

    time.sleep(rng.uniform(0, 3.0))
    mark("start")
    # 1. deploy A (2 pods)
    st, j, raw, m = via("deploy", "POST", "/v3/deploy", {"resources": [app_spec(A, 2)]})
    r["deploy"] = {"status": st, "action": (j or {}).get("action"), "via": m}
    mark("deploy")
    if st != 200:
        note(f"deploy A failed {st} {raw[:200]!r}")
        return
    if not wait_for(lambda: COL.count(A, "app.ready") >= 1, 240):
        note("harness: A never became ready within 240 s")
        return
    mark("ready1")
    st, j, _, m = via("pods1", "GET", f"/v3/apps/{A}/pods")
    pods = {p["slot"]: p for p in j["items"]}
    r["pods"] = {str(k): {"id": v["id"], "machine_id": v["machine_id"], "generation": v["generation"]} for k, v in pods.items()}
    if sorted(pods) != [0, 1]:
        note(f"harness: expected slots 0 and 1, got {sorted(pods)}")
        return
    # 2. update (labels only: no rollout)
    pause()
    st, j, raw, m = via("update", "POST", "/v3/deploy", {"resources": [app_spec(A, 2, labels={"tier": f"s{seed}"})]})
    r["update"] = {"status": st, "action": (j or {}).get("action"), "via": m}
    mark("update")
    wait_for(lambda: COL.count(A, "app.updated") >= 1, 30)
    # 3. one pod fails its ready probe for 60 s, then passes
    pause()
    victim = pods[fail_slot]
    machine = "m" + str(int(victim["machine_id"], 16))
    cname = f"nca-{A}-main-{fail_slot}-g{victim['generation']}"
    inner = ["docker", "exec", f"{live.PREFIX}-{machine}", "docker", "exec", cname]
    deg_before = COL.count(A, "app.degraded")
    t0 = time.time()
    p = subprocess.run(inner + ["touch", "/tmp/fail"], capture_output=True, text=True)
    r["probe"] = {"pod": victim["id"], "machine": machine, "container": cname, "t_fail_set": round(t0 - CLOCK0, 3), "touch_rc": p.returncode}
    if p.returncode:
        note(f"harness: touch failed rc {p.returncode} {p.stderr[:200]}")
    polls = []
    while time.time() - t0 < FAIL_FOR:
        time.sleep(min(5.0, max(0.0, FAIL_FOR - (time.time() - t0))))
        try:
            _, jj, _ = api(seed, "poll-during-fail", pick(), "GET", f"/v3/apps/{A}/pods")
            q = {x["slot"]: x for x in jj["items"]}[fail_slot]
            polls.append({"t": round(time.time() - t0, 1), "ready": q["ready"], "state": q["state"], "message": q["message"]})
        except Exception as e:  # a poll is informational
            polls.append({"t": round(time.time() - t0, 1), "error": str(e)[:80]})
    p = subprocess.run(inner + ["rm", "-f", "/tmp/fail"], capture_output=True, text=True)
    t1 = time.time()
    r["probe"].update({"t_fail_cleared": round(t1 - CLOCK0, 3), "held_s": round(t1 - t0, 2), "rm_rc": p.returncode, "polls": polls})
    deg = COL.first(A, "app.degraded")
    if deg:
        r["probe"]["degraded_event_id"] = deg["id"]
        r["probe"]["degraded_ts_after_set_s"] = round(deg["timestamp"] / 1000 - t0, 1)
        r["probe"]["degraded_data"] = deg["data"]
    r["probe"]["degraded_before"] = deg_before
    mark("probe-cleared")
    wait_for(lambda: COL.count(A, "pod.ready", victim["id"]) >= 2 and COL.count(A, "app.ready") >= 2, 120)
    mark("ready2")
    st, j, _, m = via("status-after-probe", "GET", f"/v3/apps/{A}/status")
    r["status_after_probe"] = {k: (j or {}).get(k) for k in ("state", "ready_pods", "desired_pods", "message")}
    # 4. scale down to 1
    pause()
    cur = COL.count(A, "pod.stopped")
    st, j, raw, m = via("scale-down", "POST", "/v3/deploy", {"resources": [app_spec(A, 1, labels={"tier": f"s{seed}"})]})
    r["scale_down"] = {"status": st, "action": (j or {}).get("action"), "via": m}
    mark("scale-down")
    wait_for(lambda: COL.count(A, "pod.stopped") >= cur + 1, 90)
    first_stopped = COL.first(A, "pod.stopped")
    r["dropped_pod"] = first_stopped["data"]["pod_id"] if first_stopped else None
    mark("scaled")
    # 5. apps.stop
    pause()
    st, j, raw, m = via("stop", "POST", f"/v3/apps/{A}:stop")
    r["stop"] = {"status": st, "via": m}
    mark("stop")
    wait_for(lambda: COL.count(A, "app.stopped") >= 1 and COL.count(A, "pod.stopped") >= 2, 90)
    mark("stopped")
    # 6. a declaration whose digest-pinned image is unpullable (app B), and a tag that cannot be resolved (app C)
    pause()
    st, j, raw, m = via("deploy-unpullable", "POST", "/v3/deploy",
                        {"resources": [app_spec(B, 1, image=f"{lib.REGISTRY}/live/c103-absent@sha256:{digest}", plain=True)]})
    r["deploy_b"] = {"status": st, "action": (j or {}).get("action"), "via": m, "body": None if st == 200 else raw[:300].decode("utf-8", "replace")}
    mark("deploy-b")
    wait_for(lambda: COL.count(B, "pod.failed") >= 1, 90)
    t_failed = time.time()
    mark("b-failed")
    st, j, raw, m = via("deploy-unresolvable-tag", "POST", "/v3/deploy",
                        {"resources": [app_spec(C, 1, image=f"{lib.REGISTRY}/live/c103-absent:nosuchtag", plain=True)]})
    err = (j or {}).get("error") or {}
    r["deploy_c"] = {"status": st, "code": err.get("code"), "message": (err.get("message") or "")[:200], "via": m}
    st2, _, _, _ = via("get-c", "GET", f"/v3/apps/{C}")
    r["deploy_c"]["app_get_status"] = st2
    # 7. apps.remove
    pause()
    st, j, raw, m = via("remove", "DELETE", f"/v3/apps/{A}")
    r["remove"] = {"status": st, "via": m, "body": None if st == 200 else raw[:300].decode("utf-8", "replace")}
    mark("remove")
    wait_for(lambda: COL.count(A, "app.deleted") >= 1, 90)
    mark("removed")
    # 8. B keeps retrying its pull: watch it for 20 s from its pod.failed
    time.sleep(max(0.0, SETTLE_AFTER_FAILED - (time.time() - t_failed)))
    st, j, _, m = via("pods-b", "GET", f"/v3/apps/{B}/pods")
    r["b_pods"] = [{"id": p["id"], "state": p["state"], "ready": p["ready"], "machine_id": p["machine_id"], "message": p["message"]}
                   for p in (j or {}).get("items", [])]
    mark("done")
    r["controllers"] = ctrl_used


# --------------------------------------------------------------------------------------------- expectations
APP_EVENTS_A = {"app.created": 1, "app.updated": 2, "app.ready": 2, "app.degraded": 1, "app.stopped": 1, "app.deleted": 1}


def expected_for(r, strict=False):
    """The expected multiset {(type, subject): count} of one seed, from the scenario's roles (EXPECTATIONS.md)."""
    exp = collections.Counter()
    A, B = r["A"], r["B"]
    for t, n in APP_EVENTS_A.items():
        exp[(t, A)] += n
    exp[("app.created", B)] += 1
    p0, p1 = r["pods"]["0"]["id"], r["pods"]["1"]["id"]
    victim = r["probe"]["pod"]
    for pid in (p0, p1):
        for t in ("pod.scheduled", "pod.started", "pod.ready", "pod.draining", "pod.stopped"):
            exp[(t, pid)] += 1
    exp[("pod.ready", victim)] += 1
    if strict:   # only the pod dropped by the scale down has draining and stopped
        kept = p0 if r["dropped_pod"] == p1 else p1
        exp[("pod.draining", kept)] -= 1
        exp[("pod.stopped", kept)] -= 1
        exp += collections.Counter()
    bp = r["b_pods"][0]["id"] if r.get("b_pods") else f"{B}:0:?"
    exp[("pod.scheduled", bp)] += 1
    exp[("pod.failed", bp)] += 1
    return exp


def subject(e):
    return e["app_id"] if e["type"].startswith("app.") else e["data"].get("pod_id")


def main():
    say(f"COR-103 {LABEL}: seeds {SEEDS[0]}..{SEEDS[-1]} ({len(SEEDS)}); load {load()}; prefix {live.PREFIX}")
    lead, st = lib.leader()
    say(f"leader {lead}; controllers {CTRL}; revision {st.get('revision')}, apps {st.get('app_count')}")
    base = lib.head("m1")
    say(f"event head before the scenarios: {base}")
    COL.cursor = base
    COL.start()
    res = {}
    threads = [threading.Thread(target=scenario, args=(s, res), name=f"seed{s}") for s in SEEDS]
    t_start = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    t_end = time.time()
    say(f"scenarios done in {t_end - t_start:.0f} s; load {load()}")
    time.sleep(6)
    COL.stop = True
    time.sleep(1)
    reads = {}
    for m in CTRL:
        reads[m] = [e for e in lib.events(m, base) if e["type"].startswith(("app.", "pod."))]
    ids = {m: [e["id"] for e in reads[m]] for m in CTRL}
    same = all(json.dumps(reads[m], sort_keys=True) == json.dumps(reads["m1"], sort_keys=True) for m in CTRL)
    check("the events read through m1, m2 and m4 are identical", same, f"{len(reads['m1'])} events each; ids equal {ids['m1'] == ids['m2'] == ids['m4']}")
    obs_all = reads["m1"]
    per_seed = {}
    for s in SEEDS:
        r = res.get(s)
        if not r:
            continue
        mine = {r["A"], r["B"], r["C"]}
        evs = [e for e in obs_all if e.get("app_id") in mine]
        # events of the app and pod scopes naming one of this seed's apps, any other type is an extra, too
        obs = collections.Counter((e["type"], subject(e)) for e in evs)
        complete = all(k in r for k in ("pods", "probe", "dropped_pod", "b_pods"))
        if complete:
            exp = expected_for(r)
            missing, extra = exp - obs, obs - exp
            strict = expected_for(r, strict=True)
            s_missing, s_extra = strict - obs, obs - strict
        else:
            exp, missing, extra, s_missing, s_extra = collections.Counter(), collections.Counter(), collections.Counter(), collections.Counter(), collections.Counter()
        per_seed[s] = {"expected": sorted([list(k) + [v] for k, v in exp.items()]), "observed": sorted([list(k) + [v] for k, v in obs.items()]),
                       "missing": sorted([list(k) + [v] for k, v in missing.items()]), "extra": sorted([list(k) + [v] for k, v in extra.items()]),
                       "strict_reading_extra": sorted([list(k) + [v] for k, v in s_extra.items()]),
                       "strict_reading_missing": sorted([list(k) + [v] for k, v in s_missing.items()]),
                       "n_expected": sum(exp.values()), "n_observed": sum(obs.values()), "complete": complete,
                       "events": [[e["id"], e["type"], e.get("app_id"), e["data"].get("pod_id"), e["data"].get("machine_id")] for e in evs]}
        # subjects: every event names its app, and a pod event its pod, consistently
        bad = [e["id"] for e in evs if e["data"].get("app_id") != e.get("app_id")
               or (e["type"].startswith("pod.") and not e["data"].get("pod_id", "").startswith(e["app_id"] + ":"))]
        # the machine of each pod event is the machine of the pod in the listing
        mach = {r["pods"][k]["id"]: r["pods"][k]["machine_id"] for k in r.get("pods", {})}
        badm = [e["id"] for e in evs if e["data"].get("pod_id") in mach and e["data"].get("machine_id") != mach[e["data"]["pod_id"]]]
        per_seed[s]["subject_faults"] = bad
        per_seed[s]["machine_faults"] = badm
        ok = complete and not missing and not extra and not bad and not badm
        n_deg = obs[("app.degraded", r["A"])]
        check(f"seed {s:02d}: events equal the expected multiset (0 missing, 0 extra, exactly 1 app.degraded)",
              ok and n_deg == 1,
              f"expected {sum(exp.values())}, observed {sum(obs.values())}, missing {sum(missing.values())} {dict(missing)}, extra {sum(extra.values())} {dict(extra)}, "
              f"app.degraded {n_deg}, subject faults {len(bad)}, machine faults {len(badm)}")
        c = r.get("deploy_c", {})
        c_events = [e for e in evs if e.get("app_id") == r["C"]]
        check(f"seed {s:02d}: the unresolvable tag is refused at deploy, commits no event and creates no app",
              c.get("status") in (400, 422) and not c_events and c.get("app_get_status") == 404,
              f"deploy status {c.get('status')} code {c.get('code')}, events of the app {len(c_events)}, GET app {c.get('app_get_status')}")
        ok_calls = all(r.get(k, {}).get("status") == 200 for k in ("deploy", "update", "scale_down", "stop", "remove", "deploy_b"))
        check(f"seed {s:02d}: every call of the scenario was accepted (deploy, update, scale down, stop, deploy of B, remove)", ok_calls,
              " ".join(f"{k}={r.get(k, {}).get('status')}" for k in ("deploy", "update", "scale_down", "stop", "deploy_b", "remove")))
    # overlap of the scenarios and of the 60 s windows
    spans = [(res[s]["steps"].get("start"), res[s]["steps"].get("done")) for s in SEEDS if s in res and "done" in res[s]["steps"]]
    wins = [(res[s]["probe"]["t_fail_set"], res[s]["probe"]["t_fail_cleared"]) for s in SEEDS if s in res and "probe" in res[s] and "t_fail_cleared" in res[s]["probe"]]
    def maxoverlap(iv):
        pts = sorted([(a, 1) for a, b in iv] + [(b, -1) for a, b in iv])
        cur = best = 0
        for _, d in pts:
            cur += d
            best = max(best, cur)
        return best
    inter = (max(a for a, b in wins), min(b for a, b in wins)) if wins else None
    say(f"overlap: scenarios {len(spans)}, at most {maxoverlap(spans)} at the same moment; 60 s windows {len(wins)}, at most {maxoverlap(wins)} at once; "
        f"common part of all windows {None if not inter else round(inter[1] - inter[0], 1)} s")
    summary = {"label": LABEL, "seeds": SEEDS, "leader_at_start": lead, "event_head_before": base, "t_total_s": round(t_end - t_start, 1),
               "load_start_end": None, "controller_calls": dict(collections.Counter(c["controller"] for c in CALLS)),
               "calls": len(CALLS), "collector_errors": COL.errors,
               "overlap": {"scenarios": len(spans), "max_scenarios_at_once": maxoverlap(spans), "windows": len(wins),
                           "max_windows_at_once": maxoverlap(wins), "common_s": None if not inter else round(inter[1] - inter[0], 1)},
               "results": RESULTS}
    with open(os.path.join(OUT, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, sort_keys=True)
    with gzip.open(os.path.join(OUT, "per-seed.json.gz"), "wt") as f:
        json.dump({"scenario": {str(k): v for k, v in res.items()}, "judged": {str(k): v for k, v in per_seed.items()}}, f, sort_keys=True)
    with open(os.path.join(OUT, "calls.tsv"), "w") as f:
        f.write("seed\tstep\tcontroller\tmethod\tpath\tstatus\tt_start\tt_end\n")
        for c in CALLS:
            f.write("\t".join(str(c[k]) for k in ("seed", "step", "controller", "method", "path", "status", "t_start", "t_end")) + "\n")
    with gzip.open(os.path.join(OUT, "events-m1.json.gz"), "wt") as f:
        json.dump(obs_all, f)
    # cleanup: B apps (A is removed by the scenario) - after everything above was read
    for s in SEEDS:
        if s in res:
            for app in (res[s]["A"], res[s]["B"], res[s]["C"]):
                try:
                    call("m1", "DELETE", f"/v3/apps/{app}")
                except Exception:
                    pass
    bad = [k for k, v in RESULTS.items() if not v["ok"]]
    say(f"{len(RESULTS) - len(bad)} of {len(RESULTS)} checks held; load {load()}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
