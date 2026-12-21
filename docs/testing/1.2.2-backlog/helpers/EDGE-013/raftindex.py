#!/usr/bin/env python3
"""EDGE-013 diagnostic (not part of the checks): does a refused deployment move the Raft applied index?

check.py read ``applied.log_idx`` of state.db as an informational value and saw it move from 56 (three idle reads) to 62
during the corpus, on all three controllers. This script measures the idle rate of that index and the effect of refused
calls on it, on a fresh cluster (prepared by run.sh-like steps: live prepare/enroll first). Usage: raftindex.py OUT_DIR
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.argv = [sys.argv[0], sys.argv[1]]
sys.path.insert(0, HERE)
import check  # noqa: E402

OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
log = []


def idx(m):
    return check.live.mx(m, "sqlite3", "-readonly", check.STATE_DB, "select log_idx from applied").strip()


def idem(m):
    return check.live.mx(m, "sqlite3", "-readonly", check.STATE_DB, "select count(*) from idempotency").strip()


def sample(tag):
    row = {"tag": tag, "t": round(time.time(), 2), "load": check.load(), "idx": {m: idx(m) for m in check.CONTROLLERS},
           "idempotency_rows_m1": idem("m1")}
    log.append(row)
    print(json.dumps(row), flush=True)


owner = check.app_dict("owner", [check.Route("a.test", https=False)], scale=1)
st, ans, _, _ = check.call("m1", "POST", "/v3/deploy", check.body(owner))
print("owner", st)
check.wait_for("quiet", lambda: check.events_quiet("m1"), timeout=240, every=5)
for i in range(10):
    sample("idle")
    time.sleep(5)
corpus = {c["id"]: c for c in check.build_corpus()}
for cid in ("C3", "C3", "C3", "C5", "C5", "C5"):
    sample(f"before {cid}")
    st, ans, _, _ = check.call("m2", "POST", "/v3/deploy", corpus[cid]["body"])
    sample(f"after {cid} ({st})")
for i in range(6):
    sample("idle after")
    time.sleep(5)
json.dump(log, open(os.path.join(OUT, "raftindex.json"), "w"), indent=1)
