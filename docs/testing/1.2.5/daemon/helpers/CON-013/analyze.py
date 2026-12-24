#!/usr/bin/env python3
"""CON-013: judge what drive.py and proxy.py (live), or con013.rs (simulated), recorded in OUT_DIR.

    python3 analyze.py OUT_DIR

Writes OUT_DIR/checks.txt (one line per judged condition), summary.json and allocations.tsv. Exit 1
when a judged line fails. Lines that start with `info` are measured, not judged.

"Current generation" is the record's own: the machine's view lists exactly this allocation as active,
and no active allocation of the same instance there has a higher generation. The stricter words (no
deploy of a higher generation committed before the request arrived) are measured and not judged, as
EXPECTED.md says.
"""
import bisect
import collections
import gzip
import json
import os
import sys

OUT = sys.argv[1]
SLACK = 0.002
lines, failed = [], []


def check(name, ok, detail):
    lines.append(f"{'ok  ' if ok else 'FAIL'} {name}: {detail}")
    if not ok:
        failed.append(name)


def info(name, detail):
    lines.append(f"info {name}: {detail}")


def read(name):
    path = os.path.join(OUT, name)
    opener = open
    if not os.path.exists(path):
        path, opener = path + ".gz", gzip.open
    with opener(path, "rt") as f:
        return [json.loads(x) for x in f if x.strip()]


driver = read("driver.jsonl")
attempts = read("attempts.jsonl")
events = sorted(read("events.jsonl"), key=lambda e: e["id"])
opener = open if os.path.exists(os.path.join(OUT, "samples.json")) else gzip.open
with opener(os.path.join(OUT, "samples.json" if opener is open else "samples.json.gz"), "rt") as f:
    samples = json.load(f)
MACHINES = [s["machine"] for s in samples]

seeds = {r["app"]: r for r in driver if r.get("step") == "plan"}
tags_of = {app: r.get("tags", list("abcd")) for app, r in seeds.items()}
deploys = {(r["app"], r["step"].split()[1]): r for r in driver if r.get("step", "").startswith("deploy ")}
conditions = {(r["app"], r["step"].split()[1]): r for r in driver if r.get("step", "").startswith("condition ")}
finals = {r["app"]: r for r in driver if r.get("step") == "final"}
aborted = {r["app"]: r["error"] for r in driver if r.get("step") == "failed"}

# -- the committed generations and their pins ---------------------------------------------------------

commits = {}                                   # (app, generation) -> app.created/updated event
for e in events:
    if e["type"] in ("app.created", "app.updated") and e["app_id"] in seeds:
        commits.setdefault((e["app_id"], e["data"]["generation"]), e)
pin, config_of, pin_owner, gen_of_tag = {}, {}, {}, {}
for (app, tag), d in deploys.items():
    event = next((e for (a, g), e in commits.items() if a == app and e["data"]["revision"] == d["revision"]), None)
    if event is None:
        continue
    generation = event["data"]["generation"]
    gen_of_tag[(app, tag)] = generation
    pin[(app, generation)] = d["pin"]
    config_of[(app, generation)] = seeds[app]["pushed"][tag]["config"]
    pin_owner[d["pin"]] = (app, generation)

expected_apps = len(seeds)
check("sequence: every seed ran to the end", expected_apps > 0 and len(finals) == expected_apps and not aborted,
      f"{len(finals)} of {expected_apps} seeds, {len(aborted)} aborted {dict(list(aborted.items())[:3])}")
numbered = [app for app in seeds
            if [gen_of_tag.get((app, t)) for t in tags_of[app]] == list(range(1, len(tags_of[app]) + 1))]
check("sequence: the deploys are generations 1, 2, 3, ... in order", len(numbered) == expected_apps,
      f"{len(numbered)} of {expected_apps} apps")
pinned_right = sum(1 for (app, t), d in deploys.items() if d["pin"] == seeds[app]["pushed"][t]["digest"])
check("pin: the digest the deploy pinned is the digest the tag held then", pinned_right == len(deploys),
      f"{pinned_right} of {len(deploys)} deploys")


def ready_before(app, generation, event_id):
    return len({e["data"]["pod_id"] for e in events if e["type"] == "pod.ready" and e["app_id"] == app
                and e["data"]["generation"] == generation and e["id"] < event_id})




