#!/usr/bin/env python3
"""COR-209 judge of the name checks (sentence (4) of the record), on the raw data of ``run.py``.

    judge.py RAW.json [--shift-dns SECONDS]

Expectations, fixed before the first run (they are also the text of the note):

* Truth. ``apps.pods("api")`` is polled every 0.1 s (the polls hold the time before the request, ``t0``,
  and after it, ``t1``). ``T_nr`` is ``t0`` of the first poll, after the toggle, that reads the victim pod
  ``ready: false`` (the strict reading: the earliest moment that reading can have happened). ``T_r`` is ``t0``
  of the first poll, after the toggle back, that reads it ``ready: true``. Lags with ``t1`` are reported too.
* Sources. ``ns`` and ``gw`` (raw A query to the pod's nameserver and to the daemon's resolver on the bridge
  gateway, every 0.1 s), ``gh`` and ``ga`` (``getent hosts`` and ``getent ahosts``, every 0.2 s), all started
  inside the ``web`` pod before the toggle and stopped after the recovery. A source is *full* when every one of
  its baseline samples carries exactly the three addresses of the ready pods of ``api``. ``ns`` and ``gw``
  must be full, and at least one of ``gh`` and ``ga``. Every full source is judged below.
* Baseline: from ``baseline_start`` to the toggle, every sample of a full source is exactly the 3 addresses
  (a timeout or an empty answer counts as a violation); at least 100 samples for ``ns`` and ``gw``.
* Drop: ``t_drop`` is ``t1`` of the first sample, sent after the toggle, whose addresses are exactly the 2 of
  the pods other than the victim. Pass: ``t_drop - T_nr <= 5.000 s``; and from ``t_drop`` to the toggle back,
  every sample is those 2 addresses (0 violations); and no sample between the toggle and ``t_drop`` has
  an address set other than the 3 or the 2.
* Recovery: ``t_back`` is ``t1`` of the first sample, sent after the toggle back, with exactly the 3
  addresses. Pass: ``t_back - T_r <= 5.000 s`` (the record's sentence "follows readiness changes within 5 s"),
  and every later sample until the end is the 3 addresses.
* Names: for ``<pod-id>.api.internal`` and ``<pod-id>.internal`` of every pod, ``main.api.internal`` (the pod
  name of 1.1), the pod hostnames and the slot names, the raw A and AAAA answers and getent carry no address,
  except the slot names ``<n>.api.internal`` of 1.2 (documented in release-1.2.md and sdk/python/README.md),
  which are reported and judged on their own: each is the address of the ready pod of that slot. The same
  query for ``api.internal`` in the same run carries the 3 addresses (control of the prober).

``--shift-dns S`` adds S seconds to the times of every DNS sample before judging: a check mutation that
stands for a resolver S seconds late. The judge must then fail the 5 s bounds (exit 1).
"""
import json
import statistics
import sys

BOUND = 5.0


def load(path):
    if path.endswith(".gz"):
        import gzip
        return json.load(gzip.open(path, "rt"))
    return json.load(open(path))


def first_poll(polls, victim, ready, after):
    for t0, t1, rows in polls:
        if t0 < after:
            continue
        for pid, rdy, _state in rows:
            if pid == victim and rdy == ready:
                return t0, t1
    return None, None


def sets_of(sample):
    return tuple(sample["a"])


