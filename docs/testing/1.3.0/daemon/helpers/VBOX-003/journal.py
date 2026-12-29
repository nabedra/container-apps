"""Classify the journal entries between sleep and the first command response."""
import json
from pathlib import Path
import re
import subprocess as sp
import sys

entries = [json.loads(line) for line in Path(sys.argv[1]).read_text().splitlines()
           if line.startswith("{")]
before = next(row["last_change"] for row in entries if row["case"] == "metadata")
after = next(row["post"]["last_change"] for row in entries if row["case"] == "command")
unit = "nca-sandbox@sb_000000000001.service"
terms = ("Started", "Stopped", "oom-kill", "failed", "killed", "engine",
         "status=9/KILL", "oom", "memory peak", "nca-sandbox@sb_000000000001")
for source, args in (("unit", ["-u", unit]), ("kernel", ["-k"])):
    result = sp.check_output(["journalctl", "--since", "@" + str(before // 1000),
                              "--until", "@" + str(after // 1000 + 1),
                              "--output=json", "--no-pager", *args])
    for row in map(json.loads, result.splitlines()):
        ts = int(row["__REALTIME_TIMESTAMP"])
        msg = row["MESSAGE"]
        if not before * 1000 <= ts <= after * 1000:
            continue
        if source == "kernel" and "engine" not in msg and unit not in msg:
            continue
        found = [s for s in terms if s.lower() in msg.lower()]
        values = re.findall(r"(?:anon-rss|file-rss|shmem-rss|pgtables):\d+kB", msg)
        if found or values:
            print(ts, source, *found, *values)
