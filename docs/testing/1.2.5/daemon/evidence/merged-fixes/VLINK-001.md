# VLINK-001 on the merged branch: one command sets up the first machine and links the cluster

2026-12-24. Verdict: **PASS**. The whole check once and the control once, nothing rerun.

- Product: `merge/fixes-into-125` at `57356e71`; the run built `e25f0c8a`, which adds one script under `docs/`.
- Run [51471015132](https://github.com/nabedra/container-apps/actions/runs/51471015132), GitHub runner (Ubuntu 26.04.1,
  4 CPUs, Azure firmware). Binary SHA-256 `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`, control
  `ed93aad2c268fddb7f085bcd1fcfa8c3db547f194d4ebee0a932b230eb0ed56e`.
- Check: the committed `helpers/VLINK-001/final/`, unchanged. The check ran beside the VZERO-001 check; the control
  ran after both.

| Sentence of the pass criteria | Observed |
|---|---|
| (1) stopped website, wrong certificate, refused token, no `wg`: nonzero, cause named, nothing left | exit 1 in about 0.1 s each; the cause in each message; no unit, data or container left. `docker diff` showed only the fixture's own `where-wg` file |
| (2) `nca setup <token>`: links, prints the key once, names website and scope | exit 0 in 1.65 s; `connected`; one key, which works and fails with one character changed |
| (3) two joins, a deploy through the link | 3 machines active and voters, 3 pods ready |
| (4) no port opened by the link, nothing from outside, out only to the platform | listening sockets equal to the cluster without a link; 29 samples unchanged over 960 s; 0 accepted of 4098 outside connection attempts; connections from inside only to the platform's two hosts |
| (5) token and code of no use afterwards; no secret in output, log or event | `401` for the code with another key; 14 secrets searched in 100 files, no hit |
| (6) a second link | both links answer; machines, pods and containers unchanged |
| (7) an interrupted setup, run again, finishes | exit 0, same cluster, linked |
| control fails (4) | the build opens `0.0.0.0:7401`; the comparison and the probe from outside saw it |

The git lock: the two halves of the job fetched the old commit at once, so two informational lines of the check's
`runner.txt` are wrong ("files that differ: 0"; 71 files outside `docs/` differ from `982a4fc9`). Part of no sentence.

## Rerun

```bash
gh workflow run record.yml -f record=VLINK-001 -f ref=evidence/r125-core1 \
  -f command='bash docs/testing/1.2.5/daemon/helpers/VLINK-001/final/runner.sh check "$RECORD_OUT"'   # or: control
```
