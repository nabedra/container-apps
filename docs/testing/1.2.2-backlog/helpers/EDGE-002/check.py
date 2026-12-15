#!/usr/bin/env python3
"""EDGE-002 on a live cluster of exactly TWO Docker machines (``up.sh``): the second machine of a two-machine cluster
schedules pods like the first and serves every admin request as the voter would.

Runs on the WSL host (Python 3.11+ with the SDK of this clone on PYTHONPATH). Usage: check.py OUT_DIR
Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, EDGE002_ROLE = controller | worker (what m2 joined as),
EDGE002_MODE = product | control (only a label: the same checks are judged on a mutant daemon).

controller (full check):
  P0  m1 is the only voter and the leader, m2 is a non-voting controller (Raft learner); 2 machines, both active.
  P1  app ``a2`` (scale 2) and app ``a4`` (scale 4), no placement field, deployed with one request through m1:
      all pods ready within 120 s, a2 has 1 pod on each machine, a4 has 2 on each.
  O   for each channel (the Unix socket of m2, the TLS endpoint of m2), four writes through m2:
      O1 a changed deploy (env of a2), O2 a redeploy with another scale (a4), O3 a secret set,
      O4 a manual job run triggered.
      Each answers 2xx; the read through m2 right after (one attempt, no wait) shows it; the same read through m1
      is equal (stable fields only for a run still going; the whole body once it is over). The pods of the changed
      and rescaled apps are ready again within 120 s, spread over both machines.
  P2  reads through m2 and m1 of the cluster agree; ``nca cluster status``, ``nca machines`` and the events show
      nothing that asks for a third machine, the rolling update and the job runs completed.
worker: only P1 (scheduling) is judged, with m2 a worker.
"""
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from lib import (Channel, app, check, cli, deploy_body, live, manual_job, note, parsed, pods_of, live_pods, placement,  # noqa: E402
                 wait_converged, say, save)

OUT = Path(sys.argv[1])
lib.init(OUT)
ROLE = os.environ.get("EDGE002_ROLE", "controller")
MODE = os.environ.get("EDGE002_MODE", "product")
lib.RESULTS["mode"], lib.RESULTS["role"] = MODE, ROLE
READY_LIMIT = 120.0
M1, M2 = "m1", "m2"
ID1, ID2 = "0000000000000001", "0000000000000002"
T1_SOCK, T1_TLS = Channel("socket", M1), Channel("tls", M1)
T2_SOCK, T2_TLS = Channel("socket", M2), Channel("tls", M2)
CH = {"socket": (T2_SOCK, T1_SOCK), "tls": (T2_TLS, T1_TLS)}

note("start", mode=MODE, role=ROLE, uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip(),
     binary_sha256=subprocess.run(["sha256sum", os.path.expanduser(f"~/nca123/live-{live.PREFIX}/nca")], capture_output=True, text=True).stdout.split()[0])


def snapshot(label):
    _, out1, _ = cli(M1, "--json", "machines")
    _, out2, _ = cli(M1, "--json", "cluster", "status")
    _, out3, _ = cli(M2, "--json", "cluster", "status")
    machines, status, status2 = parsed(out1) or {}, parsed(out2) or {}, parsed(out3) or {}
    rows = {m["id"]: m for m in machines.get("items", [])}
    snap = {"label": label, "wall": round(time.time(), 3), "machines": {i: {"role": m.get("role"), "raft_role": m.get("raft_role"),
            "state": m.get("state")} for i, m in rows.items()}, "voter_ids": status.get("voter_ids"), "leader_id": status.get("leader_id"),
            "quorum_available": status.get("quorum_available"), "machine_count": status.get("machine_count"),
            "revision": status.get("revision"), "status_via_m2_equal": {k: status.get(k) for k in ("voter_ids", "leader_id", "machine_count")} ==
            {k: status2.get(k) for k in ("voter_ids", "leader_id", "machine_count")}}
    lib.RESULTS.setdefault("snapshots", []).append(snap)
    say(f"snapshot {label}: voters={snap['voter_ids']} machines={snap['machines']} quorum={snap['quorum_available']}")
    return snap