def superseding_step(tag, need):
    """The deploy of `tag` came once `need` replicas were ready at the generation before it, while
    the rollout of that generation had not finished (an older pod, or a pod of it not ready, was
    still listed when the deploy was sent)."""
    apps = [a for a in seeds if tag in tags_of[a]]
    if not apps:
        return
    ready, open_rollout = [], 0
    for app in apps:
        generation = tags_of[app].index(tag) + 1
        row = conditions.get((app, tag))
        if row is None or (app, generation) not in commits:
            continue
        ready.append(ready_before(app, generation - 1, commits[(app, generation)]["id"]))
        previous = row["previous_generation"]
        open_rollout += any(p[1] < previous or (p[1] == previous and not p[2]) for p in row["pods_at_deploy"])
    check(f"sequence: {tag} was committed once {need} replicas had reached the generation before it, "
          "with that rollout unfinished",
          len(ready) == len(apps) and all(n >= need for n in ready) and open_rollout == len(apps),
          f"pods ready at it before the commit (event order), count: {dict(sorted(collections.Counter(ready).items()))}; "
          f"rollout unfinished when sent: {open_rollout} of {len(apps)}")


superseding_step("c", 2)
superseding_step("d", 1)
superseding_step("r", 2)

# -- the views -----------------------------------------------------------------------------------------

views = {}
view_errors = 0
for m in MACHINES:
    held, versions = {}, []
    for row in read(f"views-{m}.jsonl"):
        if "error" in row:
            view_errors += 1
            continue
        if "end" in row:
            info(f"view of {m}", f"{row['polls']} polls, longest gap {row['max_gap']} s, {row['errors']} read errors "
                                 f"(first: {row.get('first_error')}), "
                                 f"{len(versions)} versions")
            continue
        held = dict(held)
        for k in row["del"]:
            held.pop(k, None)
        held.update(row["set"])
        versions.append((row["lo"], row["hi"], held))
    views[m] = (versions, [v[1] for v in versions])


def possible_views(m, t):
    """Every version of m's view that may have been current at t."""
    versions, his = views[m]
    i = bisect.bisect_left(his, t - SLACK)          # versions[i-1] was surely read before t
    out = []
    j = max(i - 1, 0)
    while j < len(versions) and versions[j][0] - SLACK <= t:
        out.append(versions[j][2])
        j += 1
    if not out and versions and i > 0:
        out.append(versions[i - 1][2])
    return out


def judge_view(m, alloc, gen, at, t):
    """(listed active, and highest active generation of the instance there, only by the sampling window)."""
    key = f"{alloc}|{gen}|{at}"
    listed, highest = [], []
    for v in possible_views(m, t):
        active = v.get(key, [None])[0] == "active"
        listed.append(active)
        if active:
            gens = [int(k.split("|")[1]) for k, s in v.items() if k.split("|")[0] == alloc and s[0] == "active"]
            highest.append(gen == max(gens))
    return any(listed), any(highest), any(listed) and not all(listed)


def newest_committed(app, t):
    return max([g for (a, g), e in commits.items() if a == app and e["timestamp"] / 1000 <= t] or [0])


def superseded_at(app, gen):  # noqa: E301
    return min([e["timestamp"] / 1000 for (a, g), e in commits.items() if a == app and g > gen] or [float("inf")])


# -- the requests ------------------------------------------------------------------------------------

app_of = lambda alloc: alloc.split("/")[0]                                            # noqa: E731
creates = [r for r in attempts if r["op"] == "create" and app_of(r["alloc"]) in seeds]
made = [r for r in creates if r.get("status") == 201]
starts = [r for r in attempts if r["op"] == "start" and app_of(r["alloc"]) in seeds]
pulls = [r for r in attempts if r["op"] == "pull" and r["digest"] in pin_owner]
errors = [r for r in attempts if r["op"] == "proxy-error"]
unexpected = [r for r in creates + starts if not r.get("injected") and r.get("status") not in (201, 204)]
check("harness: the proxy had no fault", not errors, f"{len(errors)} {[e['error'] for e in errors[:3]]}")
check("harness: the views were read without error", view_errors == 0, f"{view_errors} errors")
info("requests", f"{len(creates)} create requests ({len(made)} made a container), {len(starts)} start requests, "
                 f"{len(pulls)} pulls of pinned digests")
info("requests Docker refused (not injected)",
     f"{len(unexpected)} {dict(collections.Counter((r['op'], r.get('status')) for r in unexpected))}")

# Every container there was is one the proxy saw being made, and inspected.
seen_by_docker = {}
for m in MACHINES:
    for e in read(f"docker-events-{m}.jsonl"):
        if e["e"] == "create" and app_of(e["alloc"]) in seeds:
            seen_by_docker[e["id"]] = (m, e)
