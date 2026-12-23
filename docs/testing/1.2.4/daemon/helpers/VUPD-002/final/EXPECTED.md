# VUPD-002 on the commit that ships: what differs, fixed before the first run

Record: `docs/testing/1.2.4/daemon/rubrics/self_update.csv`, VUPD-002, as it stands. Product under test: F,
`release/1.2.5` at `982a4fc9`. Every expectation, bound, count, definition and reading of
[../EXPECTED.md](../EXPECTED.md) holds unchanged. Only the following differs, and none of it loosens anything.

## What differs

| Item | Earlier run | This run | Why |
|---|---|---|---|
| Part 1 binary | `rel/nca-12af2d56` | `rel/nca-125-6b8e39dc`, SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` | The shipping build of F |
| Versions A, B, C | 1.2.4, 1.2.5, 1.2.6 | 1.2.5, 1.2.6, 1.2.7 | F is 1.2.5. E1 to E10 are read with each version one higher |
| A60, B60, C60, A60-noperiodic | Shipping profile | Built on the laptop from F with `FAST=1` (thin LTO, 16 codegen units) | The orchestrator's instruction for this round. The bounds they are held to are 10 minutes and 10 s; no speed is measured. Part 1 runs the shipping binary |
| Fixture | `helpers/shared` | `helpers/shared/final`: `nca setup` and `nca join` in place of `install`, `init` and `join`; pod address, CPU cap and throttling in `observe.sh` | 1.2.5 has no `install` or `init` |
| Scripts | `helpers/VUPD-002` | This directory: paths, the two binaries, `FIX_REF`, versions. `main.sh`, `part1.sh`, `outage.sh`, `control.sh` differ only in a source comment | As above |
| Patches | | `../interval60.patch` and `../noperiodic60.patch` themselves; both apply to F (`git apply --check`) | |

`daemon/src/update/cluster.rs`, `mod.rs`, `source.rs` and `release.rs` are unchanged from `12af2d56` to F.

## Texts

No sentence of the record is in conflict with F that I found before the run. The one reading of the earlier
run holds: A, B and C of part 2 all carry the 60 s constant, because a B that checks once a day could not
install C within 10 minutes. "The release B of VUPD-001" is the fixture's `B.patch` of this round plus that
constant.

## Load

`marks.jsonl` holds the 1-minute load beside every step. A sampler outside the committed scripts also writes
the load and the number of clusters on the laptop every 15 s for the whole session (`load.jsonl` in the
assets). It takes no part in any expectation. No app is deployed, so there is no pod CPU cap or throttling
to record.