# ---------------------------------------------------------------------------------------------- P0
s0 = snapshot("start")
(OUT / "machines-start.txt").write_text(cli(M1, "machines")[1])
(OUT / "cluster-status-start.txt").write_text(cli(M1, "cluster", "status")[1])
if ROLE == "controller":
    check("P0: 2 machines active; the only voter is m1 and it leads; m2 is a controller that is not a voter (Raft learner)",
          s0["machine_count"] == 2 and all(m["state"] == "active" for m in s0["machines"].values()) and s0["voter_ids"] == [ID1] and
          s0["leader_id"] == ID1 and s0["machines"].get(ID2, {}).get("role") == "controller" and s0["machines"].get(ID2, {}).get("raft_role") == "learner",
          machines=s0["machines"], voter_ids=s0["voter_ids"], leader=s0["leader_id"])
else:
    check("P0: 2 machines active; m1 is the only voter and leads; m2 is a worker",
          s0["machine_count"] == 2 and all(m["state"] == "active" for m in s0["machines"].values()) and s0["voter_ids"] == [ID1] and
          s0["machines"].get(ID2, {}).get("role") == "worker", machines=s0["machines"], voter_ids=s0["voter_ids"])

# ---------------------------------------------------------------------------------------------- P1
if os.environ.get("EDGE002_WAIT_SEEN"):
    # Diagnostic rerun of the worker case only: wait until the leader reports a last_seen for m2 before the deploy.
    t_seen = time.perf_counter()
    while time.perf_counter() - t_seen < 90:
        rows = {m["id"]: m for m in (parsed(cli(M1, "--json", "machines")[1]) or {}).get("items", [])}
        if rows.get(ID2, {}).get("last_seen") is not None:
            break
        time.sleep(1)
    note("waited for last_seen of m2", seconds=round(time.perf_counter() - t_seen, 1), last_seen=rows.get(ID2, {}).get("last_seen"))
a2, a4 = app("a2", 2), app("a4", 4)
status, text, secs = T1_TLS.call("POST", "/v3/deploy", deploy_body(a2, a4), step="P1 deploy a2 (scale 2) and a4 (scale 4)")
body = parsed(text) or {}
check("P1: the deploy of a2 and a4 is answered 200", status == 200, status=status, seconds=round(secs, 3), deployment=body.get("id"), revision=body.get("revision"))
t_deployed = time.perf_counter()
results = {}
for app_id, desired in (("a2", 2), ("a4", 4)):
    remaining = max(1.0, READY_LIMIT - (time.perf_counter() - t_deployed))
    seconds, place, pods = wait_converged(T1_TLS, app_id, desired, limit=remaining)
    results[app_id] = (None if seconds is None else time.perf_counter() - t_deployed, place, pods)
total = time.perf_counter() - t_deployed
declared = parsed(T1_TLS.call("GET", "/v3/apps/a2", keep=False)[1]) or {}
extra = {k: declared.get(k) for k in ("requires", "volumes", "routes", "connects_to")}
for app_id, desired in (("a2", 2), ("a4", 4)):
    seconds, place, pods = results[app_id]
    each = desired // 2
    check(f"P1: {app_id} (scale {desired}): all {desired} pods ready within {READY_LIMIT:g} s of the deploy answer",
          seconds is not None and seconds <= READY_LIMIT + 1.0 and sum(place.values()) == desired,
          seconds_after_answer=None if seconds is None else round(seconds, 2), ready=sum(place.values()),
          pods=[(p["id"], p["state"], p["machine_id"]) for p in pods])
    check(f"P1: {app_id} (scale {desired}): {each} pod(s) on each of the two machines", place == {ID1: each, ID2: each},
          placement=place, pods=[(p["id"], p["state"], p["machine_id"]) for p in pods])
