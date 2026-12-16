#!/usr/bin/env python3
"""COR-321 judgement of one collected run (in-process or live), written before the first run.

Usage: analyze.py RAW_DIR      (RAW_DIR/raw.jsonl; writes RAW_DIR/summary.json and prints the table)
Exit status 0 when every check passes, 1 when one fails.

# What counts (fixed before the run)

Reading of the specification (record COR-321: "from the volume's creation until it is deleted";
plans/1.1.0/cluster/usage.md: "Charged while the volume exists, including while the app is stopped";
plans/1.2.0/networking-and-storage.md: "Keep local disk charged until actual deletion"; docs/api/v2.md
section 11.5: "A slot not placed yet needs no room now"):

- A local volume exists, per slot, from the commit of the log entry that PLACES the slot
  (`allocate`: the entry that makes the volume's `volume_home` and `local_disk` rows). Before it
  there is no disk and no machine to hold one. Primary creation moment `t_c(slot)` = the leader-stamped
  `at` of that entry. A slot that is only declared (never placed) has no volume and costs nothing.
- It is deleted, per slot, when the machine's confirmation of the cleanup commits (`local_disk_deleted`
  entry: the row `volume_home` goes). Primary deletion moment `t_d(slot)` = the `at` of that entry.
  Until then the data is on the disk ("until actual deletion").
- Reported for the other readings, not judged: creation = commit of the declaration (the deploy
  entry); deletion = commit of the removal (`local_disk.removed_at`, a log index, mapped to its `at`);
  creation = first metering pass after the placement (what the code does, for diagnosis).

Time is the leader-stamped `at` of the log entries (the clock `apply` uses), never the time of a call.

Expected disk of a slot: size_MiB * (t_d - t_c) MiB-ms, in the row of the machine that holds the slot
(rows are per machine). Bound: 25 ms per slot (size_MiB * 25 per slot of the machine).

Checks, each a sentence of the record:
- E1 total from creation to deletion, per machine row and in all, within 25 ms per slot (c321/data,
  the two slots; also pend/data and short/data).
- E2 the stopped hours are charged: between two consecutive committed states of the row (the row's
  `updated_at_ms` is the `at` of the entry that wrote it), the growth equals rate * the difference
  of those times, for every pair inside the stopped window (apps.stop to the redeploy).
- E3 the same for the pairs in the scale-1 window (slot 1 above the count keeps its volume).
- E4 no charging after deletion: no row is written after the slot's t_d, the total of the row is the
  same in every later sample, and the watch after the last deletion saw at least 3 `record_usage`
  entries and at least 3 settle periods.
- E5 ephemeral volumes are not charged as disk: no volume row for `*/scratch`, no volume row for
  `eph/*`, and no disk in the rows of any other kind.
- E6 labels: every row of c321/data carries the app's labels {"team": "cor321", "tier": "c321"}.
- E7 a pending pod's volume: pend/data is charged continuously (as E2) from the moment its pod is
  pending (no allocation) until it is removed.
- E8 a volume that lives less than one settle period is charged for its time (short/data: E1, and
  it lived less than one settle period with no `record_usage` entry inside its life; if a pass fell
  inside, the case is reported as not the intended one).
- E9 informational: a slot never placed (unplaced/data) has no row.
"""
import json
import os
import sys
from collections import defaultdict

BOUND_MS = 25
SIZES = {"c321/data": 10240, "pend/data": 1024, "short/data": 512, "short2/data": 512, "short3/data": 512, "short4/data": 512, "unplaced/data": 1024}  # MiB
# removed at once (short, short4), after 0.6 settle periods (short2) or 0.3 (short3); the last three only in the live runs
SHORT = ("short/data", "short2/data", "short3/data", "short4/data")
LABELS = {"team": "cor321", "tier": "c321"}


def load(path):
    out = defaultdict(list)
    with open(os.path.join(path, "raw.jsonl")) as f:
        for line in f:
            line = line.strip()
            if line:
                o = json.loads(line)
                out[o["kind"]].append(o["data"])
    return out


def inst_key(x):
    if isinstance(x, str):
        return x
    if isinstance(x, dict):
        return "/".join(str(x[k]) for k in ("app", "pod", "ordinal") if k in x)
    return json.dumps(x, sort_keys=True)