made_ids = {r["cid"] for r in made}
check("every container created: Docker's create events are exactly the creates that were inspected",
      set(seen_by_docker) == made_ids and len(made_ids) == len(made),
      f"{len(seen_by_docker)} events, {len(made_ids)} inspected containers, {len(set(seen_by_docker) - made_ids)} "
      f"unseen by the proxy, {len(made_ids - set(seen_by_docker))} without an event")

unpinned = [r for r in made if (app_of(r["alloc"]), r["gen"]) not in pin]
check("every container created: its generation is one that was deployed", not unpinned, f"{len(unpinned)} are not")


def right_image(r):
    want = pin.get((app_of(r["alloc"]), r["gen"]))
    return want is not None and r["digest"] == want and r["config_image"] == r["image"]


bad_ref = [r for r in made if not right_image(r)]
bad_id = [r for r in made if r["image_id"] != config_of.get((app_of(r["alloc"]), r["gen"]))]
bad_label = [r for r in made if str(r["gen"]) != r["label_gen"]]
check("every container created: its image reference carries the digest pinned for its nca.generation",
      made and not bad_ref and not bad_label, f"{len(made) - len(bad_ref)} of {len(made)}; label mismatches {len(bad_label)}")
check("every container created: docker inspect's image is the image of that pinned digest",
      made and not bad_id, f"{len(made) - len(bad_id)} of {len(made)}")
by_gen = collections.Counter(r["gen"] for r in made)
info("containers created by generation", dict(sorted(by_gen.items())))

view_rows = [(r, judge_view(r["m"], r["alloc"], r["gen"], r["at"], r["t"])) for r in creates]
not_listed = [r for r, v in view_rows if not v[0]]
not_highest = [r for r, v in view_rows if v[0] and not v[1]]
check("current (view): every create was asked for while the machine's view listed that allocation as active",
      creates and not not_listed, f"{len(creates) - len(not_listed)} of {len(creates)} create requests; "
      f"{sum(1 for _, v in view_rows if v[2])} rest on the sampling window")
check("current (view): and no newer generation was listed active for the same instance", not not_highest,
      f"{len(not_highest)} creates of an older generation than one listed for the instance")
stale = [(r, r["t"] - superseded_at(app_of(r["alloc"]), r["gen"])) for r in creates
         if r["gen"] < newest_committed(app_of(r["alloc"]), r["t"])]
info("committed reading: creates after a newer generation was committed",
      f"{len(stale)} of {len(creates)} create requests"
      + (f"; {min(s[1] for s in stale):.3f} to {max(s[1] for s in stale):.3f} s after that commit, "
         f"{sum(1 for r, _ in stale if r.get('status') == 201)} made a container, "
         f"{sum(1 for r, _ in stale if r.get('injected'))} were injected failures" if stale else ""))

start_rows = [(r, judge_view(r["m"], r["alloc"], r["gen"], r["at"], r["t"])) for r in starts]
start_unlisted = [r for r, v in start_rows if not v[0]]
check("view re-read before a start attempt: every start was asked for while its allocation was listed active",
      starts and not start_unlisted, f"{len(starts) - len(start_unlisted)} of {len(starts)} start requests; "
      f"{sum(1 for _, v in start_rows if v[2])} rest on the sampling window")
stale_starts = [(r, r["t"] - superseded_at(app_of(r["alloc"]), r["gen"])) for r in starts
                if r["gen"] < newest_committed(app_of(r["alloc"]), r["t"])]
info("committed reading: starts after a newer generation was committed",
      f"{len(stale_starts)} of {len(starts)} start requests"
      + (f"; {min(s[1] for s in stale_starts):.3f} to {max(s[1] for s in stale_starts):.3f} s after that commit"
         if stale_starts else ""))

tagged = [r for r in attempts if r["op"] == "pull" and "/c013/" in r["image"] and "/directed-" not in r["image"]]
by_digest = [r for r in tagged if r["digest"].startswith("sha256:") and r["digest"] in pin_owner]
check("pulled by digest: every pull of a run's repository asked for a pinned digest, never a tag",
      tagged and len(by_digest) == len(tagged), f"{len(by_digest)} of {len(tagged)} pull requests")


def pull_listed(r):
    return any(s[0] == "active" and s[1] == r["digest"] for v in possible_views(r["m"], r["t"]) for s in v.values())


unlisted_pulls = [r for r in pulls if not pull_listed(r)]
check("view re-read before a pull: an active allocation of that digest was listed", not unlisted_pulls,
      f"{len(pulls) - len(unlisted_pulls)} of {len(pulls)}")

# -- attempts per allocation --------------------------------------------------------------------------

allocations = collections.defaultdict(list)
for r in creates + starts:
    allocations[(r["alloc"], r["gen"], r["at"])].append(r)
