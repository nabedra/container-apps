#!/usr/bin/env python3
"""CON-013: record every change of one machine's own view (COR-066's observer, with the digest of each allocation).

    observe.py CONTAINER OUT.jsonl STOPFILE

The view is the body of row 1 of table `view` in the machine's local.db, which the daemon writes
before it hands the view to its reconciler. One `sqlite3 -readonly` process inside the machine is
asked for `data_version` every few milliseconds, and for the allocations when it changed. A line is
written when the allocations (key and state) or nothing before them differ:

    {"lo": <time of the last poll that did not see it>, "hi": <time it was read>, "c": <cursor>,
     "set": {"app/pod/slot|generation|allocated_at": ["active"|"stopping", digest]}, "del": [keys]}

`set` holds added and changed rows, `del` the rows that left. Times are the machine's clock
(the kernel's, the same one Docker events carry), in seconds.
"""
import json
import os
import subprocess
import sys
import time

QUERY_VERSION = "select 'T', unixepoch('subsec'), data_version from pragma_data_version;\n"
QUERY_BODY = (
    "select 'B', unixepoch('subsec'), json_extract(body,'$.cursor'), "
    "(select json_group_array(json_array(json_extract(value,'$.record.instance'), "
    "json_extract(value,'$.record.generation'), json_extract(value,'$.record.allocated_at'), "
    "json_extract(value,'$.record.state'), json_extract(value,'$.record.machine'), json_extract(value,'$.record.digest'))) "
    "from json_each(body,'$.allocations')) from view where id=1;\n"
)


def main():
    container, out_path, stop_path = sys.argv[1:4]
    proc = subprocess.Popen(
        ["docker", "exec", "-i", container, "sh", "-c",
         "exec stdbuf -oL sqlite3 -readonly /var/lib/nca/local.db 2>&1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)

    def ask(query):
        proc.stdin.write(query)
        proc.stdin.flush()
        line = proc.stdout.readline()
        if not line:
            raise SystemExit("observer: sqlite3 ended")
        return line.rstrip("\n")

    proc.stdin.write(".mode list\n.separator |\n.timeout 2000\n")
    held, version, last_poll, polls, max_gap, errors = None, None, 0.0, 0, 0.0, 0
    with open(out_path, "w") as out:
        while True:
            line = ask(QUERY_VERSION)
            if not line.startswith("T|"):
                errors += 1
                out.write(json.dumps({"error": line}) + "\n")
                time.sleep(0.05)
                continue
            _, seen, data_version = line.split("|")
            seen = float(seen)
            polls += 1
            if last_poll:
                max_gap = max(max_gap, seen - last_poll)
            if data_version != version:
                body = ask(QUERY_BODY)
                if not body.startswith("B|"):
                    errors += 1
                    out.write(json.dumps({"error": body}) + "\n")
                    time.sleep(0.05)
                    continue
                _, read_at, cursor, rows = body.split("|", 3)
                version = data_version
                view = {f"{i}|{g}|{a}": [s, d] for i, g, a, s, _, d in json.loads(rows)}
                if view != held:
                    before = held or {}
                    out.write(json.dumps({
                        "lo": last_poll, "hi": float(read_at), "c": int(cursor or 0),
                        "set": {k: v for k, v in view.items() if before.get(k) != v},
                        "del": sorted(set(before) - set(view)),
                    }, separators=(",", ":")) + "\n")
                    out.flush()
                    held = view
            last_poll = seen
            if polls % 20 == 0 and os.path.exists(stop_path):
                break
            time.sleep(0.02)
        out.write(json.dumps({"end": last_poll, "polls": polls, "max_gap": round(max_gap, 3),
                              "errors": errors}) + "\n")
    proc.stdin.close()
    proc.wait(timeout=10)


if __name__ == "__main__":
    main()
