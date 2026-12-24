# VSET-001 on the merged branch: two commands build a cluster

2026-12-24. Verdict: **PARTIAL_PASS**. Every sentence of the pass criteria was observed except the negative control,
which was **not run** (the round ended before its build could finish). Nothing failed.

- Product: `merge/fixes-into-125` at `57356e71`; the run built `e25f0c8a`, which adds one script under `docs/`.
- Run [51477951754](https://github.com/nabedra/container-apps/actions/runs/51477951754), GitHub runner (4 CPUs).
  Binary SHA-256 `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`.
- Check: the committed `helpers/VSET-001/final/`, unchanged, mode `check`.

| Sentence of the pass criteria | Observed |
|---|---|
| (1) `nca setup` with no option within 60 s; host name, address, port 7400; the key works from another machine | 1.6 s; `vset-first`, `172.31.161.11:7400`; key exit 0, a changed key exit 1 |
| (2) invite and join, then `scale=3` with a ready pod on each | both joins exit 0; 3 ready pods on 3 machines |
| (3) used token and missing `wg`: nonzero, cause named, nothing left | exit 1, "join token has no uses left"; exit 1, "the program wg is missing"; nothing differs |
| (4) uninstall and `setup`: active within 60 s, same ID, container kept | active after 0.6 s, ID unchanged, container ID and start time equal |
| (5) `setup --restore` on a clean machine lists the app | true |
| (6) `install` and `init` unknown, named nowhere | exit 2 on two machines; 0 in `--help` and in `strings` |
| Negative control: a `join` that does not install fails (2) | **not finished** when this was written: run 51484742592 |

## Rerun

```bash
for part in check control; do
  gh workflow run record.yml -f record=VSET-001 -f ref=evidence/r125-core1 \
    -f command="bash docs/testing/1.2.5/daemon/helpers/VSET-001/final/runner.sh $part \"\$RECORD_OUT\""
done
```