for r in pulls:
    for alloc, gen, at in r.get("waiting", []):
        allocations[(alloc, gen, at)].append(r)
for rows in allocations.values():
    rows.sort(key=lambda r: r["t"])
started = {k: rows for k, rows in allocations.items()
           if any(r["op"] == "start" and r.get("status") == 204 for r in rows)}


def failures_before_start(rows):
    n = 0
    for r in rows:
        if r.get("injected"):
            n += 1
        elif r["op"] == "start" and r.get("status") == 204:
            return n
    return None


counts = collections.Counter(failures_before_start(rows) for rows in started.values())
check("first start attempts fail twice: every allocation that started had failed exactly 2 attempts before",
      started and set(counts) == {2}, f"{len(started)} allocations started; failures before the start: {dict(counts)}")
info("how the two attempts failed (allocations that started)", dict(collections.Counter(
    "+".join(r["injected"] for r in rows if r.get("injected")) for rows in started.values())))

moves = [r["move"] for r in attempts if r.get("move")]
targets = [m["to"] for m in moves]
check("the tag moves between attempts: every injected failure moved the tag to a digest never pinned or used before",
      moves and len(set(targets)) == len(targets) and not set(targets) & set(pin_owner)
      and all(m["from"] != m["to"] for m in moves),
      f"{len(moves)} moves, {len(set(targets))} distinct new digests, {len(set(targets) & set(pin_owner))} equal to a pin")
two = [rows for rows in started.values() if sum(1 for r in rows if r.get("injected")) == 2]
between = sum(1 for rows in two
              if len({r["move"]["to"] for r in rows if r.get("injected")}) == 2)
check("the tag moves between attempts: each started allocation saw a move after attempt 1 and after attempt 2",
      two and between == len(started), f"{between} of {len(started)}")
image_used = {r["image_id"] for r in made}
info("images of moved tags that any container ran", len(image_used - set(config_of.values())))

never = {k: rows for k, rows in allocations.items() if k not in started}
superseded_retrying = {k: rows for k, rows in never.items() if any(r.get("injected") for r in rows)}
info("allocations that never started", f"{len(never)}; with a failed attempt behind them "
     f"{len(superseded_retrying)}, by generation {dict(sorted(collections.Counter(k[1] for k in superseded_retrying).items()))}")
raced = {k: rows for k, rows in superseded_retrying.items()
         if superseded_at(app_of(k[0]), k[1]) < float("inf")}
if os.environ.get("CON013_RACE") == "judged":
    check("the race the record names happened: a newer commit overtook allocations between their attempts",
          len(raced) > 0, f"{len(raced)} allocations")
else:
    info("start retries of an old generation that a newer commit overtook", len(raced))
later = [r["t"] - superseded_at(app_of(k[0]), k[1]) for k, rows in raced.items() for r in rows
         if r["op"] in ("create", "start") and r["t"] > superseded_at(app_of(k[0]), k[1])]
info("requests for an overtaken allocation after the newer commit", f"{len(later)}"
     + (f", {min(later):.3f} to {max(later):.3f} s after it" if later else ""))
kept_created = sum(1 for k, rows in raced.items() if any(r["op"] == "create" and r.get("status") == 201 for r in rows))
info("overtaken allocations that left a created, never started container", kept_created)
modes = collections.Counter((s, c["mode"], c["trigger"] is not None) for (a, s), c in conditions.items())
info("timing of c and d (tag, mode drawn, a failed attempt was seen)", dict(modes))

# -- placements, in the order the cluster committed them ------------------------------------------------

newest, late_placements, placements, started_events = {}, [], 0, []
for e in events:
    if e["app_id"] not in seeds:
        continue
    if e["type"] in ("app.created", "app.updated"):
        newest[e["app_id"]] = max(newest.get(e["app_id"], 0), e["data"]["generation"])
    elif e["type"] == "pod.scheduled":
        placements += 1
        if e["data"]["generation"] < newest.get(e["app_id"], 0):
            late_placements.append(e)
    elif e["type"] == "pod.started" and e["data"]["generation"] < newest.get(e["app_id"], 0):
        started_events.append(e)
check("no placement of a superseded generation committed after the superseding one",
      placements and not late_placements, f"{placements} pod.scheduled events, {len(late_placements)} late")
info("pod.started of an older generation committed after a newer one", len(started_events))

# -- the end of each sequence, and the listings -----------------------------------------------------------

