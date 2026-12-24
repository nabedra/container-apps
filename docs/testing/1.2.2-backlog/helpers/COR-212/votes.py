#!/usr/bin/env python3
"""The Raft vote of one controller, read only from its raft.db, every 0.5 s: `sudo python3 votes.py PID`, PID being
the init process of the machine container. One JSON line per sample: {t, term, node, committed} (node is the leader
once the vote is committed). Ends when stdin closes. Prints no key, entry or name.
"""
import json
import os
import select
import sqlite3
import sys
import time

os.chroot(f"/proc/{int(sys.argv[1])}/root")
os.chdir("/")
conn = None
while True:
    try:
        if conn is None:
            conn = sqlite3.connect("file:/var/lib/nca/raft.db?mode=ro", uri=True, timeout=0.3, isolation_level=None)
        row = conn.execute("SELECT value FROM meta WHERE key = 'vote'").fetchone()
        v = json.loads(row[0]) if row else None
        out = {"term": v and v["leader_id"]["term"], "node": v and v["leader_id"]["node_id"],
               "committed": v and v["committed"]}
    except Exception as e:
        out, conn = {"term": None, "node": None, "committed": None, "error": repr(e)[:100]}, None
    print(json.dumps({"t": round(time.time(), 3), **out}), flush=True)
    if select.select([sys.stdin], [], [], 0.5)[0] and not os.read(sys.stdin.fileno(), 100):
        break