check("P1: the declaration has no placement field (requires, volumes, routes, connects_to all empty)",
      all(v in ({}, [], None) for v in extra.values()), declaration_extras=extra)
snapshot("after P1")
if ROLE == "worker":
    save()
    sys.exit(0)

# ---------------------------------------------------------------------------------------------- O
# helpers for the read-after-write pairs --------------------------------------------------------------
def read_pair(ch2, ch1, path, step):
    """One read through m2 (first and only attempt), then the same read through m1."""
    s2, t2, sec2 = ch2.call("GET", path, step=step)
    s1, t1, sec1 = ch1.call("GET", path, step=step)
    return (s2, t2, sec2), (s1, t1, sec1)


def stable(body, drop):
    return {k: v for k, v in (body or {}).items() if k not in drop}


RUN_VOLATILE = {"state", "attempt", "attempts", "started_at", "finished_at", "exit_code", "message", "reason", "usage"}
DEPLOYMENT_VOLATILE = {"state", "apps", "message"}


def op_deploy_change(name, ch2, ch1, version):
    """O1: a changed deploy: the env of a2 changes (a rolling update)."""
    before = parsed(ch2.call("GET", "/v3/apps/a2", keep=False)[1]) or {}
    status, text, secs = ch2.call("POST", "/v3/deploy", deploy_body(app("a2", 2, version)), step=f"{name} O1 changed deploy of a2 (V={version})")
    body = parsed(text) or {}
    check(f"{name}: O1 the changed deploy through m2 answers 200 with a deployment", status == 200 and bool(body.get("id")) and body.get("action") == "updated",
          status=status, seconds=round(secs, 3), action=body.get("action"), deployment=body.get("id"), revision=body.get("revision"))
    (r2, r1) = read_pair(ch2, ch1, "/v3/apps/a2", f"{name} O1 read a2")
    d2, d1 = parsed(r2[1]) or {}, parsed(r1[1]) or {}
    check(f"{name}: O1 the read of a2 through m2 right after shows the change (env V={version}, version up by one)",
          r2[0] == 200 and (d2.get("env") or {}).get("V") == str(version) and d2.get("version") == (before.get("version") or 0) + 1,
          status=r2[0], env=d2.get("env"), version_before=before.get("version"), version_after=d2.get("version"), seconds=round(r2[2], 3))
    check(f"{name}: O1 the same read through m1 is equal", r1[0] == 200 and d1 == d2, status=r1[0], equal=d1 == d2)
    dep = body.get("id")
    p2, p1 = read_pair(ch2, ch1, f"/v3/deployments/{dep}", f"{name} O1 read deployment")
    e2, e1 = parsed(p2[1]) or {}, parsed(p1[1]) or {}
    check(f"{name}: O1 the deployment is readable through m2 right after and the same through m1 (revision {body.get('revision')})",
          p2[0] == 200 and p1[0] == 200 and e2.get("revision") == body.get("revision") and stable(e1, DEPLOYMENT_VOLATILE) == stable(e2, DEPLOYMENT_VOLATILE),
          status_m2=p2[0], status_m1=p1[0], revision_m2=e2.get("revision"), revision_m1=e1.get("revision"))
    st = parsed(ch2.call("GET", "/v3/apps/a2/status", keep=False)[1]) or {}
    seconds, place, pods = wait_converged(ch2, "a2", 2, generation=st.get("generation"))
    check(f"{name}: O1 the rolling update completes: 2 pods of the new generation ready within {READY_LIMIT:g} s",
          seconds is not None and sum(place.values()) == 2, seconds_after_answer=None if seconds is None else round(seconds, 2),
          generation=st.get("generation"), placement=place, pods=[(p["id"], p["generation"], p["state"], p["machine_id"]) for p in pods])
    check(f"{name}: info O1 after the roll the 2 pods are one on each machine (not a sentence of the record)", place == {ID1: 1, ID2: 1}, placement=place)
    return body


