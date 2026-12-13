#!/usr/bin/env python3
"""Normalize and compare VDEP-001 membership snapshots.

  snapshot_join.py DIR OUT            read the CLI files of `common.sh snap` and api.json, write OUT
  snapshot_join.py --compare A B      exit 0 when membership, token inventory and declarations agree
  snapshot_join.py --describe A       print a one-line summary per controller view

Volatile fields (last_seen, idle_since, resource numbers) are dropped. Everything a rejection
must leave alone is kept: cluster ID, voters, leader, machine rows, every invite's remaining uses
and expiry, and every app declaration.
"""
import json
import sys
from pathlib import Path


def machine_rows(body):
    rows = []
    for m in (body or {}).get("items", []):
        rows.append({k: m.get(k) for k in ("id", "role", "state", "raft_role", "address",
                                           "ingress", "labels", "daemon_version")})
    return sorted(rows, key=lambda r: r["id"])


def token_rows(body):
    rows = [{k: t.get(k) for k in ("id", "scope", "uses_left", "expires_at")}
            for t in (body or {}).get("items", [])]
    return sorted(rows, key=lambda r: r["id"])


def cluster_row(body):
    keys = ("id", "name", "voter_ids", "leader_id", "machine_count", "quorum_available",
            "app_count", "pod_count", "revision")
    return {k: (body or {}).get(k) for k in keys}


def db_rows(text):
    """Raw invite rows read from each controller's replicated state: id|role|expires_at|uses_left|state."""
    rows = [line.split("|") for line in (text or "").splitlines() if line.strip()]
    return sorted([{"id": r[0], "role": r[1], "expires_at": r[2] or None,
                    "uses_left": None if r[3] == "" else int(r[3]), "state": r[4]} for r in rows],
                  key=lambda r: r["id"])


def view(cluster, machines, tokens, apps, declarations, tokens_db=None):
    return {
        "tokens_db": tokens_db,
        "cluster": cluster_row(cluster),
        "machines": machine_rows(machines),
        "tokens": token_rows(tokens),
        "app_ids": sorted(a["id"] for a in (apps or {}).get("items", [])),
        "declarations": {k: declarations[k] for k in sorted(declarations)},
    }


def load(path):
    return json.loads(Path(path).read_text())


def build(directory, out):
    d = Path(directory)
    snap = {"cli": {}, "api": {}}
    for m in ("m1", "m2", "m4"):
        decl = {}
        for f in sorted(d.glob(f"{m}.app-*.json")):
            body = load(f)
            decl[f.name[len(m) + 5:-5]] = body
        snap["cli"][m] = view(load(d / f"{m}.cluster.json"), load(d / f"{m}.machines.json"),
                              load(d / f"{m}.tokens.json"), load(d / f"{m}.apps.json"), decl,
                              db_rows((d / f"{m}.tokens-db.txt").read_text()))
    for host, v in load(d / "api.json").items():
        statuses = {k: v[k]["status"] for k in ("cluster", "machines", "tokens", "apps")}
        decl = {k: x["body"] for k, x in v["declarations"].items()}
        snap["api"][host] = view(v["cluster"]["body"], v["machines"]["body"], v["tokens"]["body"],
                                 v["apps"]["body"], decl)
        snap["api"][host]["statuses"] = statuses
    worker = d / "m3.status.json"
    if worker.exists() and worker.stat().st_size:
        local = load(worker).get("local", {})
        snap["worker_m3_local"] = {k: local.get(k) for k in ("cluster_id", "leader", "voter", "machine")}
    Path(out).write_text(json.dumps(snap, indent=1, sort_keys=True) + "\n")


def agree(snap):
    """Whether the controllers' views agree with each other (CLI and API)."""
    views = [{k: v for k, v in x.items() if k != "tokens_db"} for x in snap["cli"].values()] + \
            [{k: v for k, v in x.items() if k not in ("statuses", "tokens_db")} for x in snap["api"].values()]
    first = views[0]
    return all(v == first for v in views)


def describe(snap):
    for kind in ("cli", "api"):
        for name, v in snap[kind].items():
            c = v["cluster"]
            print(f"{kind} {name}: cluster {c['id']} voters {','.join(x[-1] for x in c['voter_ids'])} "
                  f"leader {(c['leader_id'] or '')[-1:]} machines {c['machine_count']} "
                  f"members {[m['id'][-1] + ':' + str(m['raft_role']) for m in v['machines']]} "
                  f"invites {[(t['id'], t['scope'], t['uses_left']) for t in v['tokens'] if 'join' in t['scope']]} "
                  f"apps {v['app_ids']}")
    print("controllers agree:", agree(snap))


