#!/usr/bin/env python3
"""RES-202: judge one run's files against expectations.md. Usage: analyze.py OUT_DIR. Exit 1 when a check fails."""

import gzip
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

OUT = Path(sys.argv[1])
META = json.loads((OUT / "meta.json").read_text())
APP = "res202"
STOPS = {"kill", "stop", "die", "destroy", "oom"}
FAILED = []


def lines(name):
    with gzip.open(OUT / name, "rt") as f:
        for line in f:
            yield json.loads(line)


def check(cluster, ident, ok, text):
    print(f"{'PASS' if ok else 'FAIL'} {cluster} {ident} {text}")
    if not ok:
        FAILED.append(f"{cluster}:{ident}")


def expand_api():
    """(cluster, kind) -> [(sent, received, value)] with `same` rows filled in. Kind: status or pods."""
    streams, last, errors = {}, {}, []
    for row in lines("api.jsonl.gz"):
        if row["k"] == "err":
            errors.append(row)
            continue
        if row["k"] in ("res", "beat"):
            continue
        kind = "pods" if row["k"] == "p" else "status"
        key = (row["c"], kind)
        value = last[key] if row.get("same") else (row["k"], row["v"])
        last[key] = value
        streams.setdefault(key, []).append((row["s"], row["r"], value[0], value[1]))
    return streams, errors


def expand_docker():
    samples, last, events, errors, loads = {}, {}, [], [], []
    for row in lines("docker.jsonl.gz"):
        if row["k"] == "s":
            if not row.get("same"):
                last[row["m"]] = row["c"]
            samples.setdefault(row["m"], []).append((row["at"], last[row["m"]]))
        elif row["k"] == "e":
            events.append(row)
        elif row["k"] == "sample_error":
            errors.append(row)
        elif row["k"] == "load":
            loads.append((row["at"], float(row["load"][0])))
    return samples, events, errors, loads


def gaps(times):
    d = [b - a for a, b in zip(times, times[1:])]
    if not d:
        return "no samples"
    ordered = sorted(d)
    return (f"{len(times)} samples, period median {statistics.median(d) * 1000:.0f} ms, p99 {ordered[int(len(d) * 0.99)] * 1000:.0f} ms, "
            f"longest {ordered[-1] * 1000:.0f} ms, {sum(1 for x in d if x > 0.5)} over 500 ms")


def first(bad):
    return f"; first: {json.dumps(bad[0], default=str)[:400]}" if bad else ""


