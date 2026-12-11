"""log_follow.py follow CONTAINER APP SECONDS | log_follow.py read CONTAINER APP

follow: follows the logs of APP through the `nca` of the machine container CONTAINER
(`docker exec -i CONTAINER nca --json app logs APP --follow`) for SECONDS seconds, then keeps reading until the
stream ends (at most 150 s more). read: one non-follow read. Prints one JSON object:

  {"lines": N, "stdout": a, "stderr": b, "gaps": [...], "out_of_order": k, "duplicates": d, "max_latency_s": x,
   "over_5s": k, "big_whole": true|false|null, "ended_ms": <ms since the epoch when the stream ended>, "rc": <exit code>}

Every pod line is "<epoch_ns> <index> out|err" (the index alternates the stream: even out, odd err) or "BIG-" followed by
16384 'x'. The latency of a line is the time it was read here minus the time it carries, counted only for lines written
after the follow started (the backlog of a follow is not a latency). A gap is an index missing between two seen ones;
out_of_order counts lines whose index is lower than one already seen; duplicates counts an index seen twice.
"""

import json
import subprocess
import sys
import time

mode, container, app = sys.argv[1], sys.argv[2], sys.argv[3]
seconds = float(sys.argv[4]) if mode == "follow" else 0.0
cmd = ["docker", "exec", "-i", container, "nca", "--json", "app", "logs", app] + (["--follow"] if mode == "follow" else [])
proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, stdin=subprocess.DEVNULL)
t_start = time.time()
seen, streams, lat, big = [], {"stdout": 0, "stderr": 0}, [], None
order_bad = dup = 0
top = -1
have = set()
window = 0
hard_end = t_start + seconds + 150
import os
raw = open(os.environ["LOG_FOLLOW_RAW"], "w") if os.environ.get("LOG_FOLLOW_RAW") else None


def take(rec, now):
    global big, order_bad, dup, top, window
    msg = rec.get("message", "")
    streams[rec.get("stream", "?")] = streams.get(rec.get("stream", "?"), 0) + 1
    if msg.startswith("BIG-"):
        big = msg == "BIG-" + "x" * 16384
        return
    parts = msg.split()
    if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
        written = int(parts[0]) / 1e9
        idx = int(parts[1])
        if raw is not None:
            raw.write("%.3f %.3f %d\n" % (written, now, idx))
        if written >= t_start:
            lat.append(now - written)
            if written < t_start + seconds and idx not in have:
                window += 1
        if idx in have:
            dup += 1
        elif idx < top:
            order_bad += 1
        have.add(idx)
        top = max(top, idx)
        seen.append(idx)


if mode == "follow":
    for line in proc.stdout:
        now = time.time()
        try:
            take(json.loads(line), now)
        except ValueError:
            continue
        if now > hard_end and proc.poll() is None:
            proc.kill()
            break
else:
    text = proc.stdout.read()
    now = time.time()
    try:
        d = json.loads(text)
        recs = d["items"] if isinstance(d, dict) else d
    except ValueError:
        recs = []
        for line in text.splitlines():
            try:
                recs.append(json.loads(line))
            except ValueError:
                pass
    for rec in recs:
        take(rec, now)
ended = time.time()
rc = proc.wait()
gaps = []
for a, b in zip(sorted(have), sorted(have)[1:]):
    if b > a + 1:
        gaps.append([a, b])
print(json.dumps({
    "t_start_s": round(t_start, 3), "lines": len(seen), "window": window, "stdout": streams.get("stdout", 0), "stderr": streams.get("stderr", 0),
    "gaps": gaps[:10], "out_of_order": order_bad, "duplicates": dup,
    "max_latency_s": round(max(lat), 3) if lat else None, "over_5s": sum(1 for x in lat if x > 5),
    "big_whole": big, "ended_ms": int(ended * 1000), "rc": rc,
}))