def main(path):
    raw = load(path)
    meta = raw["meta"][0]
    settle = meta["settle_ms"]
    hour = meta["hour_ms"]
    samples = raw["sample"]
    log = raw["log"]
    phases = {p["name"]: p for p in raw["phase"]}
    by_idx = {e["idx"]: e for e in log}
    results = []  # (id, ok, text)

    def res(i, ok, text):
        results.append((i, bool(ok), text))
        print(f"{i} {'PASS' if ok else 'FAIL'}  {text}")

    # slots: (app, volume, instance) -> machine; volume ids of local_disk rows
    slot_machine = {}
    disk_row = {}  # (app, name, instance) -> dict(volume_id, machine, removed_at)
    for s in samples:
        for inst, scope, vol, mach in s["home"]:
            slot_machine.setdefault((scope, vol, inst), mach)
        for vid, inst, app, name, mach, removed_at, deleting in s["disk"]:
            d = disk_row.setdefault((app, name, inst), {})
            d.update(volume_id=vid, machine=mach)
            if removed_at is not None:
                d["removed_at"] = removed_at
    first_alloc = {}
    deleted_at = {}
    for e in log:  # an entry may hold several commands (a batch): `ops`
        for op in e["ops"]:
            if op["type"] == "allocate":
                first_alloc.setdefault(inst_key(op.get("instance")), e["at"])
            elif op["type"] == "local_disk_deleted":
                # the machine reports the cleanup again until it sees the row gone: the first entry applies
                deleted_at.setdefault(op.get("volume_id"), e["at"])
    record_usage = [e["at"] for e in log if e["type"] == "record_usage"]

    # per volume: slots with t_c, t_d, machine
    volumes = defaultdict(list)
    for (app, vol, inst), mach in sorted(slot_machine.items()):
        d = disk_row.get((app, vol, inst), {})
        t_c = first_alloc.get(inst)
        t_d = deleted_at.get(d.get("volume_id"))
        rm_idx = d.get("removed_at")
        t_rm = by_idx[rm_idx]["at"] if rm_idx in by_idx else None
        volumes[f"{app}/{vol}"].append(
            dict(instance=inst, machine=mach, t_c=t_c, t_d=t_d, t_rm=t_rm, volume_id=d.get("volume_id")))

    # series of the usage rows per (resource, machine): points (sample t, total, u)
    series = defaultdict(list)
    labels_seen = defaultdict(set)
    for s in samples:
        agg = {}
        for day, rid, mach, labels, mib_ms, upd in s["usage"]:
            labels_seen[rid].add(labels)
            tot, u = agg.get((rid, mach), (0, 0))
            agg[(rid, mach)] = (tot + mib_ms, max(u, upd))
        for k, (tot, u) in agg.items():
            pts = series[k]
            if not pts or pts[-1][1:] != (tot, u):
                pts.append((s["t"], tot, u))
    final = {k: pts[-1] for k, pts in series.items()}

    summary = {"settle_ms": settle, "hour_ms": hour, "volumes": {}, "checks": {}}

    # ---- E1, per volume, with the other readings reported
    def expected(rid, slots, tc="t_c", td="t_d"):
        size = SIZES[rid]
        per = defaultdict(int)
        for sl in slots:
            if sl[tc] is None or sl[td] is None:
                return None
            per[sl["machine"]] += size * (sl[td] - sl[tc])
        return dict(per)

    def declared_at(app, upto_t):
        cands = [e["at"] for e in log if e["type"] == "deploy_resources" and e["at"] <= upto_t]
        return cands[-1] if cands else None

    first_pass = {}
    for rid, slots in volumes.items():
        size = SIZES[rid]
        app = rid.split("/")[0]
        exp = expected(rid, slots)
        obs = {m: final[(rid, m)][1] for (r, m) in final if r == rid}
        # alternatives
        alt_rm = expected(rid, slots, td="t_rm")
        dep_phase = next((p for n, p in phases.items() if n.startswith("deploy") and app in n.split()), None)
        alt_decl = None
        if dep_phase:
            decl = declared_at(app, dep_phase["t"])
            if decl:
                alt_decl = expected(rid, [dict(sl, t_c=decl) for sl in slots])
        # what the code does: charge from the first pass after the placement (first row write)
        code = {}
        for sl in slots:
            pts = series.get((rid, sl["machine"]), [])
            first_u = None
            # first record_usage entry after t_c that held the slot
            ru = [t for t in record_usage if sl["t_c"] is not None and t > sl["t_c"]]
            first_u = ru[0] if ru else None
            first_pass[(rid, sl["instance"])] = first_u
            if first_u is not None and sl["t_d"] is not None:
                code[sl["machine"]] = code.get(sl["machine"], 0) + size * max(0, sl["t_d"] - first_u)
        tol = {m: size * BOUND_MS * sum(1 for sl in slots if sl["machine"] == m) for m in {s["machine"] for s in slots}}
        ok = exp is not None
        diffs = {}
        if ok:
            for m in exp:
                o = obs.get(m, 0)
                diffs[m] = o - exp[m]
                if abs(o - exp[m]) > tol[m]:
                    ok = False
            total_exp = sum(exp.values())
            total_obs = sum(obs.get(m, 0) for m in exp)
            lag_ms = {m: -diffs[m] / (size * sum(1 for sl in slots if sl["machine"] == m)) for m in exp}
        summary["volumes"][rid] = dict(
            slots=slots, expected=exp, observed=obs, diff=diffs, tolerance=tol,
            alt_removal_commit=alt_rm, alt_declaration_commit=alt_decl, from_first_pass=code,
            lag_ms_per_slot=(lag_ms if exp else None))
        if rid in ("c321/data", "pend/data") + SHORT:
            if exp is None:
                res(f"E1[{rid}]", False, f"no placement or deletion entry found for every slot: {slots}")
            else:
                res(f"E1[{rid}]", ok,
                    f"slots {[(s['instance'], s['machine'], s['t_c'], s['t_d']) for s in slots]}; "
                    f"expected {exp} MiB-ms, observed {obs}, difference {diffs} (bound {tol}); "
                    f"mean missing time per slot {lag_ms} ms; other readings: deletion=removal commit {alt_rm}, "
                    f"creation=declaration commit {alt_decl}, creation=first pass {code} "
                    f"(observed minus first-pass reading: { {m: obs.get(m, 0) - code.get(m, 0) for m in code} })")

    # ---- E2 / E3 / E7 continuity
    def alive_n(rid, m, lo, hi):
        n = 0
        for sl in volumes[rid]:
            if sl["machine"] == m and sl["t_c"] is not None and sl["t_d"] is not None and sl["t_c"] <= lo and hi <= sl["t_d"]:
                n += 1
        return n

    def pairs(rid, w_lo, w_hi):
        bad, good, skipped = [], 0, 0
        for (r, m), pts in series.items():
            if r != rid:
                continue
            size = SIZES[rid]
            for p, q in zip(pts, pts[1:]):
                if q[2] <= p[2] or p[2] < w_lo or q[2] > w_hi:
                    continue
                n = alive_n(rid, m, p[2], q[2])
                if n == 0:
                    skipped += 1
                    continue
                want = size * n * (q[2] - p[2])
                got = q[1] - p[1]
                if abs(got - want) > size * BOUND_MS * n:
                    bad.append(dict(machine=m, u_from=p[2], u_to=q[2], got=got, want=want))
                else:
                    good += 1
        return good, bad, skipped

    def phase_t(name):
        return phases[name]["t"] if name in phases else None

    stop_t, redeploy_t, rmvol_t = phase_t("stop c321"), phase_t("redeploy c321 scale 1"), phase_t("redeploy c321 without data")
    if stop_t and redeploy_t:
        good, bad, sk = pairs("c321/data", stop_t, redeploy_t)
        need = max(3, (redeploy_t - stop_t) // settle // 2)
        res("E2", not bad and good >= need,
            f"stopped window {redeploy_t - stop_t} ms ({(redeploy_t - stop_t) / settle:.1f} settle periods): {good} consecutive committed states "
            f"grew by rate*time within {BOUND_MS} ms per slot, {len(bad)} did not (needs at least {need}); skipped {sk}; "
            f"bad {bad[:4]}")
    if redeploy_t and rmvol_t:
        good, bad, sk = pairs("c321/data", redeploy_t, rmvol_t)
        need = max(3, (rmvol_t - redeploy_t) // settle // 2)
        res("E3", not bad and good >= need,
            f"scale-1 window {rmvol_t - redeploy_t} ms: {good} consecutive states ok, {len(bad)} not (needs at least {need}); skipped {sk}; bad {bad[:4]}")
    pend_lo, pend_hi = phase_t("start pend"), phase_t("remove pend")
    if pend_lo and pend_hi:
        good, bad, sk = pairs("pend/data", pend_lo, pend_hi)
        pend_pods = next((p for p in raw["pods"] if p["tag"] == "pend pending"), None)
        res("E7", not bad and good >= 3,
            f"pend window {pend_hi - pend_lo} ms: {good} consecutive states ok, {len(bad)} not; skipped {sk}; "
            f"pods of pend after start: {pend_pods['apps'].get('pend') if pend_pods else None}; bad {bad[:4]}")

    # ---- E4 no charging after deletion
    bad, notes = [], []
    last_del = 0
    for rid in ("c321/data", "pend/data") + SHORT:
        for sl in volumes.get(rid, []):
            if sl["t_d"] is None:
                bad.append((rid, sl["instance"], "never deleted"))
                continue
            last_del = max(last_del, sl["t_d"])
            pts = series.get((rid, sl["machine"]), [])
            later = [pt for pt in pts if pt[2] > sl["t_d"]]
            if later:
                bad.append((rid, sl["instance"], f"row written after deletion: {later[:2]}"))
    end_t = phases["end of watch"]["t"] if "end of watch" in phases else None
    passes_after = len([t for t in record_usage if t > last_del])
    watch_ms = (end_t - last_del) if end_t else 0
    res("E4", not bad and passes_after >= 3 and watch_ms >= 3 * settle,
        f"last deletion at {last_del}; watch {watch_ms} ms = {watch_ms / settle:.1f} settle periods, {passes_after} record_usage entries after it; "
        f"rows written after a deletion: {bad}")

    # ---- E5 ephemeral
    resources = {r for (r, m) in series}
    eph_rows = sorted(r for r in resources if r.endswith("/scratch") or r.startswith("eph/"))
    app_disk = max((s["app_disk"][0][0] for s in samples if s["app_disk"]), default=0)
    res("E5", not eph_rows and app_disk == 0,
        f"volume rows seen: {sorted(resources)}; rows for ephemeral volumes {eph_rows}; max disk in rows of other kinds {app_disk}")

    # ---- E6 labels
    want = json.dumps(LABELS, sort_keys=True)
    seen = {json.dumps(json.loads(l), sort_keys=True) for l in labels_seen.get("c321/data", set())}
    res("E6", seen == {want}, f"label sets seen on c321/data rows {sorted(seen)}; the app's {want}")
    api = [a for a in raw.get("usage_api", []) if a["group_by"] == "kind,volume,label:team,label:tier"]
    summary["usage_api_labels"] = api[0]["response"] if api else None

    # ---- E8 a volume that lives less than one settle period
    for rid in SHORT:
        for sl in volumes.get(rid, []):
            inside = [t for t in record_usage if sl["t_c"] is not None and sl["t_d"] is not None and sl["t_c"] < t < sl["t_d"]]
            life = None if sl["t_d"] is None or sl["t_c"] is None else sl["t_d"] - sl["t_c"]
            e1 = next((r for r in results if r[0] == f"E1[{rid}]"), None)
            res(f"E8[{rid}]",
                e1 is not None and e1[1] and life is not None and life < settle and not inside,
                f"{rid} lived {life} ms (settle {settle} ms), record_usage entries inside its life: {len(inside)}; "
                f"charged exactly for its time (E1): {e1[1] if e1 else None}; observed rows {summary['volumes'][rid]['observed']}, "
                f"time charged {({m: round(v / SIZES[rid]) for m, v in summary['volumes'][rid]['observed'].items()})} ms")

    # ---- E9 informational
    un = [r for r in resources if r.startswith("unplaced/")]
    res("E9", not un, f"never-placed slot unplaced/data: rows {un}; homes {sorted(k for k in slot_machine if k[0] == 'unplaced')}")

    # ---- the settle period actually in force
    if len(record_usage) > 3:
        gaps = sorted(b - a for a, b in zip(record_usage, record_usage[1:]))
        summary["record_usage_gap_ms"] = dict(n=len(gaps), median=gaps[len(gaps) // 2], p10=gaps[len(gaps) // 10], p90=gaps[9 * len(gaps) // 10])
        print(f"INFO settle {settle} ms configured; record_usage entries {len(record_usage)}, gaps median {gaps[len(gaps) // 2]} ms")

    # ---- E10 the shared volume without a size (live only): fixed before the run
    # Exists from the commit of the handler's answer to volume.create (the volume becomes available), until the commit of the
    # answer to volume.delete (its row goes). Expected disk = bytes held * time; bytes = what `du -sb` gave the handler
    # before it answered create. Bound: the settle granularity, bytes_MiB * settle_ms (record: "within the settle granularity
    # (5 minutes of its size)"). Reported: the product's own measured bytes, and the other readings.
    v2 = [r for s in samples for r in s.get("v2", []) if r[1] == "shr"]
    if v2:
        vid = v2[0][0]
        reqs = {}
        for s in samples:
            for rid, v, op, cur in s.get("ops", []):
                if v == vid:
                    reqs[rid] = op
        answers = {}
        for e in log:
            for op in e["ops"]:
                if op["type"] == "answer_volume_request" and op.get("request_id") in reqs:
                    answers.setdefault((reqs[op["request_id"]]), e["at"])
        h = raw.get("handler", [])
        du = next((x["du_sb"] for x in h if x.get("before_done") and x.get("op") in ("creating", "attaching") and x.get("du_sb")), None)
        du_end = next((x["du_sb"] for x in h if x.get("before_done") and x.get("op") == "delete" and x.get("du_sb")), None)
        prod_bytes = sorted({b[1] for s in samples for b in s.get("bytes", []) if b[0] == vid})
        t_c, t_d = answers.get("create"), answers.get("delete")
        rows_total = sum(tot for (r, m), (_, tot, u) in ((k, v) for k, v in final.items()) if r == "shr/sh")
        rows_u = max((u for (r, m), (_, tot, u) in ((k, v) for k, v in final.items()) if r == "shr/sh"), default=None)
        if None in (t_c, t_d, du):
            res("E10", False, f"missing: create answer {t_c}, delete answer {t_d}, du {du}; answers {answers}; requests {reqs}")
        else:
            mib = du / (1 << 20)
            exp = mib * (t_d - t_c)
            bound = mib * settle
            decl = declared_at("shr", phases["deploy c321 eph pend unplaced shr"]["t"]) if "deploy c321 eph pend unplaced shr" in phases else None
            rm = phases.get("redeploy shr without its volume", {}).get("t")
            rm_at = declared_at("shr", rm) if rm else None
            first_meas = min((s["t"] for s in samples if any(b[0] == vid for b in s.get("bytes", []))), default=None)
            res("E10", abs(rows_total - exp) <= bound,
                f"shared volume {vid}: created (answer committed) {t_c}, deleted (answer committed) {t_d} = {t_d - t_c} ms; held {du} bytes "
                f"({mib:.3f} MiB; end {du_end}); expected {exp:.0f} MiB-ms, observed {rows_total}, difference {rows_total - exp:.0f} = "
                f"{(rows_total - exp) / mib:.0f} ms of its size (bound {settle} ms); product measured bytes {prod_bytes}; last row write {rows_u}; "
                f"other readings: creation=declaration commit {decl}: expected {mib * (t_d - decl):.0f}" if decl else
                f"shared volume {vid}: expected {exp:.0f}, observed {rows_total}")
            # the stopped window: constant bytes, so the growth between two committed states is bytes * time
            stop_a, stop_b = phase_t("stop shr"), phase_t("start shr")
            if stop_a and stop_b and prod_bytes:
                pts = [(t, tot, u) for (r, m), p in series.items() if r == "shr/sh" for (t, tot, u) in p]
                pts.sort(key=lambda x: x[2])
                bad, good = [], 0
                pbytes = prod_bytes[-1] / (1 << 20)
                for p, q in zip(pts, pts[1:]):
                    if p[2] >= stop_a and q[2] <= stop_b and q[2] > p[2]:
                        want = pbytes * (q[2] - p[2])
                        if abs((q[1] - p[1]) - want) > pbytes * BOUND_MS:
                            bad.append((p[2], q[2], q[1] - p[1], want))
                        else:
                            good += 1
                res("E10b", not bad and good >= 3,
                    f"shared volume while its app is stopped ({stop_b - stop_a} ms): {good} consecutive states grew by bytes*time, {len(bad)} did not: {bad[:3]}")

    summary["checks"] = {i: dict(ok=ok, text=t) for i, ok, t in results}
    with open(os.path.join(path, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, sort_keys=True, default=str)
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
