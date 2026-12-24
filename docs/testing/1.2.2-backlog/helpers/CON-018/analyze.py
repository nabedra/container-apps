#!/usr/bin/env python3
"""CON-018: judge what check.py and proxy.py recorded in OUT_DIR.

    python3 analyze.py OUT_DIR

Writes OUT_DIR/checks.txt (one line per judged condition), summary.json and containers.tsv. Exit 1 when
a judged line fails. Lines that start with `info` are measured, not judged.

The version of a generation is the version current when the generation committed. Each app and its
secret have one writer, the driver, which writes one after the other: a deploy's generation holds the
version of the last set before it, a set's generation holds that set's version. "After a newer version"
means after the call that set it had answered, so after it had committed (one kernel, one clock).
"""
import collections
import glob
import gzip
import json
import os
import sys

OUT = sys.argv[1]
lines, failed = [], []


def check(name, ok, detail):
    lines.append(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")
    if not ok:
        failed.append(name)


def info(name, detail):
    lines.append(f"info {name}: {detail}")


def read(path):
    if not os.path.exists(path):
        path += ".gz"
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt") as f:
        return [json.loads(x) for x in f if x.strip()]


driver = read(os.path.join(OUT, "driver.jsonl"))
attempts = read(os.path.join(OUT, "attempts.jsonl"))
samples = read(os.path.join(OUT, "samples.jsonl"))
devents = []
for path in sorted(glob.glob(os.path.join(OUT, "docker-events-*.jsonl*"))):
    m = os.path.basename(path).split("-")[-1].split(".")[0]
    devents += [dict(e, m=m) for e in read(path[:-3] if path.endswith(".gz") else path)]

by = collections.defaultdict(list)
for r in driver:
    by[r["step"]].append(r)
plans = {r["app"]: r for r in by["plan"]}
sets = collections.defaultdict(list)
for r in by["set"]:
    sets[r["app"]].append(r)
generations = {(r["app"], r["generation"]): r for r in by["generation"]}
rotations = by["rotation"]
sha_of = {(app, s["version"]): s["sha"] for app, rows in sets.items() for s in rows}
end = by["end"][0] if by["end"] else {}
cluster = by["cluster"][0]
PART = cluster["part"]


def app_of(alloc):
    return alloc.split("/", 1)[0]


def expected(app, gen):
    g = generations.get((app, gen))
    return g and sha_of[(app, g["version"])]


def newer_at(app, gen):
    """When the first version newer than the generation's had surely committed."""
    g = generations.get((app, gen))
    later = [s["answered"] for s in sets[app] if g and s["version"] > g["version"]]
    return min(later) if later else None


def after_newer(row_t, app, gen):
    at = newer_at(app, gen)
    return at is not None and row_t > at


# -- the sequence -------------------------------------------------------------------------------------

done = {r["app"] for r in by["done"]}
want_rounds = sum(len(p["plan"]["rounds"]) for p in plans.values())
check("every seed ran to the end", len(done) == len(plans) and not by["failed"],
      f"{len(done)} of {len(plans)} seeds, {len(rotations)} of {want_rounds} rounds, {len(by['failed'])} aborted")
bad_sets = [s for rows in sets.values() for s in rows if s["version"] != s["previous"] + 1]
distinct = len({s["sha"] for rows in sets.values() for s in rows})
check("every set made the next version of a new value", not bad_sets and distinct == len(by["set"]),
      f"{len(by['set'])} sets, {len(bad_sets)} not previous+1, {distinct} distinct value hashes")
bad_gen = [r for r in by["generation"] if r["generation"] != r["expected"]]
last = {app: max((g for a, g in generations if a == app), default=0) for app in plans}
want_last = {app: 1 + 2 * len(p["plan"]["rounds"]) for app, p in plans.items()}
check("each deploy and each rotation made the next app generation", not bad_gen and last == want_last,
      f"{len(by['generation'])} generations, {len(bad_gen)} unexpected numbers, "
      f"{sum(last[a] == want_last[a] for a in plans)} of {len(plans)} apps end at generation 1 + 2 per round")

# -- containers ---------------------------------------------------------------------------------------

creates = [r for r in attempts if r.get("op") == "create"]
made = [r for r in creates if r.get("status") == 201]
starts = [r for r in attempts if r.get("op") == "start"]
cont = {r["cid"]: r for r in made}
reads = [r for r in samples if r["sha"]]
empty_reads = [r for r in samples if not r["sha"]]

wrong_request = [r for r in creates if r["env_sha"] != expected(app_of(r["alloc"]), r["gen"])]
check("every create request carries its generation's version", creates and not wrong_request,
      f"{len(creates) - len(wrong_request)} of {len(creates)} create requests")
wrong_inspect = [r for r in made if r["inspect_sha"] != expected(app_of(r["alloc"]), r["gen"])]
check("every created container holds its generation's version (docker inspect)", made and not wrong_inspect,
      f"{len(made) - len(wrong_inspect)} of {len(made)} containers")
wrong_read = [r for r in reads if r["sha"] != expected(app_of(r["alloc"]), r["gen"])]
check("every read inside a running container gives its generation's version", reads and not wrong_read,
      f"{len(reads) - len(wrong_read)} of {len(reads)} reads, of {len({r['cid'] for r in reads})} containers; "
      f"{len(empty_reads)} reads found the container gone")

hashes = collections.defaultdict(set)
for r in made:
    hashes[(app_of(r["alloc"]), r["gen"])] |= {r["env_sha"], r["inspect_sha"]}
read_hashes = collections.defaultdict(set)
for r in reads:
    read_hashes[(app_of(r["alloc"]), r["gen"])].add(r["sha"])
    hashes[(app_of(r["alloc"]), r["gen"])].add(r["sha"])
mixed = [k for k, v in hashes.items() if len(v) != 1]
check("within each generation every container carries the same version", hashes and not mixed,
      f"{len(hashes) - len(mixed)} of {len(hashes)} generations with containers hold one hash "
      f"({len(generations)} generations committed, {len(generations) - len(hashes)} never got a container)")
mixed_read = [k for k, v in read_hashes.items() if len(v) != 1]
check("hashes of the variable inside the containers agree per nca.generation label",
      read_hashes and not mixed_read,
      f"{len(read_hashes) - len(mixed_read)} of {len(read_hashes)} (app, label) pairs")

# the same label on the containers themselves, and nothing unseen
ev_create = {e["id"]: e for e in devents if e["e"] == "create"}
ev_start = [e for e in devents if e["e"] == "start"]
check("Docker's create events are exactly the containers the proxy saw made", set(ev_create) == set(cont),
      f"{len(ev_create)} events, {len(cont)} seen, {len(set(ev_create) ^ set(cont))} differ")
unknown_start = [e for e in ev_start if e["id"] not in cont]
bad_label = [r for r in reads if r["cid"] in cont and cont[r["cid"]]["gen"] != r["gen"]]
check("every container Docker started or that was read is one of them, with that generation label",
      not unknown_start and not bad_label and all(r["cid"] in cont for r in reads),
      f"{len(ev_start)} start events, {len(unknown_start)} unknown; {len(bad_label)} label differences")
ran = {e["id"] for e in ev_start}
info("containers", f"{len(made)} created, {len(ran)} ran, {len(ran & {r['cid'] for r in reads})} of those read inside")

# -- after a newer version ----------------------------------------------------------------------------

late_made = [r for r in made if after_newer(r["t"], app_of(r["alloc"]), r["gen"])]
first_create = {}
for r in creates:
    first_create.setdefault((r["m"], r["alloc"], r["gen"], r["at"]), r["t"])
late_first = [r for r in late_made
              if after_newer(first_create[(r["m"], r["alloc"], r["gen"], r["at"])], app_of(r["alloc"]), r["gen"])]
info("containers created after a newer version had committed",
     f"{len(late_made)}, of them {len(late_first)} whose allocation had not asked for a create before it; "
     f"{sum(r['inspect_sha'] == expected(app_of(r['alloc']), r['gen']) for r in late_made)} hold the old version")
ok_starts = [r for r in starts if r.get("status") == 204]
late_starts = [r for r in ok_starts if after_newer(r["t"], app_of(r["alloc"]), r["gen"])]
injected_before = collections.defaultdict(list)
for r in attempts:
    if r.get("injected") in ("create", "start"):
        injected_before[(r["alloc"], r["gen"], r["at"])].append(r["t"])
started_before = collections.defaultdict(list)
for r in ok_starts:
    started_before[(r["alloc"], r["gen"], r["at"])].append(r["t"])
retry_late = [r for r in late_starts if any(t < r["t"] for t in injected_before[(r["alloc"], r["gen"], r["at"])])
              and not any(t < r["t"] for t in started_before[(r["alloc"], r["gen"], r["at"])])]
again_late = [r for r in late_starts if any(t < r["t"] for t in started_before[(r["alloc"], r["gen"], r["at"])])]
info("successful starts after a newer version had committed",
     f"{len(late_starts)}: {len(retry_late)} after failed attempts of the allocation, {len(again_late)} restarts, "
     f"{len(late_starts) - len(retry_late) - len(again_late)} first attempts; "
     f"{sum(cont[r['cid']]['inspect_sha'] == expected(app_of(r['alloc']), r['gen']) for r in late_starts)} "
     f"hold the old version")
late_reads = [r for r in reads if after_newer(r["t"], app_of(r["alloc"]), r["gen"])]
info("reads inside old containers after a newer version had committed",
     f"{len(late_reads)} of {len({r['cid'] for r in late_reads})} containers, "
     f"{sum(r['sha'] == expected(app_of(r['alloc']), r['gen']) for r in late_reads)} give the old version")

# -- restarts after the rotation ------------------------------------------------------------------------

asked = [r for r in by["restart"] if not r.get("none")]
for how in ("kill", "rm"):
    rows = [r for r in asked if r["how"] == how and r["done"]]
    again, held, replaced = 0, 0, 0
    for r in rows:
        later = [s for s in ok_starts if (s["alloc"], s["gen"], s["at"]) == (r["alloc"], r["gen"], r["at"])
                 and s["t"] > r["t"]]
        if later:
            again += 1
            held += cont[later[0]["cid"]]["inspect_sha"] == expected(app_of(r["alloc"]), r["gen"])
            replaced += later[0]["cid"] != r["cid"]
    info(f"restarts of an old-generation pod after the rotation ({how})",
         f"{len(rows)} containers {'killed' if how == 'kill' else 'removed'}; {again} of those allocations started "
         f"again ({replaced} in a new container), {held} with their generation's version")
info("restarts not made", f"{len(by['restart']) - len(asked)} rounds found no running old container, "
     f"{sum(not r['done'] for r in asked)} commands failed")

# -- the moments of the rotations ---------------------------------------------------------------------

set_of = {(r["app"], r["version"]): r for r in by["set"]}
missing = [r for r in rotations if r["point"] != "commit" and r["trigger"] is None]
check("every rotation was sent at the moment its round names", not missing,
      f"{len(rotations) - len(missing)} of {len(rotations)} rounds")


def rotation_set(r):
    return set_of[(r["app"], generations[(r["app"], r["new_generation"])]["version"])]


for point in ("commit", "first", "retry"):
    rows = [r for r in rotations if r["point"] == point]
    if not rows:
        continue
    g_made = [sum(app_of(c["alloc"]) == r["app"] and c["gen"] == r["deployed_generation"] for c in made) for r in rows]
    after = [sum(app_of(c["alloc"]) == r["app"] and c["gen"] == r["deployed_generation"]
                 and c["t"] > rotation_set(r)["answered"] for c in made) for r in rows]
    detail = (f"{len(rows)} rounds ({sum(r['fail'] for r in rows)} with failing starts); containers of the deploy's "
              f"generation: {sum(g_made)} in {sum(n > 0 for n in g_made)} rounds, {sum(after)} of them created after "
              f"the rotation had answered, in {sum(n > 0 for n in after)} rounds")
    if point == "commit":
        gap = sorted(rotation_set(r)["sent"] - r["deploy_answered"] for r in rows)
        before = 0
        for r in rows:
            first = [s["answered"] for s in ok_starts if app_of(s["alloc"]) == r["app"]
                     and s["gen"] == r["deployed_generation"]]
            before += not first or rotation_set(r)["answered"] < min(first)
        detail += (f"; set sent {gap[0] * 1000:.0f} to {gap[-1] * 1000:.0f} ms after the deploy answered; in "
                   f"{before} rounds it had answered before any pod of that generation was started")
    else:
        gap = sorted(rotation_set(r)["sent"] - r["trigger_answered"] for r in rows if r["trigger"])
        if gap:
            what = "the first start had answered" if point == "first" else "the failed attempt was answered"
            detail += f"; set sent {gap[0] * 1000:.0f} to {gap[-1] * 1000:.0f} ms after {what}"
    if point == "retry":
        waiting = 0
        for r in rows:
            sent = rotation_set(r)["sent"]
            hit = [a for a in attempts if a.get("t") == r["trigger"] and "injected" in a]
            if not hit:
                continue
            a = hit[0]
            if a["op"] == "pull":
                keys = [tuple(k) for k in a["waiting"]]
            else:
                keys = [(a["alloc"], a["gen"], a["at"])]
            nxt = [b["t"] for b in attempts if b.get("m") == a["m"] and b.get("op") in ("create", "start")
                   and (b.get("alloc"), b.get("gen"), b.get("at")) in keys and b["t"] > a["t"]]
            waiting += not nxt or min(nxt) > sent
        detail += (f"; in {waiting} rounds it was sent before the failed allocation's next create or start "
                   f"(after the 1st failure {sum(r['after_failure'] == 1 for r in rows)}, "
                   f"after the 2nd {sum(r['after_failure'] == 2 for r in rows)})")
    info(f"rotation '{point}'", detail)

if PART == "live":
    r = rotations[0]
    at = r["pods_at_rotation"]
    new = [p for p in at if p[0] == r["deployed_generation"]]
    check("the rotation was made during a rollout", sum(p[1] for p in new) < cluster["replicas"],
          f"pods (generation, ready) just before the set: {at}")

# -- the rest -----------------------------------------------------------------------------------------

errors = [r for r in attempts if r.get("op") == "proxy-error"]
check("the proxy had no error", not errors, f"{len(errors)} errors")
check("no secret value is in any output file", end.get("value_occurrences") == 0,
      f"{end.get('value_occurrences')} occurrences of {end.get('values')} values")
info("injected failures", str(dict(collections.Counter(r["injected"] for r in attempts if "injected" in r))))
info("api retries", f"{len(end.get('retries', []))}")
info("driver problems", f"{len(end.get('problems', []))}: {end.get('problems', [])[:5]}")
info("leader", f"{cluster['leader']} at the start, {end.get('leader')} at the end")
info("observers", "longest interval between two sweeps "
     f"{max((s['longest_interval'] for s in end.get('samplers', [])), default=None)} s")

with open(os.path.join(OUT, "containers.tsv"), "w") as f:
    f.write("app\tgeneration\tversion\tmachine\tcid\texpected_sha\tinspect_sha\treads\treads_equal\t"
            "created_after_newer\n")
    for r in made:
        app = app_of(r["alloc"])
        mine = [s for s in reads if s["cid"] == r["cid"]]
        want = expected(app, r["gen"])
        f.write("\t".join(map(str, [
            app, r["gen"], generations[(app, r["gen"])]["version"], r["m"], r["cid"][:12], want[:16],
            r["inspect_sha"][:16], len(mine), sum(s["sha"] == want for s in mine),
            int(after_newer(r["t"], app, r["gen"]))])) + "\n")

with open(os.path.join(OUT, "checks.txt"), "w") as f:
    f.write("\n".join(lines) + "\n")
with open(os.path.join(OUT, "summary.json"), "w") as f:
    json.dump({"part": PART, "failed": failed, "seeds": sorted(p["seed"] for p in plans.values())}, f)
print("\n".join(lines))
print(f"RESULT {PART}: {len(failed)} judged lines fail")
sys.exit(1 if failed else 0)
