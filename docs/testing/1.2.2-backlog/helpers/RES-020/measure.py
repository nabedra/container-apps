#!/usr/bin/env python3
"""RES-020 host side of one run: the voters' samplers, the driver in the client container, the snapshots at a
common applied index, the raw files.

    measure.py OUTDIR      env: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_CLONE; RES020_PARAMS = "SEED DEPLOYS BURST_S DOWN_S SNAP_AT_S OBSERVE_S"
"""
import gzip
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

OUT = Path(sys.argv[1])
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
PARAMS = os.environ.get("RES020_PARAMS", "20261223 500 57 90 75 45").split()
MACHINES = ["m1", "m2", "m3"]
DB = "/var/lib/nca/state.db"
DUMP = ("BEGIN; SELECT 'A', log_idx FROM applied; "
        "SELECT 'F', COALESCE((SELECT value FROM state_meta WHERE key='event_floor'), 0); "
        "SELECT 'H', COALESCE((SELECT value FROM state_meta WHERE key='event_seq'), 0); "
        "SELECT 'C', webhook, seq FROM webhook_cursor ORDER BY webhook; "
        "SELECT 'R', seq, type, ts, data FROM event ORDER BY seq; COMMIT;")
marks_lock = threading.Lock()


def load():
    return Path("/proc/loadavg").read_text().split()[:3]


def note(row):
    with marks_lock:
        row["load"] = load()
        with open(OUT / "marks.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
        short = {k: v for k, v in row.items() if k != "answers"}
        print(time.strftime("%H:%M:%S"), json.dumps(short), flush=True)


def on(machine, *cmd, **kw):
    return subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", *cmd], capture_output=True, check=True, timeout=120, **kw).stdout


def sqlite(machine, sql):
    return ["docker", "exec", f"{PREFIX}-{machine}", "sqlite3", "-readonly", "-cmd", ".timeout 5000", "-separator", "\t", DB, sql]


def snapshot(name):
    """The three voters' state at one applied index; retried until the indexes are equal."""
    for attempt in range(1, 201):
        t0 = time.time_ns() // 1_000_000
        procs = {m: subprocess.Popen(sqlite(m, DUMP), stdout=subprocess.PIPE, stderr=subprocess.PIPE) for m in MACHINES}
        dumps = {m: p.communicate(timeout=120) for m, p in procs.items()}
        if any(procs[m].returncode for m in MACHINES):
            note({"name": f"{name}_error", "t_ms": t0, "error": str({m: d[1][:200] for m, d in dumps.items()})})
            time.sleep(0.5)
            continue
        applied = {m: d[0].split(b"\n", 1)[0].decode() for m, d in dumps.items()}
        if len(set(applied.values())) == 1:
            result = {"name": name, "attempt": attempt, "t_ms": t0, "applied": applied, "voters": {}}
            for m, (out, _) in dumps.items():
                lines = out.split(b"\n")
                rows = [x for x in lines if x.startswith(b"R\t")]
                head = [x.decode() for x in lines if x[:2] in (b"A\t", b"F\t", b"H\t", b"C\t")]
                result["voters"][m] = {"bytes": len(out), "sha256": hashlib.sha256(out).hexdigest(), "events": len(rows),
                                       "first": int(rows[0].split(b"\t")[1]) if rows else None,
                                       "last": int(rows[-1].split(b"\t")[1]) if rows else None, "header": head}
            with gzip.open(OUT / f"{name}-m1.tsv.gz", "wb", 9) as f:
                f.write(dumps["m1"][0])
            (OUT / f"{name}.json").write_text(json.dumps(result, indent=1) + "\n")
            note({"name": f"{name}_done", "t_ms": t0, "attempt": attempt, "applied": applied["m1"]})
            return
        time.sleep(0.3)
    note({"name": f"{name}_failed", "t_ms": time.time_ns() // 1_000_000})


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    note({"name": "start", "t_ms": time.time_ns() // 1_000_000, "params": PARAMS})
    config = {}
    for m in MACHINES:
        config[m] = json.loads(on(m, "cat", "/etc/nca/config.json"))
        on(m, "sh", "-c", "rm -f /tmp/stop-sample /tmp/samples.log")
        subprocess.run(["docker", "exec", "-d", f"{PREFIX}-{m}", "sh", "-c", "sh /usr/local/bin/res020-sample.sh >/tmp/samples.log 2>&1"], check=True)
    time.sleep(2)
    for m in MACHINES:
        if on(m, "sh", "-c", "grep -c ' A|' /tmp/samples.log || true").strip() in (b"", b"0"):
            raise SystemExit(f"the sampler on {m} writes nothing: {on(m, 'head', '-c', '300', '/tmp/samples.log')!r}")
    status = json.loads(on("m1", "nca", "--json", "cluster", "status"))
    (OUT / "cluster.json").write_text(json.dumps(
        {"voter_ids": status["voter_ids"], "leader_id": status["leader_id"],
         "config": config}, indent=1) + "\n")
    live = os.path.expanduser("~/nca123/bin/live")
    cmd = [live, "client", "m1", "python3", "-u", "/tmp/r020/driver.py", SUBNET, *PARAMS]
    driver = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                              env=dict(os.environ, CX_TIMEOUT="2400"))
    errors = []
    drain = threading.Thread(target=lambda: errors.append(driver.stderr.read()))
    drain.start()
    snapshots = []
    for line in driver.stdout:
        if not line.startswith("MARK "):
            continue
        row = json.loads(line[5:])
        note(row)
        if row["name"] in ("snap1", "snap2"):
            t = threading.Thread(target=snapshot, args=(row["name"],))
            t.start()
            snapshots.append(t)
    rc = driver.wait()
    drain.join()
    for t in snapshots:
        t.join()
    note({"name": "driver_exit", "t_ms": time.time_ns() // 1_000_000, "rc": rc})
    if errors and errors[0].strip():
        (OUT / "driver.stderr").write_text(errors[0][-4000:])
    dead = {}
    for m in MACHINES:
        on(m, "touch", "/tmp/stop-sample")
        dead[m] = on(m, "sqlite3", "-readonly", DB,
                     "SELECT (SELECT count(*) FROM webhook_dead_letter), (SELECT count(*) FROM webhook_delivery WHERE state='failed')").decode().strip()
    time.sleep(1.5)
    for m in MACHINES:
        with gzip.open(OUT / f"samples-{m}.txt.gz", "wb", 9) as f:
            f.write(on(m, "cat", "/tmp/samples.log"))
        journal = on(m, "sh", "-c", "journalctl -u nca --no-pager -o short-iso | grep -E ' (WARN|ERROR) ' || true").decode(errors="replace")
        (OUT / f"warnings-{m}.log").write_text("\n".join(journal.splitlines()[:200]) + "\n")
    (OUT / "dead.json").write_text(json.dumps(dead) + "\n")
    raw = OUT / "raw"
    subprocess.run(["docker", "cp", f"{PREFIX}-client:/tmp/r020/out/.", str(raw)], check=True, capture_output=True)
    for f in sorted(raw.iterdir()):
        with open(f, "rb") as src, gzip.open(OUT / (f.name + ".gz"), "wb", 9) as dst:
            shutil.copyfileobj(src, dst)
    shutil.rmtree(raw)
    note({"name": "collected", "t_ms": time.time_ns() // 1_000_000})
    return rc


if __name__ == "__main__":
    sys.exit(main())
