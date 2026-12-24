# VLINK-005 on the merged branch: a broken link comes back by itself

2026-12-24. Verdict: **PASS**. All five scenarios once on one cluster, the control once on another, nothing rerun.

- Product: `merge/fixes-into-125` at `57356e71`; the run built `e25f0c8a`, which adds one script under `docs/`.
- Run [51471004844](https://github.com/nabedra/container-apps/actions/runs/51471004844), one GitHub runner (Ubuntu
  26.04.1, 4 CPUs). Binary SHA-256 `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`, control
  `3d1e8c7993ed48f0ee2a4df21129bfb4508269613a09b5e0ec002aa2e8ea64b7`.
- Check: the committed `helpers/VLINK-005/final/` scripts, unchanged. Unlike before, check and control ran side by side
  on the one runner, the control under the prefix `nca-c5` and its own subnets, with its build at low priority.

| Sentence of the pass criteria | Observed |
|---|---|
| 3 controllers, 2 workers behind the firewall, a `GET /v3/apps` waiting, app asked 10 times a second | as set up by the check |
| (1) `kill -9` of the calling daemon: next answer at most 15 s | 2.6 s |
| (2) that machine loses its network: at most 15 s | 3.9 s; `m3` took over |
| (3) website stopped 10 min: at most 35 s after it is back; pauses 1 to 31 s | 6.8 s; 28 refused attempts, pauses 1.0 to 25.0 s |
| (4) `500` then `401`, 2 min each: at most 35 s after normal; each reason named | 15.6 s; `link list` gave `answered 500 Internal Server Error` and `refused this cluster's key (401)` |
| (5) three controllers restarted at once: at most 60 s | 4.3 s after the last started |
| same link ID and scope after each | `link_3c9105553f70`, `admin`, connected after all five |
| no request to the app failed | 0 of 11805 |

**Negative control** (`control.patch`, scenario 3): no answer after the website returned; 10 attempts and no more; the
link still `failing` with `connection refused`. (3) failed, as it must.

One informational line failed in the control's `runner.txt` (both halves fetched the old commit at once, a git lock).
It is part of no sentence.

## Rerun

```bash
gh workflow run record.yml -f record=VLINK-005 -f ref=evidence/r125-core1 -f command='H=docs/testing/1.2.5/daemon/helpers/VLINK-005/final
mkdir -p "$RECORD_OUT/check" "$RECORD_OUT/control"
bash $H/runner.sh check "$RECORD_OUT/check" >"$RECORD_OUT/check-console.log" 2>&1 & a=$!
FIX_PREFIX=nca-c5 FIX_SUBNET=172.31.186 FIX_OUT=172.31.196 nice -n 10 bash $H/runner.sh control "$RECORD_OUT/control" >"$RECORD_OUT/control-console.log" 2>&1 & b=$!
rc=0; wait $a || rc=1; wait $b || echo control exit non-zero; exit $rc'
```
