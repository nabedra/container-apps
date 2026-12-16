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

# Second attempt (product 468cc045, fixed before the run; each change and its reason)

Lifetime starts, read from the Raft log and never from the metering rows (docs/api/v3.md, "A volume is charged ..."):
- local slot: the committed `allocate` that binds the slot to its machine (unchanged; `slot_volume_created`);
- volume of a handler (persistent `hper/per`, shared `shr/sh`): the committed `answer_volume_request` (type done) of its
  `volume.create`; end = the committed answer of its `volume.delete`;
- shared volume without a size: the entry that records the FIRST measurement (a `record_usage` command whose report has a
  meter of kind `volume` for the volume id), found in the log and confirmed with the sampled `usage_volume_bytes` row.

Changes of the judgement (E-numbers as above; nothing is loosened):
- E3 is judged per slot: the machine that holds slot 1 (and the one that holds slot 0) must show, alone, at least `need`
  consecutive states in the scale-1 window and no wrong one. The first attempt pooled the machines, so a mutant that stops
  charging slot 1 still passed. Strictly stronger than before.
- E4 also covers the volumes of a handler (`hper/per`, `shr/sh`): no row written after the commit of the delete answer.
- E6 and the E1/E2/E3/E7/E8 families run only when the run has that app (`meta.mode` is `shared` for the 30 s run).
- E10 (shared volume, run at a settle of 30 s): `E10` = charged from the first-measurement entry to the delete answer at
  the product's measured bytes; bound = bytes in MiB times the run's settle period (30 s of its size). `E10lag` = the time
  from the create answer to the first-measurement entry, judged against one settle period of the run and against
  5 minutes, both reported. `E10c` = observed against bytes x (delete answer - create answer) with the same bounds
  (settle of the run, and 5 minutes of its size). `E10b` = the stopped window, as before.
