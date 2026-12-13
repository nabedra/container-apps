"""Take controller snapshots outside the measured stages and project leader-term events."""

import argparse
import json
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


CONTROLLERS = ("m1", "m2", "m4")
STATUS_FIELDS = ("leader_id", "voter_ids", "machine_count", "quorum_available", "revision")
LOCAL_FIELDS = ("initialised", "machine", "role", "leader", "view_age_ms")
TERM = re.compile(r"(?P<event>became leader; starting leader tasks|leader term ended; leader tasks stopped)"
                  r"\s+term=(?P<term>\d+)\s*$")


def run(machine, *args):
    try:
        result = subprocess.run(["docker", "exec", f"nca-v3batch-{machine}", *args],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5)
    except subprocess.TimeoutExpired:
        return "timeout", ""
    return result.returncode, result.stdout


def parse(raw):
    try:
        return json.loads(raw)
    except ValueError:
        return None


def project(value, fields):
    if not isinstance(value, dict):
        return {}
    return {key: value[key] for key in fields if key in value}


def finish(machine, start_ns):
    sampled = time.time_ns()
    code, raw = run(machine, "nca", "--json", "status")
    snapshot = parse(raw) or {}
    yield {"machine": machine, "kind": "status_after", "utc_ns": sampled,
           "result": code, **project(snapshot, ("daemon", "unit")),
           "local": project(snapshot.get("local"), LOCAL_FIELDS),
           "error": project(snapshot.get("error"), ("code",)),
           **project(snapshot.get("cluster"), STATUS_FIELDS)}
    code, raw = run(machine, "journalctl", "-u", "nca.service", "--since", f"@{start_ns // 10**9}",
                    "--no-pager", "--output", "json")
    events = []
    for line in raw.splitlines():
        record = parse(line) or {}
        message = record.get("MESSAGE")
        if isinstance(message, str) and (match := TERM.search(message)):
            timestamp = int(record["__REALTIME_TIMESTAMP"])
            if timestamp * 1000 >= start_ns:
                events.append({"utc_us": timestamp, "event": match["event"], "term": int(match["term"])})
    yield {"machine": machine, "kind": "leader_journal", "result": code, "events": events}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("work", type=Path)
    parser.add_argument("start", type=int)
    parser.add_argument("label")
    parser.add_argument("--enrolled", action="store_true")
    args = parser.parse_args()

    def emit(**fields):
        print(json.dumps({"arm": args.label, **fields}, sort_keys=True))

    if args.enrolled:
        for machine in CONTROLLERS:
            path = args.work / f"{machine}-cluster.json"
            emit(machine=machine, kind="status_before", utc_ns=path.stat().st_mtime_ns,
                 **project(parse(path.read_text()), STATUS_FIELDS))
    with ThreadPoolExecutor(max_workers=len(CONTROLLERS)) as pool:
        for records in pool.map(lambda machine: list(finish(machine, args.start)), CONTROLLERS):
            for record in records:
                emit(**record)


if __name__ == "__main__":
    main()