def op_scale(name, ch2, ch1, new_scale):
    """O2: a redeploy with another scale (a4)."""
    status, text, secs = ch2.call("POST", "/v3/deploy", deploy_body(app("a4", new_scale)), step=f"{name} O2 redeploy a4 with scale {new_scale}")
    body = parsed(text) or {}
    check(f"{name}: O2 the redeploy of a4 with scale {new_scale} through m2 answers 200", status == 200 and body.get("action") == "updated",
          status=status, seconds=round(secs, 3), action=body.get("action"), revision=body.get("revision"))
    (r2, r1) = read_pair(ch2, ch1, "/v3/apps/a4", f"{name} O2 read a4")
    d2, d1 = parsed(r2[1]) or {}, parsed(r1[1]) or {}
    check(f"{name}: O2 the read of a4 through m2 right after shows scale {new_scale}", r2[0] == 200 and d2.get("scale") == new_scale,
          status=r2[0], scale=d2.get("scale"), seconds=round(r2[2], 3))
    check(f"{name}: O2 the same read through m1 is equal", r1[0] == 200 and d1 == d2, status=r1[0], equal=d1 == d2)
    s2, s1 = read_pair(ch2, ch1, "/v3/apps/a4/status", f"{name} O2 read a4 status")
    st2 = parsed(s2[1]) or {}
    check(f"{name}: O2 the status of a4 through m2 right after says desired_pods {new_scale}", s2[0] == 200 and st2.get("desired_pods") == new_scale,
          status=s2[0], desired_pods=st2.get("desired_pods"))
    seconds, place, pods = wait_converged(ch2, "a4", new_scale)
    each = new_scale // 2
    check(f"{name}: O2 {new_scale} pods of a4 ready within {READY_LIMIT:g} s of the answer", seconds is not None and sum(place.values()) == new_scale,
          seconds_after_answer=None if seconds is None else round(seconds, 2), placement=place, pods=[(p["id"], p["state"], p["machine_id"]) for p in pods])
    check(f"{name}: info O2 the {new_scale} pods are {each} on each machine (not a sentence of the record)", place == {ID1: each, ID2: each}, placement=place)


def op_secret(name, ch2, ch1, secret_name):
    """O3: a secret set."""
    value = secrets.token_hex(24)
    lib.SECRET_VALUES.append(value)
    status, text, secs = ch2.call("PUT", f"/v3/secrets/{secret_name}", {"value": value}, step=f"{name} O3 secret set {secret_name}")
    body = parsed(text) or {}
    check(f"{name}: O3 the secret set through m2 answers 200 with version 1", status == 200 and body.get("version") == 1 and body.get("name") == secret_name,
          status=status, seconds=round(secs, 3), body=body)
    (r2, r1) = read_pair(ch2, ch1, f"/v3/secrets/{secret_name}", f"{name} O3 read secret")
    d2, d1 = parsed(r2[1]) or {}, parsed(r1[1]) or {}
    check(f"{name}: O3 the read through m2 right after shows version {body.get('version')} and the same updated_at, without the value",
          r2[0] == 200 and d2 == body and value not in r2[1], status=r2[0], read=d2, seconds=round(r2[2], 3))
    check(f"{name}: O3 the same read through m1 is equal", r1[0] == 200 and d1 == d2 and value not in r1[1], status=r1[0], equal=d1 == d2)
    l2, l1 = read_pair(ch2, ch1, "/v3/secrets", f"{name} O3 list secrets")
    names2 = [i.get("name") for i in (parsed(l2[1]) or {}).get("items", [])]
    names1 = [i.get("name") for i in (parsed(l1[1]) or {}).get("items", [])]
    check(f"{name}: O3 the list of secrets through m2 right after holds it, and equals the list through m1", secret_name in names2 and names2 == names1,
          status=(l2[0], l1[0]), names_m2=names2, names_m1=names1)