- E11 (persistent volume of a handler, 5 s settle): observed against 128 MiB x (delete answer - create answer), within
  25 ms of its size (128 x 25 MiB-ms); `E11b` = every consecutive pair of states in the stopped window grows by
  128 MiB x time within the same bound.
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
    mode = meta.get("mode", "persistent")

    def handler_vols(app):
        """The volume(s) a handler made for `app`: id -> row, and the commit time of the first applied-looking answer
        of each operation, read from the log (`answer_volume_request` of type done), by the request ids the sampler saw."""
        v2 = {}
        for s in samples:
            for r in s.get("v2", []):
                if r[1] == app:
                    v2[r[0]] = r
        reqs = {}
        for s in samples:
            for rid_, v, op, cur in s.get("ops", []):
                if v in v2:
                    reqs[rid_] = (v, op)
        ans = {}
        for e in log:
            for op in e["ops"]:
                if op["type"] == "answer_volume_request" and op.get("request_id") in reqs:
                    a = op.get("answer") or {}
                    if a.get("type") == "done":
                        v, o = reqs[op["request_id"]]
                        ans.setdefault((v, o), []).append(e["at"])
        return v2, reqs, ans

    def merged_series(rid):
        """one series over the machines of a resource: (sample t, total, newest updated_at) when it changed"""
        pts = []
        for s in samples:
            tot, u, any_ = 0, 0, False
            for day, r_, mach, labels, mib_ms, upd in s["usage"]:
                if r_ == rid:
                    tot += mib_ms
                    u = max(u, upd)
                    any_ = True
            if any_ and (not pts or pts[-1][1:] != (tot, u)):
                pts.append((s["t"], tot, u))
        return pts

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

    def pairs_by_machine(rid, w_lo, w_hi):
        """per machine: (good, bad, skipped) consecutive committed states of that machine's row inside the window"""
        out = {}
        for (r, m), pts in series.items():
            if r != rid:
                continue
            size = SIZES[rid]
            bad, good, skipped = [], 0, 0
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
            out[m] = (good, bad, skipped)
        return out

    def pairs(rid, w_lo, w_hi):
        per = pairs_by_machine(rid, w_lo, w_hi)
        return (sum(g for g, _, _ in per.values()), [b for _, bs, _ in per.values() for b in bs],
                sum(s for _, _, s in per.values()))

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
        per = pairs_by_machine("c321/data", redeploy_t, rmvol_t)
        need = max(3, (rmvol_t - redeploy_t) // settle // 2)
        for sl in sorted(volumes["c321/data"], key=lambda s: s["instance"]):
            g, b, sk = per.get(sl["machine"], (0, [], 0))
            # slot 1 is above the count in this window and has no pod: its machine's row must grow on its own
            res(f"E3[{sl['instance']} on machine {sl['machine']}]", not b and g >= need,
                f"scale-1 window {rmvol_t - redeploy_t} ms, row of machine {sl['machine']} (slots there: "
                f"{[s['instance'] for s in volumes['c321/data'] if s['machine'] == sl['machine']]}): {g} consecutive states ok, "
                f"{len(b)} not (needs at least {need}); skipped {sk}; bad {b[:4]}")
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
    # the volumes of a handler: charged until the commit of the answer to volume.delete, nothing after it
    for app_, rid_ in (("hper", "hper/per"), ("shr", "shr/sh")):
        hv_v2, hv_reqs, hv_ans = handler_vols(app_)
        for vid_ in hv_v2:
            t_del = (hv_ans.get((vid_, "delete")) or [None])[0]
            if t_del is None:
                bad.append((rid_, vid_, "no delete answer"))
                continue
            last_del = max(last_del, t_del)
            later = [pt for (r, m), pts in series.items() if r == rid_ for pt in pts if pt[2] > t_del]
            if later:
                bad.append((rid_, vid_, f"row written after the delete answer {t_del}: {later[:2]}"))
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
    if mode == "persistent":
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

    # ---- E10 the shared volume without a size (live, `--shared` run at a settle of 30 s): fixed before the run
    # Start = the commit of the entry that records the FIRST measurement (docs/api/v3.md: "a shared volume without a size
    # is charged its measured bytes from the entry that records the first measurement"); end = the commit of the answer to
    # volume.delete. Expected = sum over the measurements (piecewise) of measured MiB x time to the next measurement entry.
    # Bound of E10 and E10c[settle]: MiB x the run's settle period; E10c[5min]: MiB x 300000 ms. Both lag judgements are
    # reported (E10lag[settle], E10lag[5min]).
    FIVE_MIN = 300_000
    v2s, reqs_s, ans_s = handler_vols("shr")
    if v2s:
        vid = sorted(v2s)[0]
        t_c = (ans_s.get((vid, "create")) or [None])[0]
        t_d = (ans_s.get((vid, "delete")) or [None])[0]
        h = raw.get("handler", [])
        du = next((x["du_sb"] for x in h if x.get("before_done") and x.get("op") in ("creating", "attaching") and x.get("du_sb")), None)
        du_end = next((x["du_sb"] for x in h if x.get("before_done") and x.get("op") == "delete" and x.get("du_sb")), None)
        bytes_rows = [(s["t"], b[1], b[2]) for s in samples for b in s.get("bytes", []) if b[0] == vid]  # (seen at, bytes, measured_ms)
        prod_bytes = sorted({b for (_, b, _) in bytes_rows})
        meas = [(e["at"], e["idx"], m[1], m[2], m[3]) for e in log for m in (e.get("meas") or []) if m[0] == vid]
        # the entry that recorded the first measurement the cluster applied: the first entry whose meter carries the
        # measurement time that the sampled `usage_volume_bytes` row first held (the row stores `settled_ms`)
        t_first, seen_gap = None, None
        if bytes_rows:
            cand = [x for x in meas if x[3] == bytes_rows[0][2]]
            if cand:
                t_first = cand[0][0]
                seen_gap = bytes_rows[0][0] - t_first
        rows_total = sum(tot for (r, m), (_, tot, u) in final.items() if r == "shr/sh")
        rows_u = max((u for (r, m), (_, tot, u) in final.items() if r == "shr/sh"), default=None)
        if None in (t_c, t_d, t_first) or seen_gap is None or not -50 <= seen_gap <= 3000:
            res("E10", False, f"cannot place the lifetime: create answer {t_c}, delete answer {t_d}, first measurement entry {t_first} "
                f"(sampled {seen_gap} ms after it; needs 0 to 3000), answers {ans_s}, measurements {meas[:3]}")
        else:
            # piecewise: one segment per distinct measurement time, in commit order, to the next one (or the delete answer)
            segs, last_ms = [], None
            for at, idx, nbytes, settled, mach in sorted(meas):
                if at >= t_d or settled == last_ms:
                    continue
                segs.append((at, nbytes))
                last_ms = settled
            exp = 0.0
            for i, (at, nbytes) in enumerate(segs):
                nxt = segs[i + 1][0] if i + 1 < len(segs) else t_d
                exp += (nbytes / (1 << 20)) * (nxt - at)
            first_mib = segs[0][1] / (1 << 20)
            mib = max(b for _, b in segs) / (1 << 20)
            bound = mib * settle
            diff_ms = (rows_total - exp) / mib
            res("E10", abs(rows_total - exp) <= bound,
                f"shared volume {vid}: first measurement entry {t_first} ({first_mib:.4f} MiB; {len(segs)} measurement values over the life), delete answer {t_d} "
                f"= {t_d - t_first} ms; expected {exp:.0f} MiB-ms, observed {rows_total}, difference {rows_total - exp:.0f} = {diff_ms:.0f} ms of its size "
                f"(bound {settle} ms = one settle period of this run); product measured bytes {prod_bytes}; handler du -sb before create {du}, before delete {du_end}; "
                f"last row write {rows_u} (delete answer {t_d})")
            lag = t_first - t_c
            res("E10lag[settle]", lag <= settle, f"create answer {t_c} to first measurement entry {t_first}: {lag} ms = {lag / 1000:.1f} s against one settle period of this run {settle / 1000:.0f} s")
            res("E10lag[5min]", lag <= FIVE_MIN, f"the same lag, {lag / 1000:.1f} s, against 5 minutes (300 s)")
            exp_c = exp + first_mib * lag
            res("E10c[settle]", abs(rows_total - exp_c) <= mib * settle,
                f"charge against the first measured bytes x (delete answer {t_d} - create answer {t_c}) = {t_d - t_c} ms: expected {exp_c:.0f}, observed {rows_total}, "
                f"difference {rows_total - exp_c:.0f} = {(rows_total - exp_c) / mib:.0f} ms of its size (bound {settle} ms)")
            res("E10c[5min]", abs(rows_total - exp_c) <= mib * FIVE_MIN,
                f"the same difference, {(rows_total - exp_c) / mib:.0f} ms of its size, against 5 minutes of its size (300000 ms)")
            # the stopped window: constant bytes, so the growth between two committed states is bytes * time
            stop_a, stop_b = phase_t("stop shr"), phase_t("start shr")
            if stop_a and stop_b and prod_bytes:
                pts = merged_series("shr/sh")
                bad, good = [], 0
                pbytes = prod_bytes[-1] / (1 << 20)
                for p, q in zip(pts, pts[1:]):
                    if p[2] >= stop_a and q[2] <= stop_b and q[2] > p[2]:
                        want = pbytes * (q[2] - p[2])
                        if abs((q[1] - p[1]) - want) > pbytes * BOUND_MS:
                            bad.append((p[2], q[2], q[1] - p[1], want))
                        else:
                            good += 1
                need = max(3, (stop_b - stop_a) // settle // 2)
                res("E10b", not bad and good >= need,
                    f"shared volume while its app is stopped ({stop_b - stop_a} ms = {(stop_b - stop_a) / settle:.1f} settle periods): {good} consecutive states grew by "
                    f"bytes*time within {BOUND_MS} ms of its size, {len(bad)} did not (needs at least {need}): {bad[:3]}")
    elif mode == "shared":
        res("E10", False, "no volume of app shr in the samples")

    # ---- E11 the persistent volume a handler makes (live, 5 s settle): charged from the commit of the answer to its
    # volume.create until the commit of the answer to its volume.delete, 128 MiB x time within 25 ms of its size
    if any("hper" in n for n in phases):
        v2h, reqs_h, ans_h = handler_vols("hper")
        if not v2h:
            res("E11", False, "no volume of app hper in the samples")
        else:
            vid = sorted(v2h)[0]
            t_c = (ans_h.get((vid, "create")) or [None])[0]
            t_d = (ans_h.get((vid, "delete")) or [None])[0]
            pts = merged_series("hper/per")
            obs = pts[-1][1] if pts else 0
            if None in (t_c, t_d):
                res("E11", False, f"cannot place the lifetime: create answer {t_c}, delete answer {t_d}, answers {ans_h}")
            else:
                size_mib = 128
                exp = size_mib * (t_d - t_c)
                res("E11", abs(obs - exp) <= size_mib * BOUND_MS,
                    f"hper/per {vid} ({v2h[vid][4]}): create answer {t_c}, delete answer {t_d} = {t_d - t_c} ms; expected {size_mib} MiB x time = {exp} MiB-ms, "
                    f"observed {obs}, difference {obs - exp} = {(obs - exp) / size_mib:.1f} ms of its size (bound {BOUND_MS} ms); last row write {pts[-1][2] if pts else None}; "
                    f"states of the volume seen {sorted({s_[5] for s in samples for s_ in s.get('v2', []) if s_[0] == vid})}")
                stop_a, stop_b = phase_t("stop hper"), phase_t("start hper")
                if stop_a and stop_b:
                    bad, good = [], 0
                    for p, q in zip(pts, pts[1:]):
                        if p[2] >= stop_a and q[2] <= stop_b and q[2] > p[2]:
                            want = size_mib * (q[2] - p[2])
                            if abs((q[1] - p[1]) - want) > size_mib * BOUND_MS:
                                bad.append((p[2], q[2], q[1] - p[1], want))
                            else:
                                good += 1
                    need = max(3, (stop_b - stop_a) // settle // 2)
                    res("E11b", not bad and good >= need,
                        f"hper/per while its app is stopped ({stop_b - stop_a} ms): {good} consecutive states grew by 128 MiB x time within {BOUND_MS} ms of its size, "
                        f"{len(bad)} did not (needs at least {need}): {bad[:3]}")

    summary["checks"] = {i: dict(ok=ok, text=t) for i, ok, t in results}
    with open(os.path.join(path, "summary.json"), "w") as f:
        json.dump(summary, f, indent=1, sort_keys=True, default=str)
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
