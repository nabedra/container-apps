#!/usr/bin/env python3
"""SEC-202 calibration of the "identical" definition, run on an idle cluster before any expectation is frozen.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 -B calibrate.py [samples] [seconds-between]

Takes the API state dump (lib202.Dumper) on the leader and the stored-state table hashes of the three controllers
(``nca cluster backup``, read with sqlite3) `samples` times, with an idle cluster in between, and prints which parts of
the dump and which tables change by themselves. What moves by itself is excluded from "identical" in expectations.md.
"""

import sys
import time

import lib202 as L
import restore_lib as R

args = [a for a in sys.argv[1:] if not a.startswith("--")]
samples = int(args[0]) if args else 12
every = float(args[1]) if len(args) > 1 else 10.0
key = R.read_key("admin")
net = L.Net(key, {"m1": R.ip("m1"), "m2": R.ip("m2"), "m4": R.ip("m4")})
fake_id = None
if "--fake" in sys.argv:  # one raw-joined worker that never starts a daemon, as the check uses for drain and removal
    inv = net.conn("m1").call("POST", "/v3/machines:invite", key, {"role": "worker", "expires_in": 1800000}).body
    net.conn("m1").call("POST", f"/v3/tokens/{inv['id']}:confirm", key, {})
    j = L.raw_join(net.conn("m2"), L.inner_bearer(inv["value"]), L.join_body(L.make_csr("cal"), "cal", R.ip("m1")[:-2] + "99"))
    fake_id = j.body["machine"]
    print("fake worker", fake_id, j.status)
# no volatile exclusion here: every machine field is compared, so that the moving ones show up
dumper = L.Dumper(net.conn("m1"), key, volatile=())
first = None
first_tabs = {}
moved = {}
tab_moved = {}
for i in range(samples):
    d = dumper.take()
    tabs = {m: L.backup_tables(m, "cal") for m in ("m1", "m2", "m4")}
    if first is None:
        first, first_tabs = d, tabs
    else:
        same, diff = L.Dumper.same(first, d)
        for k in diff:
            moved[k] = moved.get(k, 0) + 1
        if "machines" in diff:
            for a, b in zip(first["machines"], d["machines"]):
                for f in a:
                    if L.canon(a.get(f)) != L.canon(b.get(f)):
                        moved["machines." + f] = moved.get("machines." + f, 0) + 1
        for m in tabs:
            for t in tabs[m]:
                if tabs[m][t] != first_tabs[m].get(t):
                    tab_moved[(m, t)] = tab_moved.get((m, t), 0) + 1
    print(f"sample {i} digest {L.Dumper.digest(d)} events head {d['events']} revision {d['revision']} uptime {L.uptime()}", flush=True)
    time.sleep(every)
print("API parts that moved by themselves (count of samples):", moved or "none")
print("tables that moved by themselves (machine, table: count of samples):", {f"{m}.{t}": n for (m, t), n in sorted(tab_moved.items())} or "none")
print("tables read per controller:", {m: len(t) for m, t in first_tabs.items()})
if fake_id:
    r = net.conn("m1").call("DELETE", f"/v3/machines/{fake_id}", key)
    print("fake worker removed", r.status)
