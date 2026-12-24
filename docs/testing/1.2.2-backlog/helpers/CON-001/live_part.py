#!/usr/bin/env python3
"""CON-001, live part: 5 machines (m1..m3 controllers, m4 and m5 idle), a worker token with max uses 1, and `nca join` started
on m4 (through peer m1) and on m5 (through peer m2) at one moment. Rows L1 to L4 of ``expectations.md``. The join token is held in
memory and written to nothing; the output of the two joins is stored after a read for secrets.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 live_part.py [--out DIR]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "CON-001"))
ARGS = ap.parse_args()

import lib  # noqa: E402
from lib import live  # noqa: E402

OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
CONTROLLERS = lib.CONTROLLERS
JOINERS = {"m4": "m1", "m5": "m2"}  # joiner machine -> the peer it is given
ROWS = []
SCRIPT = ('T=$1; while [ "$(date +%s%N)" -lt "$T" ]; do :; done; echo "T0=$(date +%s%N)" >&2; '
          'exec nca join --peer "$2" --token-stdin --advertise "$3"')


def uptime():
    return open("/proc/loadavg").read().split()[0]


def expect(name, cond, detail=""):
    ROWS.append({"name": name, "ok": bool(cond), "detail": detail})
    print(f"{'PASS' if cond else 'FAIL'} {name} {detail}"[:900], flush=True)
    return bool(cond)


def main():
    t_all = time.time()
    print("load", uptime(), "start", time.strftime("%H:%M:%S", time.gmtime()), "UTC", flush=True)
    st0 = live.cli("m1", "cluster", "status")
    ms0 = live.cli("m1", "machines")["items"]
    print("PREFLIGHT", json.dumps({"leader": st0["leader_id"], "voters": st0["voter_ids"], "quorum": st0["quorum_available"],
                                    "machines": [(m["id"], m["role"], m["state"]) for m in ms0], "version": lib.daemon_version()}), flush=True)
    # one token, worker, max uses 1, through the CLI
    out = live.mx("m1", "nca", "--json", "machine", "invite", "--role", "worker", "--max-uses", "1", "--expires-in", "10m")
    tok = json.loads(out)
    value, tid = tok.pop("value"), tok["id"]
    del out
    pre = {m: lib.read_state(m, [tid]) for m in CONTROLLERS}
    t0 = pre["m1"]["tokens"].get(tid, {})
    idle = {m: json.loads(live.mx(m, "nca", "--json", "status", check=False) or "{}").get("local", {}).get("initialised") for m in JOINERS}
    expect("L1", len(ms0) == 3 and len(st0["voter_ids"]) == 3 and idle == {"m4": False, "m5": False}
           and all(pre[m]["tokens"].get(tid, {}).get("uses_left") == "1" and pre[m]["tokens"][tid]["state"] == "active" for m in CONTROLLERS),
           f"machines={len(ms0)} voters={len(st0['voter_ids'])} joiners_initialised={idle} token_role={t0.get('role')} "
           f"uses_left={[pre[m]['tokens'].get(tid, {}).get('uses_left') for m in CONTROLLERS]} leader={st0['leader_id']}")
    lib.cap_start()
    target = time.time_ns() + 6_000_000_000
    procs = {}
    for m, peer in JOINERS.items():
        p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "sh", "-c", SCRIPT, "sh", str(target),
                              f"{live.ip_of(peer)}:7400", f"{live.ip_of(m)}:7400"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p.stdin.write((value + "\n").encode())
        p.stdin.close()
        procs[m] = p
    del value
    t_exit, res = {}, {}
    deadline = time.time() + 240
    while len(t_exit) < len(procs) and time.time() < deadline:
        for m, p in procs.items():
            if m not in t_exit and p.poll() is not None:
                t_exit[m] = time.time_ns()
        time.sleep(0.01)
    for m, p in procs.items():
        if p.poll() is None:
            p.kill()
        so, se = p.communicate()
        se = se.decode(errors="replace")
        t0_line = next((ln for ln in se.splitlines() if ln.startswith("T0=")), "T0=0")
        rest = "\n".join(ln for ln in se.splitlines() if not ln.startswith("T0="))
        res[m] = {"rc": p.returncode, "t0_ns": int(t0_line[3:]), "t_exit_ns": t_exit.get(m), "stdout": so.decode(errors="replace")[-600:],
                  "stderr": rest[-600:]}
    start_spread_ms = abs(res["m4"]["t0_ns"] - res["m5"]["t0_ns"]) / 1e6
    # the winner becomes a machine of the cluster
    def settled():
        ms = live.cli("m1", "machines")["items"]
        return len(ms) == 4 and all(m["state"] == "active" for m in ms)
    try:
        live.wait_until("4 active machines", settled, 120, every=2)
        settled_ok = True
    except TimeoutError:
        settled_ok = False
    time.sleep(1.0)
    post = {m: lib.read_state(m, [tid]) for m in CONTROLLERS}
    conns = lib.cap_stop()
    # install ids of the two joiners (written by `nca join` before its first request)
    inst = {}
    for m in JOINERS:
        rows = live.mx(m, "sqlite3", "-readonly", "/var/lib/nca/local.db", "SELECT value FROM identity WHERE key='install_id'", check=False)
        inst[m] = rows.strip()
    # arrival of each joiner's requests at the controllers
    arrivals = {}
    allpk = {}
    for m in JOINERS:
        ip = live.ip_of(m)
        pk = []
        for node in CONTROLLERS:
            for (cip, port), packets in conns[node].items():
                if cip == ip:
                    for t, n in sorted(packets):
                        if t >= target - 1_000_000_000:
                            pk.append((t, node, port, n))
        pk.sort()
        allpk[m] = pk
        big = [x for x in pk if x[3] >= lib.MIN_REQUEST and x[0] >= res[m]["t0_ns"]]
        arrivals[m] = big[0] if big else None
    arr_spread_ms = abs(arrivals["m4"][0] - arrivals["m5"][0]) / 1e6 if all(arrivals.values()) else None
    expect("L2", start_spread_ms <= 50 and arr_spread_ms is not None and arr_spread_ms <= 50,
           f"process_start_spread_ms={start_spread_ms:.2f} request_arrival_spread_ms={arr_spread_ms if arr_spread_ms is None else round(arr_spread_ms, 2)} "
           f"arrivals={{{', '.join(f'{m}: (to {a[1]} +{(a[0] - res[m]['t0_ns']) / 1e6:.1f} ms after start, {a[3]} B)' for m, a in arrivals.items() if a)}}} load={uptime()}")
    rcs = {m: res[m]["rc"] for m in JOINERS}
    winners = [m for m, r in rcs.items() if r == 0]
    losers = [m for m, r in rcs.items() if r not in (0, None)]
    expect("L3", len(winners) == 1 and len(losers) == 1 and (res[losers[0]]["stderr"].strip() or res[losers[0]]["stdout"].strip()) != "",
           f"exit codes={rcs}; loser error text={(res[losers[0]]['stderr'].strip() or res[losers[0]]['stdout'].strip())[:200] if losers else None!r}")
    rows1 = post["m1"]["machines"]
    tables = [lib_table for lib_table in (sorted(post[m]["machines"]) for m in CONTROLLERS)]
    ms_after = live.cli("m1", "machines")["items"]
    win_row = [r for r in rows1 if r[1] == inst.get(winners[0])] if winners else []
    lose_rows = [r for r in rows1 if losers and r[1] == inst.get(losers[0])]
    toks = [post[m]["tokens"].get(tid, {}) for m in CONTROLLERS]
    expect("L4", settled_ok and len(ms_after) == 4 and len(rows1) == 4 and tables[0] == tables[1] == tables[2]
           and all(t.get("uses_left") == "0" for t in toks) and len(win_row) == 1 and win_row[0][3] == tid and not lose_rows
           and len({r[4] for r in rows1}) == 4 and all(post[m]["identities"] == 4 for m in CONTROLLERS) and inst["m4"] != inst["m5"] and all(inst.values()),
           f"machines_api={len(ms_after)} states={[m['state'] for m in ms_after]} rows={[len(post[m]['machines']) for m in CONTROLLERS]} equal={tables[0] == tables[1] == tables[2]} "
           f"uses_left={[t.get('uses_left') for t in toks]} winner={winners} winner_rows={len(win_row)} loser_rows={len(lose_rows)} "
           f"distinct_blocks={len({r[4] for r in rows1})} identities={[post[m]['identities'] for m in CONTROLLERS]}")
    st1 = live.cli("m1", "cluster", "status")
    print("END", json.dumps({"leader_end": st1["leader_id"], "voters": st1["voter_ids"], "quorum": st1["quorum_available"]}), flush=True)
    fails = [r for r in ROWS if not r["ok"]]
    print(("PASS" if not fails else "FAIL") + f": {len(fails)} failures of {len(ROWS)} rows in {(time.time() - t_all):.0f} s; load end {uptime()}", flush=True)
    summary = {"token_id": tid, "target_ns": target, "joiners": {m: {k: v for k, v in res[m].items()} for m in res},
               "install_ids": inst, "packets_from_joiners": {m: [{"t_ns": t, "controller": n, "port": p, "bytes": b,
                                                                  "ms_after_start": round((t - res[m]["t0_ns"]) / 1e6, 2)} for t, n, p, b in allpk[m]]
                                                             for m in allpk},
               "arrival_ns": {m: (a[0] if a else None) for m, a in arrivals.items()}, "rows": ROWS}
    with open(OUT / "live.json", "w") as f:
        json.dump(summary, f, indent=1)
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
