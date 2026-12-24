# VSTART-001 on the commit that ships: what is expected, fixed before the run

Everything in [../EXPECTED.md](../EXPECTED.md) holds: the fixture, the repetition, the statistics and the
expectations, p95 at most 1.000 s included. This file holds only what the commit that ships changes.

| Part | Binary | Product commit |
|---|---|---|
| Under test | `~/nca127/rel/nca-125-6b8e39dc` | `release/1.2.5` at `982a4fc9` (the same product files as `6b8e39dc`), version 1.2.5 |
| Control | `~/nca127/rel/nca-main-e7db1b6f` | `main` at `e7db1b6f`, version 1.2.3, as the record names it |

SDK: the one of `982a4fc9`, for both parts.

## Changes to the committed check

1. 1.2.5 removed `nca install` and `nca init`. `final/cluster.sh` starts a binary that has `nca setup` with
   `nca setup --name ... --advertise ...` and lets `nca join` install the daemon on the other two. A binary
   without `nca setup` is started as before. The record says "the same script, unchanged" of the control:
   the script of this run is one script for both builds, and `measure.py` is byte for byte the committed one.
2. `final/run.sh` has two hooks, so that VFAST-001 takes its part (1) from the same 210 samples: it runs
   [part1.py](../../../../../1.2.5/daemon/helpers/VFAST-001/part1.py) in place of `measure.py` (which part1.py
   imports unchanged and extends with one observation of each machine before every repetition, beside the
   committed one and before the send), and it runs part (2) on the same cluster after it.
3. The 1.2.3 control loads `caddy:2.10.2`, the image that daemon runs (`CADDY_IMAGE`); the commit that
   ships loads `caddy:2.11.3`.

## Reading

"Nothing else running on the laptop": as [the reading of 1.2.4](../../../../README.md), nothing of this run:
no compiler and no other cluster of this run. Containers of others are recorded with their CPU use.