def judge_dns(raw, shift=0.0):
    checks = []

    def check(cid, ok, detail, required=True):
        checks.append({"id": cid, "ok": bool(ok), "required": required, "detail": detail})

    m = raw["marks"]
    victim = raw["victim"]["id"]
    all3 = tuple(sorted(raw["addresses_ready"]))
    two = tuple(sorted(set(all3) - {raw["victim"]["address"]}))
    polls = raw["polls"]
    samples = [dict(s, t0=s["t0"] + shift, t1=s["t1"] + shift) for s in raw["samples"] if s["s"] in ("ns", "gw", "gh", "ga")]
    by = {k: sorted((s for s in samples if s["s"] == k), key=lambda s: s["t1"]) for k in ("ns", "gw", "gh", "ga")}
    t_fail0, t_ok0 = m["toggle_fail_before"], m["toggle_ok_before"]
    base0 = m["baseline_start"]
    end = m["probe_stopped"]

    t_nr, t_nr1 = first_poll(polls, victim, False, t_fail0)
    t_r, t_r1 = first_poll(polls, victim, True, t_ok0)
    check("T.victim_read_not_ready", t_nr is not None, {"T_nr": t_nr, "T_nr_after": t_nr1, "after_toggle_s": None if t_nr is None else round(t_nr - t_fail0, 3)})
    check("T.victim_read_ready_again", t_r is not None, {"T_r": t_r, "T_r_after": t_r1, "after_toggle_s": None if t_r is None else round(t_r - t_ok0, 3)})
    ivs = [b[0] - a[0] for a, b in zip(polls, polls[1:])]
    check("T.polling_every_200ms_or_faster", ivs and max(ivs) <= 0.2 + 1e-9 or (ivs and statistics.median(ivs) <= 0.2),
          {"polls": len(polls), "median_interval_s": round(statistics.median(ivs), 4) if ivs else None,
           "p99_interval_s": round(sorted(ivs)[int(len(ivs) * 0.99)], 4) if ivs else None, "max_interval_s": round(max(ivs), 4) if ivs else None,
           "polls_over_200ms": sum(1 for v in ivs if v > 0.2)}, required=False)
    for k, ss in by.items():
        gaps = [b["t0"] - a["t0"] for a, b in zip(ss, ss[1:])]
        check(f"T.sampling_{k}", len(ss) > 0, {"samples": len(ss), "median_gap_s": round(statistics.median(gaps), 3) if gaps else None,
                                                  "max_gap_s": round(max(gaps), 3) if gaps else None}, required=False)

    # baseline
    full = {}
    for k, ss in by.items():
        win = [s for s in ss if s["t0"] >= base0 and s["t1"] <= t_fail0]
        bad = [s for s in win if sets_of(s) != all3]
        full[k] = len(win) > 0 and not bad
        check(f"F1.baseline_{k}", full[k] if k in ("ns", "gw") else True,
              {"samples": len(win), "not_exactly_3": len(bad), "example": (bad[0]["a"], bad[0]["rc"], bad[0].get("err")) if bad else None,
               "ttl_min": min([s["ttl"] for s in win if s.get("ttl") is not None], default=None), "full": full[k]},
              required=k in ("ns", "gw"))
        if k in ("ns", "gw"):
            check(f"F1.baseline_{k}_at_least_100_samples", len(win) >= 100, {"samples": len(win)})
    check("F1.getent_gives_the_3", full["gh"] or full["ga"], {"hosts_full": full["gh"], "ahosts_full": full["ga"]})

    # drop and recovery
    judged = [k for k in by if full[k]]
    for k in judged:
        ss = by[k]
        after = [s for s in ss if s["t0"] >= t_fail0]
        drop = next((s for s in after if sets_of(s) == two), None)
        if drop is None:
            check(f"F2.drop_{k}", False, {"t_drop": None, "note": "no sample with exactly the 2 addresses after the toggle",
                                          "last_sets": [list(sets_of(s)) for s in after[-3:]]})
            check(f"F3.recovery_{k}", False, {"note": "nothing dropped, so nothing recovered"})
            continue
        t_drop = drop["t1"]
        between = [s for s in after if s["t1"] < t_drop and sets_of(s) not in (all3, two)]
        held = [s for s in ss if s["t1"] >= t_drop and s["t0"] <= t_ok0]
        flaps = [s for s in held if sets_of(s) != two]
        lag = None if t_nr is None else t_drop - t_nr
        lag1 = None if t_nr1 is None else t_drop - t_nr1
        check(f"F2.drop_{k}", lag is not None and lag <= BOUND and not flaps and not between,
              {"t_drop_minus_T_nr_s": None if lag is None else round(lag, 3), "t_drop_minus_T_nr_after_s": None if lag1 is None else round(lag1, 3),
               "bound_s": BOUND, "t_drop_after_toggle_s": round(t_drop - t_fail0, 3), "samples_kept_the_2": len(held), "violations_after_drop": len(flaps),
               "odd_before_drop": len(between), "first_flap": (flaps[0]["a"], flaps[0]["rc"], flaps[0].get("err")) if flaps else None})
        back = next((s for s in ss if s["t0"] >= t_ok0 and sets_of(s) == all3), None)
        if back is None:
            check(f"F3.recovery_{k}", False, {"note": "no sample with exactly the 3 addresses after the toggle back"})
            continue
        t_back = back["t1"]
        later = [s for s in ss if s["t0"] >= t_back and s["t1"] <= end]
        badl = [s for s in later if sets_of(s) != all3]
        blag = None if t_r is None else t_back - t_r
        blag1 = None if t_r1 is None else t_back - t_r1
        check(f"F3.recovery_{k}", blag is not None and blag <= BOUND and not badl,
              {"t_back_minus_T_r_s": None if blag is None else round(blag, 3), "t_back_minus_T_r_after_s": None if blag1 is None else round(blag1, 3),
               "bound_s": BOUND, "t_back_after_toggle_s": round(t_back - t_ok0, 3), "later_samples": len(later), "not_exactly_3": len(badl)})
    return checks


