#!/usr/bin/env python3
"""EDGE-005 diagnosis of the two seeds (13 and 16) of the counted run whose state-table comparison differed in the
table `applied` only (the Raft apply index). Usage: diagnose.py OUT_DIR  (same environment as run.py, a fresh cluster of
up.sh).

Part A: run.py's own run_seed for seeds 13 and 16 once more, with the value of applied.log_idx kept for each snapshot.
Part B: SHAM windows, no command at all: with one app of 3 pods ready, two snapshots (the same observations as the
before and after snapshots of run.py) back to back, N times. It shows whether the apply index moves with no refusal in
between, at the load of the laptop.
Nothing here changes an expectation of run.py; the file only adds the log_idx values to what run.py hashes.
"""
import json
import sqlite3
import sys
import threading
import time

OUT = sys.argv[1]
N_SHAM = int(sys.argv[2]) if len(sys.argv) > 2 else 21
sys.argv = [sys.argv[0], OUT, "product"]
import run as R  # noqa: E402  (opens OUT/run.log, no run happens on import)
from nabedra_container_apps import App  # noqa: E402

APPLIED = {}


def backup_tables(tag):
    path = R.WORK / "bk" / f"{tag}.db"
    (R.WORK / "bk").mkdir(mode=0o700, exist_ok=True)
    r = R.subprocess.run([R.NCA, "cluster", "backup", "-o", str(path)], capture_output=True, text=True, timeout=120, env=R.CLI_ENV)
    if r.returncode != 0:
        return {"error": f"backup exit {r.returncode}"}
    c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    APPLIED[tag] = c.execute("select log_idx from applied where id = 1").fetchone()[0]
    out = {}
    for (name,) in c.execute("select name from sqlite_master where type='table' order by name"):
        h, n = R.hashlib.sha256(), 0
        for row in c.execute(f'select * from "{name}"'):
            h.update(repr(row).encode())
            n += 1
        out[name] = [n, h.hexdigest()]
    c.close()
    path.unlink()
    return out


R.backup_tables = backup_tables


def main():
    R.say(f"EDGE-005 diagnose; load {open('/proc/loadavg').read().strip()}")
    api = R.Api()
    threading.Thread(target=R.docker_events_pump, daemon=True).start()
    time.sleep(1.5)
    result = {"partA": {}, "partB": []}
    for seed in (13, 16):
        n0 = len(R.RES["checks"])
        try:
            R.run_seed(api, seed)
        except Exception as exc:  # noqa: BLE001
            R.check(seed, "harness exception", False, error=repr(exc)[:300])
        result["partA"][str(seed)] = {"checks_failed": [c["check"] for c in R.RES["checks"][n0:] if not c["ok"]],
                                      "applied": {k: v for k, v in APPLIED.items() if k.startswith(f"s{seed}-")},
                                      "load_start": R.RES["seeds"][str(seed)].get("load_start"),
                                      "load_end": R.RES["seeds"][str(seed)].get("load_end")}
    # Part B
    app = "e5sham"
    cmd = ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"]
    body = {"resources": [{"kind": "app", "spec": App(app, image=R.IMAGE, port=None, command=cmd, scale=3, stop_timeout="20s",
                                                       reserved_cpu=0.02, reserved_memory="16Mi").to_dict()}],
            "refresh_images": False, "dry_run": False, "adopt": []}
    d = api.call("POST", "/v3/deploy", body)
    R.say(f"sham app deploy {d['status']}")

    def ready():
        p = api.get(f"/v3/apps/{app}/pods")
        return p and len(p["items"]) == 3 and all(x["state"] == "ready" and x["ready"] for x in p["items"])

    R.wait_for("sham pods", ready, 120)
    time.sleep(3)
    for i in range(N_SHAM):
        a = R.snapshot(api, app, f"sham{i:02d}-a")
        time.sleep(R.random.Random(i).uniform(0, 0.8))
        b = R.snapshot(api, app, f"sham{i:02d}-b")
        diff = R.diff_snapshots(a, b)
        rec = {"i": i, "load": R.load(), "applied_a": APPLIED[f"sham{i:02d}-a"], "applied_b": APPLIED[f"sham{i:02d}-b"], "differing": diff,
               "gap_s": round(b["t0"] - a["t1"], 3)}
        result["partB"].append(rec)
        R.say("SHAM " + json.dumps(rec))
    R.run_cli(["app", "remove", app], timeout=120)
    STOP = R.STOP
    STOP.set()
    result["partB_summary"] = {"windows": N_SHAM, "applied_moved": sum(1 for r in result["partB"] if r["applied_a"] != r["applied_b"]),
                               "other_tables_differ": sum(1 for r in result["partB"] if any(not x.startswith("tables:applied") and x != "tables:applied" for x in r["differing"]))}
    result["checks"] = R.RES["checks"]
    (R.OUT / "diagnose.json").write_text(json.dumps(result, indent=1, default=str))
    R.say("DONE " + json.dumps(result["partB_summary"]))


if __name__ == "__main__":
    main()