final_ok, final_containers = 0, 0
for app, r in finals.items():
    last = len(tags_of[app])
    good = [c for c in r["containers"] if c[5] == str(last) and c[3].endswith("@" + pin.get((app, last), "?"))
            and c[2] == config_of.get((app, last)) and c[7] == "running"]
    final_containers += len(r["containers"])
    final_ok += len(good) == 6 == len(r["containers"]) and len(r["pods"]) == 6
check("end: 6 running containers of the last generation on its pinned digest, and no other",
      final_ok == expected_apps, f"{final_ok} of {expected_apps} apps; {final_containers} containers inspected")

listed = [c for s in samples for c in s["containers"] if app_of(c["alloc"]) in seeds]


def listed_ok(c):
    key = (app_of(c["alloc"]), int(c["gen"]))
    return key in pin and c["config_image"].endswith("@" + pin[key]) and c["image_id"] == config_of[key]


bad_listed = [c for c in listed if not listed_ok(c)]
check("docker inspect listings: every digest matches the nca.generation", listed and not bad_listed,
      f"{len(listed) - len(bad_listed)} of {len(listed)} containers seen; by generation "
      f"{dict(sorted(collections.Counter(c['gen'] for c in listed).items()))}; "
      f"{sum(c['n'] for c in listed)} inspect rows over {sum(s['sweeps'] for s in samples)} sweeps, longest interval "
      f"{max(s['longest_interval'] for s in samples)} s")
info("containers the listings saw", f"{len({c['cid'] for c in listed})} of {len(made_ids)} made")
info("machines that made containers", dict(sorted(collections.Counter(r["m"] for r in made).items())))
end = [r for r in driver if r.get("step") == "end"]
runtimes = collections.Counter(str(r.get("runtime")) for r in made if "runtime" in r)
if runtimes:
    info("runtime of the containers made", dict(runtimes))

# -- the directed rounds (live only): a start that fails after the view dropped its allocation --------

for r in [x for x in driver if x.get("step") == "directed"]:
    name = f"directed round {r['round']}"
    held = [a for a in attempts if a["op"] == "held" and a["alloc"].startswith(r["app"] + "/")]
    released = [a for a in attempts if a["op"] == "released" and a["alloc"].startswith(r["app"] + "/")]
    if len(held) != 1 or len(released) != 1 or not released[0]["view_dropped"]:
        check(f"{name}: the first start of generation 2 was held until the view dropped it", False,
              f"held {len(held)}, released {[x.get('view_dropped') for x in released]}; {r.get('error', '')}")
        continue
    key = (held[0]["alloc"], held[0]["gen"], held[0]["at"])
    after = [a for a in attempts if a["op"] in ("create", "start") and (a["alloc"], a["gen"], a["at"]) == key
             and a["t"] > released[0]["t"]]
    ran = sorted({e["id"] for m in MACHINES for e in read(f"docker-events-{m}.jsonl")
                  if e["e"] == "start" and e["alloc"] == key[0] and e["gen"] == str(key[1])
                  and e["at"] == str(key[2])})
    check(f"{name}: after its start failed, no container of the dropped allocation is created or started",
          not after and not ran,
          f"{key[0]} generation {key[1]}, held {released[0]['t'] - held[0]['t']:.2f} s on {held[0]['m']}; "
          f"after the failed answer: {[(a['op'], a.get('status'), a.get('runtime'), round(a['t'] - released[0]['t'], 3)) for a in after]}; "
          f"containers of it that Docker started: {len(ran)}")

info("API retries (no leader or broken connection)", len(end[0]["retries"]) if end else "unknown")

with open(os.path.join(OUT, "allocations.tsv"), "w") as f:
    f.write("alloc\tgeneration\tallocated_at\tstarted\tattempts\n")
    for k, rows in sorted(allocations.items()):
        base = rows[0]["t"]
        steps = " ".join(f"{r['op']}{'-FAIL' if r.get('injected') else ''}@{r['t'] - base:.2f}" for r in rows)
        f.write(f"{k[0]}\t{k[1]}\t{k[2]}\t{'yes' if k in started else 'no'}\t{steps}\n")
with open(os.path.join(OUT, "checks.txt"), "w") as f:
    f.write("\n".join(lines) + "\n")
with open(os.path.join(OUT, "summary.json"), "w") as f:
    json.dump({"failed": failed, "seeds": expected_apps, "creates": len(creates), "containers": len(made),
               "starts": len(starts), "pulls": len(pulls), "moves": len(moves), "allocations": len(allocations),
               "raced": len(raced)}, f, indent=1)
print("\n".join(lines))
print(f"{sum(1 for x in lines if x.startswith('ok'))} ok, {len(failed)} failed")
sys.exit(1 if failed else 0)
