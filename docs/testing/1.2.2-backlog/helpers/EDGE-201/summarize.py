#!/usr/bin/env python3
"""Tables from the output of check.py: summarize.py OUT_DIR  (reads results.json, env.json, requests.jsonl)."""
import collections
import json
import os
import re
import sys

out = sys.argv[1]
res = json.load(open(os.path.join(out, "results.json")))
env = json.load(open(os.path.join(out, "env.json"))) if os.path.exists(os.path.join(out, "env.json")) else {}
print(f"checks: {len(res)}, failing: {sum(1 for r in res if not r['ok'])}")
by_part = collections.defaultdict(lambda: [0, 0])
for r in res:
    by_part[r["part"]][0 if r["ok"] else 1] += 1
print("\nper part (pass, fail):")
for p, (a, b) in sorted(by_part.items()):
    print(f"  {p:6s} {a:5d} {b:5d}")

norm = lambda s: re.sub(r"expires_in=\S+ max_uses=\S+", "expires_in=E max_uses=M", re.sub(r"\b(join-as-worker|join-as-controller|admin|read|infrastructure)\b", "SCOPE", re.sub(r"\bm[1-6]\b|\d+(\.\d+)?", "#", s)))  # noqa: E731
names = collections.defaultdict(lambda: [0, 0])
for r in res:
    names[(r["part"], norm(r["name"])[:150])][0 if r["ok"] else 1] += 1
print("\nper check name, numbers folded (part, pass, fail):")
for (p, n), (a, b) in sorted(names.items()):
    print(f"  {p:6s} {a:4d} {b:4d}  {n}")

print("\nfailing rows:")
for r in res:
    if not r["ok"]:
        print(f"  {r['part']} {r['name']}: {r['detail']}")

# matrix table from the raw log: one letter per combination
rows = [json.loads(l) for l in open(os.path.join(out, "requests.jsonl"))]
mat = {}
for q in rows:
    lab = q.get("label", "")
    if lab.startswith("M ") and q.get("method") == "POST" and q.get("path") in ("/v3/tokens", "/v3/machines:invite"):
        b = q.get("body") or {}
        scope = {"worker": "join-as-worker", "controller": "join-as-controller"}.get(b.get("role")) if q["path"] == "/v3/machines:invite" else b.get("scope")
        key = (scope, "omitted" if "expires_in" not in b else repr(b["expires_in"]), "omitted" if "max_uses" not in b else repr(b["max_uses"]))
        mat[key] = (q["status"], q.get("code"))
print(f"\nwire matrix: {len(mat)} combinations sent")
cnt = collections.Counter()
for k, v in mat.items():
    cnt[(k[0], v)] += 1
for (scope, v), n in sorted(cnt.items(), key=lambda x: (str(x[0][0]), str(x[0][1]))):
    print(f"  {scope:20s} status {v[0]} code {v[1]}: {n}")

print("\ntimed requests of part T (ms after the issue moment):")
for k, v in sorted((env.get("T_timing") or {}).items()):
    print(f"  {k:10s} target {v['target_ms']} ms  status {v['status']} {v.get('code')}  sent {v['after_issue_send_ms']} answered {v['after_issue_answer_ms']}  load at send {v['load']}  at end {v['load_end']}")
print("\nlive part (seconds after the issue moment of the token):")
for k, v in sorted((env.get("live_results") or {}).items()):
    if v["kind"] == "key":
        print(f"  {k}: key request target {v['target_s']} s sent {v['after_issue_send_s']} answered {v['after_issue_answer_s']} status {v['status']} {v['code']} load {v['load_send']} / {v['load_answer']}")
    else:
        cap = v.get("capture") or {}
        print(f"  {k}: nca join on {v['machine']} via {v['peer']} target {v['target_s']} s; command start {v['start_after_issue_s']} end {v['end_after_issue_s']}; capture: connection {cap.get('t_syn_after_issue_s')} request {cap.get('t_request_after_issue_s')} answer {cap.get('t_answer_after_issue_s')}; rc {v['rc']} {v['code']} {v['message'][:60]}; load {v['load_start']} / {v['load_end']}")
print("\nenvironment:")
for k in ("seed", "control", "version", "leader_start", "leader_end", "uptime_start", "uptime_end", "lead", "gates", "volatile_tables", "n_tables", "controllers_equal", "live_T0_epoch", "matrix_done_after_issue_s", "M_cleanup_revoked", "live_machines_after", "S_counts", "idle_applied_index", "M_rejected_block"):
    if k in env:
        print(f"  {k}: {env[k]}")
for l in env.get("audit_lines", []):
    print("  audit: " + l)
