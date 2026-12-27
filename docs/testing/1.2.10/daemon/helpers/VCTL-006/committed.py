"""Sample a single read-only view of the bootstrap controller during VCTL-006."""

import json
import select
import sqlite3
import sys
import time

# Only public machine IDs and counters leave this observer. In particular it never
# reads invitation values, recipient keys or installation identities.
db = sqlite3.connect("file:/var/lib/nca/state.db?mode=ro", uri=True, isolation_level=None)
members = """
SELECT m.id, i.control_plane, m.joined AND m.reachable AND m.state='active',
       a.machine IS NOT NULL, p.generation, p.claimed_generation,
       COALESCE(z.healthy, 0) AND NOT EXISTS
           (SELECT 1 FROM ingress_problem WHERE machine=m.id),
       EXISTS(SELECT 1 FROM allocation WHERE machine=m.id)
FROM machine m JOIN machine_identity i ON i.machine=m.id
LEFT JOIN machine_automatic a ON a.machine=m.id
LEFT JOIN machine_promotion p ON p.machine=m.id
LEFT JOIN zone_probe z ON z.machine=m.id
ORDER BY m.id
"""
# This check issues ordinary single-use invitations, never placement grants.
joining = """
SELECT COALESCE(SUM(uses_left), 0) FROM token
WHERE scope IN ('join-as-worker','join-auto') AND state='active' AND uses_left>0
AND (expires_at IS NULL OR expires_at>?)
"""
last = None
n = 0
gap = 0
previous = time.monotonic()
while True:
    now = time.monotonic()
    gap = max(gap, now - previous)
    previous = now
    db.execute("BEGIN")
    rows = db.execute(members).fetchall()
    bounds = db.execute("SELECT min,max FROM machine_scale").fetchone()
    pending, = db.execute(joining, [time.time_ns() // 1_000_000]).fetchone()
    db.execute("COMMIT")
    n += 1
    if (rows, pending, bounds) != last:
        print(json.dumps([now, rows, pending, bounds]), flush=True)
        last = rows, pending, bounds
    if select.select([sys.stdin], [], [], 0.02)[0]:
        print(json.dumps({"samples": n, "max_gap_ms": round(gap*1000, 2), "end": now}), flush=True)
        break