def op_job(name, ch2, ch1):
    """O4: a manual job run."""
    status, text, secs = ch2.call("POST", "/v3/jobs/manual/runs", {}, step=f"{name} O4 trigger a run of manual")
    run = parsed(text) or {}
    check(f"{name}: O4 the trigger through m2 answers 201 with a run", status == 201 and bool(run.get("id")) and run.get("trigger") == "manual",
          status=status, seconds=round(secs, 3), run=run.get("id"), state=run.get("state"))
    rid = run.get("id")
    (r2, r1) = read_pair(ch2, ch1, f"/v3/runs/{rid}", f"{name} O4 read run")
    d2, d1 = parsed(r2[1]) or {}, parsed(r1[1]) or {}
    check(f"{name}: O4 the run is read through m2 right after (first try)", r2[0] == 200 and d2.get("id") == rid and d2.get("job_id") == "manual",
          status=r2[0], state=d2.get("state"), seconds=round(r2[2], 3))
    check(f"{name}: O4 the same run is read through m1 and its stable fields are equal (the state may have moved on)",
          r1[0] == 200 and stable(d1, RUN_VOLATILE) == stable(d2, RUN_VOLATILE), status=r1[0], state_m2=d2.get("state"), state_m1=d1.get("state"))
    t0 = time.perf_counter()
    final, last = None, {}
    while time.perf_counter() - t0 < READY_LIMIT:
        s, t, _ = ch2.call("GET", f"/v3/runs/{rid}", keep=False)
        last = parsed(t) or {}
        if last.get("state") in ("succeeded", "failed", "cancelled", "skipped"):
            final = last
            break
        time.sleep(0.5)
    seconds = time.perf_counter() - t0
    attempts = (final or last).get("attempts") or []
    check(f"{name}: O4 the run ends succeeded", final is not None and final.get("state") == "succeeded", state=(final or last).get("state"),
          seconds=round(seconds, 2), machine=[a.get("machine_id") for a in attempts])
    f2, f1 = read_pair(ch2, ch1, f"/v3/runs/{rid}", f"{name} O4 read finished run")
    check(f"{name}: O4 the finished run reads equal, whole body, through m2 and m1", f2[0] == 200 and f1[0] == 200 and parsed(f2[1]) == parsed(f1[1]) and bool(parsed(f2[1])),
          status=(f2[0], f1[0]))
    l2, l1 = read_pair(ch2, ch1, f"/v3/runs/{rid}/logs", f"{name} O4 read logs")
    check(f"{name}: O4 the run's log through m2 holds its output and equals the one through m1", l2[0] == 200 and "manual-run-ok" in l2[1] and l2[1] == l1[1],
          status=(l2[0], l1[0]), head=l2[1][:80])


# the job is declared once through m1 (the setup of the write below), then the writes through m2 ------------------
status, text, _ = T1_TLS.call("POST", "/v3/deploy", deploy_body(manual_job()), step="setup deploy job manual")
check("setup: the job `manual` is deployed through m1", status == 200, status=status)

op_deploy_change("socket", T2_SOCK, T1_SOCK, 2)
op_scale("socket", T2_SOCK, T1_SOCK, 6)
op_secret("socket", T2_SOCK, T1_SOCK, "edge002-socket")
op_job("socket", T2_SOCK, T1_SOCK)
snapshot("after the socket writes")
op_deploy_change("tls", T2_TLS, T1_TLS, 3)
op_scale("tls", T2_TLS, T1_TLS, 2)
op_secret("tls", T2_TLS, T1_TLS, "edge002-tls")
op_job("tls", T2_TLS, T1_TLS)
snapshot("after the TLS writes")