def compare(a, b, skip=()):
    sa, sb = load(a), load(b)
    ok = True
    for kind in ("cli", "api"):
        for name in sa[kind]:
            for part in ("cluster", "machines", "tokens", "tokens_db", "app_ids", "declarations"):
                if part in skip:
                    continue
                same = sa[kind][name][part] == sb[kind][name][part]
                if not same:
                    ok = False
                    print(f"DIFFERENT {kind} {name} {part}")
                    print("  before:", json.dumps(sa[kind][name][part], sort_keys=True))
                    print("  after: ", json.dumps(sb[kind][name][part], sort_keys=True))
    # The worker's cached leader hint lags behind elections; membership is cluster, voter and machine.
    worker = lambda snap: {k: v for k, v in (snap.get("worker_m3_local") or {}).items() if k != "leader"}
    if worker(sa) != worker(sb):
        ok = False
        print("DIFFERENT worker m3 local view")
    print("unchanged membership, invite uses and declarations on m1 m2 m4 (CLI and API):", ok)
    return 0 if ok else 1


def recheck(directory):
    """Re-evaluate every stored chain comparison with the current comparator, from the stored snapshots."""
    d = Path(directory)
    bad = 0
    for f in sorted(d.glob("compare-*-to-*.txt")):
        before, after = f.name[len("compare-"):-len(".txt")].split("-to-", 1)
        a, b = d / f"snap-{before}.json", d / f"snap-{after}.json"
        if before == "pre-kill":
            rc = members_only(a, b)
        elif before == "expired-before":
            rc = compare(a, b, skip=("tokens",))
        else:
            rc = compare(a, b)
        print(f"{'ok  ' if rc == 0 else 'BAD '}{before} -> {after}")
        bad += rc != 0
    print("chain comparisons rechecked:", "all unchanged" if not bad else f"{bad} differ")
    return 1 if bad else 0


def members_only(a, b):
    """Cluster ID, voters and machine rows agree (declarations may differ)."""
    sa, sb = load(a), load(b)
    ok = True
    for kind in ("cli", "api"):
        for name in sa[kind]:
            strip = lambda rows: [{k: v for k, v in m.items() if k != "raft_role"} for m in rows]
            ok &= strip(sa[kind][name]["machines"]) == strip(sb[kind][name]["machines"])
            for key in ("id", "voter_ids", "machine_count"):
                ok &= sa[kind][name]["cluster"][key] == sb[kind][name]["cluster"][key]
    print("same cluster ID, voters and machines before and after:", bool(ok))
    return 0 if ok else 1


def joined(a, b, token_id, expect_role):
    """Exactly one machine of EXPECT_ROLE was added, invite TOKEN_ID lost one use, declarations
    and the earlier voters are unchanged, on every controller (CLI and API)."""
    sa, sb = load(a), load(b)
    ok = True
    for kind in ("cli", "api"):
        for name in sa[kind]:
            va, vb = sa[kind][name], sb[kind][name]
            new = [m for m in vb["machines"] if m["id"] not in {x["id"] for x in va["machines"]}]
            if len(new) != 1 or new[0]["role"] != expect_role or va["cluster"]["id"] != vb["cluster"]["id"]:
                ok = False
                print(f"UNEXPECTED {kind} {name}: new machines {new}")
            if not set(va["cluster"]["voter_ids"]) <= set(vb["cluster"]["voter_ids"]):
                ok = False
                print(f"UNEXPECTED {kind} {name}: an earlier voter left")
            ta = {t["id"]: t for t in va["tokens"]}
            tb = {t["id"]: t for t in vb["tokens"]}
            if set(ta) != set(tb) or any(ta[i] != tb[i] for i in ta if i != token_id) \
               or tb[token_id]["uses_left"] != ta[token_id]["uses_left"] - 1:
                ok = False
                print(f"UNEXPECTED {kind} {name}: invites {ta.get(token_id)} -> {tb.get(token_id)}")
            if kind == "cli":
                da = {t["id"]: t for t in va["tokens_db"]}
                db = {t["id"]: t for t in vb["tokens_db"]}
                if set(da) != set(db) or any(da[i] != db[i] for i in da if i != token_id) \
                   or db[token_id]["uses_left"] != da[token_id]["uses_left"] - 1:
                    ok = False
                    print(f"UNEXPECTED {kind} {name}: raw invite rows {da.get(token_id)} -> {db.get(token_id)}")
            if va["declarations"] != vb["declarations"]:
                ok = False
                print(f"UNEXPECTED {kind} {name}: declarations changed")
    print(f"exactly one {expect_role} added, invite {token_id} lost one use, declarations unchanged:", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    if sys.argv[1] == "--recheck":
        sys.exit(recheck(sys.argv[2]))
    if sys.argv[1] == "--members":
        sys.exit(members_only(sys.argv[2], sys.argv[3]))
    if sys.argv[1] == "--joined":
        sys.exit(joined(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]))
    if sys.argv[1] == "--compare":
        sys.exit(compare(sys.argv[2], sys.argv[3]))
    if sys.argv[1] == "--compare-without-api-inventory":
        # An invite that has expired drops out of GET /v3/tokens by design; its raw row stays.
        sys.exit(compare(sys.argv[2], sys.argv[3], skip=("tokens",)))
    if sys.argv[1] == "--describe":
        describe(load(sys.argv[2]))
        sys.exit(0)
    build(sys.argv[1], sys.argv[2])