def judge_names(raw):
    checks = []

    def check(cid, ok, detail, required=True):
        checks.append({"id": cid, "ok": bool(ok), "required": required, "detail": detail})

    all3 = sorted(raw["addresses_ready"])
    slot_addr = raw["slot_address"]
    for phase in ("names_baseline", "names_after"):
        data = raw.get(phase)
        if not data:
            check(f"F4.{phase}", False, {"note": "missing"})
            continue
        rows = data["names"]
        ctl = rows["api.internal"]
        check(f"F4.{phase}.control_api_internal_answers_3",
              ctl["ns_A"]["a"] == all3 and ctl["gw_A"]["a"] == all3 and (ctl["getent_ahosts"]["a"] == all3 or ctl["getent_hosts"]["a"] == all3),
              {"ns": ctl["ns_A"]["a"], "gw": ctl["gw_A"]["a"], "hosts": ctl["getent_hosts"]["a"], "ahosts": ctl["getent_ahosts"]["a"], "expected": all3})
        bad, shown = [], {}
        for name, row in rows.items():
            if name == "api.internal" or name in data.get("slot_names", []):
                continue
            found = {k: v["a"] for k, v in row.items() if v["a"]}
            shown[name] = {k: ({"rc": v["rc"], "err": v.get("err")} if k.startswith(("ns_", "gw_")) else {"rc": v["rc"]}) for k, v in row.items()}
            if found:
                bad.append((name, found))
        check(f"F4.{phase}.no_address_for_pod_names", not bad,
              {"names_asked": len(shown), "names_with_an_address": [[n, f] for n, f in bad],
               "rcodes_of_first_name": shown[next(iter(shown))] if shown else None})
        for name in data.get("slot_names", []):
            row = rows[name]
            slot = int(name.split(".")[0])
            want = [slot_addr[str(slot)]]
            ok = row["ns_A"]["a"] == want and row["gw_A"]["a"] == want
            check(f"F5.{phase}.slot_name_{name}", ok, {"ns": row["ns_A"]["a"], "gw": row["gw_A"]["a"], "expected": want, "hosts": row["getent_hosts"]["a"]}, required=False)
    return checks


def main():
    raw = load(sys.argv[1])
    shift = float(sys.argv[sys.argv.index("--shift-dns") + 1]) if "--shift-dns" in sys.argv else 0.0
    checks = judge_dns(raw, shift) + judge_names(raw)
    for c in checks:
        print(("PASS " if c["ok"] else "FAIL ") + ("" if c["required"] else "(info) ") + c["id"], json.dumps(c["detail"], default=str))
    failed = [c["id"] for c in checks if c["required"] and not c["ok"]]
    print(f"{sum(1 for c in checks if c['ok'])} of {len(checks)} true; required failed: {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