# ---------------------------------------------------------------------------------------------- P2
pairs = [("/v3/apps", "apps"), ("/v3/jobs", "jobs"), ("/v3/secrets", "secrets"), ("/v3/runs?job_id=manual", "runs of manual")]
for path, label in pairs:
    r2, r1 = read_pair(T2_TLS, T1_TLS, path, f"P2 {label}")
    check(f"P2: the list of {label} reads equal through m2 and m1", r2[0] == 200 and r1[0] == 200 and parsed(r2[1]) == parsed(r1[1]) and parsed(r2[1]) is not None,
          status=(r2[0], r1[0]), equal=parsed(r2[1]) == parsed(r1[1]))
r2, r1 = read_pair(T2_SOCK, T1_SOCK, "/v3/cluster/status", "P2 cluster status")
c2, c1 = parsed(r2[1]) or {}, parsed(r1[1]) or {}
check("P2: cluster status reads equal through the socket of m2 and of m1 (revision, voters, leader, counts)", r2[0] == 200 and c2 == c1 and bool(c2),
      status=(r2[0], r1[0]), m2=c2, m1=c1)
s1 = snapshot("end")
(OUT / "machines-end.txt").write_text(cli(M1, "machines")[1])
(OUT / "cluster-status-end.txt").write_text(cli(M1, "cluster", "status")[1])
check("P2: at the end the cluster is still m1 (voter, leader) and m2 (learner), both active, quorum available, nothing asks for a machine",
      s1["voter_ids"] == [ID1] and s1["leader_id"] == ID1 and s1["quorum_available"] is True and s1["machine_count"] == 2 and
      s1["machines"].get(ID2, {}).get("raft_role") == "learner" and all(m["state"] == "active" for m in s1["machines"].values()),
      snapshot=s1)

# events: every one, with type counts; any event that looks like a request for capacity, quorum or a machine is a failure
rc, out, _ = cli(M1, "--json", "events", "--limit", "2000")
events = (parsed(out) or {}).get("items", [])
(OUT / "raw").mkdir(exist_ok=True)
(OUT / "raw" / "events.json").write_text(json.dumps(events, sort_keys=True))
types = {}
for e in events:
    types[e.get("type")] = types.get(e.get("type"), 0) + 1
BAD_WORDS = ("capacity", "needed", "quorum", "third", "no machine", "voter", "pending", "unreachable", "warning", "failed", "timeout")
flagged = [e for e in events if any(w in e.get("type", "") or w in json.dumps(e.get("data", {})).lower() for w in BAD_WORDS)]
check("P2: no event asks for a third machine or reports a warning, a pending pod, a lost quorum or a failure (events read through m1)",
      len(events) > 0 and not flagged, events=len(events), types=types, flagged=[(e.get("type"), e.get("data")) for e in flagged][:10])
pend = [(a, parsed(T2_TLS.call("GET", f"/v3/apps/{a}/status", keep=False)[1])) for a in ("a2", "a4")]
check("P2: no app has a pending pod or a reason at the end", all((s or {}).get("pending_pods") == 0 and (s or {}).get("reason") is None for _, s in pend),
      status={a: {k: (s or {}).get(k) for k in ("state", "pending_pods", "ready_pods", "desired_pods", "reason", "message")} for a, s in pend})

# one SDK read through m2, to show the SDK works through the second machine too
try:
    from nabedra_container_apps import Cluster
    sdk = Cluster(f"https://{live.ip_of(M2)}:{live.ADMIN_PORT}", api_key=live.api_key())
    sdk_pods = list(sdk.apps.pods("a4"))
    check("P2: the SDK reads the pods of a4 through the endpoint of m2", len(live_pods([{"state": p.state} for p in sdk_pods])) >= 2, pods=len(sdk_pods))
except Exception as exc:  # noqa: BLE001
    check("P2: the SDK reads the pods of a4 through the endpoint of m2", False, error=repr(exc)[:200])

failed = [c for c in lib.RESULTS["checks"] if not c["ok"]]
save()
print(f"SUMMARY {len(lib.RESULTS['checks']) - len(failed)} of {len(lib.RESULTS['checks'])} checks hold")
sys.exit(1 if failed else 0)