def event_time(e):
    value = e.get("timestamp")
    if isinstance(value, (int, float)):
        return value / 1000
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def main():
    api, api_errors = expand_api()
    samples, docker_events, docker_errors, loads = expand_docker()
    control = not META["join_asked"]
    for name, meta in META["clusters"].items():
        n = META["pods"][name]
        machines = sorted(meta["containers_v1"])
        everyone = machines + ([meta["join"]["machine"]] if "join" in meta else [])
        status, pods = api[(name, "status")], api[(name, "pods")]
        sent, returned = meta["v2_sent"], meta["v2_returned"]
        join = meta.get("join")
        end = join["started"] if join else pods[-1][0]
        old = {p["id"]: p for p in meta["pods_v1"]}
        old_generation = max(p["generation"] for p in old.values())
        containers = {m: [c["id"] for c in meta["containers_v1"][m]] for m in machines}
        old_ids = {c for ids in containers.values() for c in ids}
        in_status = [x for x in status if returned <= x[0] < end]
        in_pods = [x for x in pods if returned <= x[0] < end]
        print(f"--- cluster {name}: {n}-pod app on {len(machines)} machine(s); period {end - returned:.1f} s "
              f"from the return of the v2 deploy (it took {returned - sent:.3f} s)")

        free = {m: meta["resources_filled"][m]["available_cpu"] for m in machines}
        after = {m: meta["resources_v1"][m]["available_cpu"] for m in machines}
        where = sorted(p["machine"] for p in old.values())
        check(name, "S1", all(v == 1.0 for v in free.values()) and all(v == 0 for v in after.values()) and where == machines
              and all(p["ready"] for p in old.values()) and len(old) == n and all(len(containers[m]) == 1 for m in machines),
              f"available CPU before v1 {free}, with v1 ready {after}; v1 pods on {where}; containers {containers}")
        check(name, "S2", control or end - returned >= 720, f"period {end - returned:.1f} s")

        bad = []
        for s, _, _, rows in in_pods:
            listed = {r[0]: r for r in rows}
            wrong = [i for i, p in old.items() if i not in listed or listed[i][3] is not True or listed[i][5] != p["machine"]]
            if wrong:
                bad.append({"t": round(s - returned, 2), "old pods not ready in place": wrong, "rows": rows})
        check(name, "P1", not bad and len(in_pods) > 0, f"{len(in_pods)} apps.pods samples, {len(bad)} without the {n} old pods "
              f"ready on their machines{first(bad)}")

        bad, total = [], 0
        for m in machines:
            for at, rows in samples[m]:
                if not returned <= at < end:
                    continue
                total += 1
                mine = [r for r in rows if r[1].split("/")[0] == APP]
                if [r[0] for r in mine if r[3] == "running"] != containers[m] or [r[0] for r in mine] != containers[m]:
                    bad.append({"t": round(at - returned, 2), "machine": m, "baseline": containers[m], "seen": mine})
        bad.sort(key=lambda x: x["t"])
        check(name, "P2", not bad and total > 0, f"{total} container samples of {machines}, {len(bad)} where the running "
              f"containers are not the baseline ids{first(bad)}")

        pending = [round(s - returned, 2) for s, _, _, v in in_status if v[2] is None or v[2][4] != 1]
        unplaced_bad = []
        for s, _, _, rows in in_pods:
            waiting = [r for r in rows if r[5] is None]
            if len(waiting) != 1 or waiting[0][2] <= old_generation:
                unplaced_bad.append({"t": round(s - returned, 2), "waiting": waiting})
        messages = sorted({r[6] for _, _, _, rows in in_pods for r in rows if r[5] is None and r[6]})
        check(name, "P3", not pending and not unplaced_bad and len(in_status) > 0,
              f"{len(in_status)} status samples, {len(pending)} with pending_pods != 1; {len(in_pods)} apps.pods samples, "
              f"{len(unplaced_bad)} without exactly one unplaced new pod{first(unplaced_bad)}; its messages {messages}")

        stops = [e for e in docker_events if e["m"] in machines and e["id"] in old_ids and e["action"] in STOPS
                 and sent <= e["at"] < end]
        stops.sort(key=lambda e: e["at"])
        cluster_events = [e for e in meta["events"] if e["type"] in ("pod.draining", "pod.stopped", "pod.failed")
                          and e.get("data", {}).get("pod_id") in old and sent <= event_time(e) < end]
        check(name, "P4", not stops and not cluster_events,
              f"{len(stops)} Docker stop events on old containers{first([{'t': round(e['at'] - returned, 2), 'm': e['m'], 'action': e['action'], 'id': e['id']} for e in stops])}; "
              f"{len(cluster_events)} pod.draining/stopped/failed events naming an old pod"
              f"{first([{'t': round(event_time(e) - returned, 2), 'type': e['type'], 'pod': e['data']['pod_id']} for e in cluster_events])}")

        states = {}
        for _, _, kind, v in in_status:
            state = v[0] if kind == "d" else f"(app) {v[2][0]}"
            states[state] = states.get(state, 0) + 1
        failed_any = [round(s - returned, 2) for s, _, _, v in status if v[0] == "failed" or (v[2] and v[2][0] == "failed")]
        app_states = {}
        for _, _, _, v in in_status:
            if v[2]:
                app_states[v[2][0]] = app_states.get(v[2][0], 0) + 1
        check(name, "P5", set(states) == {"pending"} and not failed_any,
              f"deployment state over the period {states}, app state {app_states}; `failed` in {len(failed_any)} samples of the whole run")

        placed = [{"t": round(s - returned, 2), "pod": r} for s, _, _, rows in in_pods for r in rows
                  if r[2] > old_generation and r[5] is not None]
        created = [e for e in docker_events if e["m"] in machines and e["action"] == "create" and e["alloc"].split("/")[0] == APP
                   and sent <= e["at"] < end]
        check(name, "P6", not placed and not created,
              f"{len(placed)} sightings of a placed new pod{first(placed)}; {len(created)} app containers created")

        if join:
            t = join["started"]
            ready_status = next((r for s, r, k, v in status if s >= t and k == "d" and v[0] == "ready"), None)

            def complete(rows):
                new = [r for r in rows if r[2] > old_generation]
                return len(rows) == n and len(new) == n and all(r[3] for r in new)

            done_pods = next((r for s, r, _, rows in pods if s >= t and complete(rows)), None)
            last_ok = status[-1][3][0] == "ready" and complete(pods[-1][3])
            held = None if done_pods is None else pods[-1][0] - done_pods
            new_on = sorted(r[5] for r in pods[-1][3])
            a = None if ready_status is None else ready_status - t
            b = None if done_pods is None else done_pods - t
            check(name, "J1", a is not None and b is not None and a <= 60 and b <= 60 and last_ok and held >= 20,
                  f"from the start of nca join: command returned {join['returned'] - t:.2f} s, machine seen active "
                  f"{join['active_seen'] - t:.2f} s, deployment `ready` {a if a is None else round(a, 2)} s, {n} ready v2 pods and "
                  f"no old pod {b if b is None else round(b, 2)} s; still so {held if held is None else round(held, 1)} s later: {last_ok}; "
                  f"v2 pods then on {new_on}")
            order = []
            for e in sorted(docker_events, key=lambda e: e["at"]):
                if e["m"] in everyone and e["at"] >= t and e["alloc"].split("/")[0] == APP and e["action"] in ("start", "die"):
                    order.append(f"{e['at'] - t:.1f}s {e['m']} {e['action']} g{e['gen']}")
            print(f"     {name} containers after the join: {', '.join(order)}")

        counts = [sum(1 for r in rows if r[3]) for s, _, _, rows in pods if s >= returned]
        status_ready = [v[2][2] for s, _, _, v in status if s >= returned and v[2]]
        merged = []
        for m in everyone:
            merged += [(at, m, sum(1 for r in rows if r[1].split("/")[0] == APP and r[3] == "running"))
                       for at, rows in samples[m]]
        merged.sort()
        running, current, low = [], {}, None
        for at, m, count in merged:
            current[m] = count
            if at >= returned and len(current) == len(everyone):
                total = sum(current.values())
                running.append(total)
        check(name, "J2", bool(counts) and min(counts) >= n and min(status_ready) >= n and min(running) >= n,
              f"from the return of the v2 deploy to the end: ready pods in apps.pods min {min(counts)} max {max(counts)} "
              f"({len(counts)} samples); AppStatus.ready_pods min {min(status_ready)} ({len(status_ready)}); running app containers "
              f"over all its machines min {min(running)} max {max(running)} ({len(running)} instants)")

        print(f"     {name} status sampling: {gaps([s for s, *_ in status])}")
        print(f"     {name} apps.pods sampling: {gaps([s for s, *_ in pods])}")
        for m in machines:
            print(f"     {name} {m} container sampling: {gaps([at for at, _ in samples[m]])}")

    kinds = {}
    for e in api_errors:
        key = (e["c"], e["of"], e["error"][:80])
        kinds[key] = kinds.get(key, 0) + 1
    beats = [row["r"] - row["s"] for row in lines("api.jsonl.gz") if row["k"] == "beat"]
    print(f"the sampling process woke more than 200 ms late {len(beats)} times, longest {max(beats, default=0) * 1000:.0f} ms")
    print(f"api sample errors: {len(api_errors)} {[[*k, v] for k, v in kinds.items()]}")
    print(f"container sample errors: {len(docker_errors)}{first(docker_errors)}")
    print(f"one-off calls sent again (503 no leader): {len(META['retries'])} {META['retries'][:5]}")
    if loads:
        print(f"1-minute load over the sampled time: min {min(v for _, v in loads)}, max {max(v for _, v in loads)}")
    leaders = {}
    for row in lines("api.jsonl.gz"):
        if row["k"] == "res":
            leader = [m for m, x in row["v"].items() if x[3] == "leader"]
            if not leaders.get(row["c"]) or leaders[row["c"]][-1][1] != leader:
                leaders.setdefault(row["c"], []).append((round(row["s"]), leader))
    print(f"leader as seen every 10 s (unix time of each change): {leaders}")
    print(f"SUMMARY: {len(FAILED)} failed checks {FAILED}")
    sys.exit(1 if FAILED else 0)


main()
