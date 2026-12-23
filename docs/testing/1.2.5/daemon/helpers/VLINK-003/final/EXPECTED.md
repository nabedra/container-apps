# VLINK-003 on the commit that ships: what is expected, fixed before the run

Product: F, `release/1.2.5` at `982a4fc9`, the shipping build `~/nca127/rel/nca-125-6b8e39dc`
(SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`, `nca 1.2.5`).
Control: a build of `982a4fc9` with [../control.patch](../control.patch), made with `FAST=1`.

Everything in [../EXPECTED.md](../EXPECTED.md) holds unchanged: readings R1 to R7, the definitions,
the table of which scope may, part (3), part (4), the negative control, and every count. The
criterion is checked as the record words it.

## Texts read one way

The readings of [READINGS.md](../../../../READINGS.md) for this record hold:

| Sentence | Reading |
|---|---|
| (1) "the statuses are equal, except for the routes this record puts outside every link ... and streams" | A request with `follow` answers `400` through a link, whatever it answers direct |
| (2) "the cluster revision and the last event cursor are the same before and after" | An event a leader timer writes on its own (`machine.idle`) is not a change by the refused write. It is still reported as it was seen |

Nothing F changed in `docs/api/v3.md` touches the routes, the scopes or the audit log of this record
(the route table is the same as at `8a44782f`; `GET /v3/cluster/status` gained `voter_addresses`).

## What is different from the first check

| What | First check | Here | Why |
|---|---|---|---|
| Product and control build | `8a44782f` / `5b6b96b6` | `982a4fc9` | F |
| Control patch | the same file | the same file | It applies to F (one hunk 2 lines further down) |
| `run.sh` | `../run.sh` | `run.sh` here | It lies one directory deeper; it starts `wrapper.py`; it records the pods' CPU limit and throttling before the cluster is removed |
| `check.py` | `../check.py` | `../check.py`, not edited, started by `wrapper.py` | The one repeat below |

## The one repeat, fixed now

The first check saw the cursor move in one of 202 refused writes because its 60 s of stillness is
shorter than the 5 minutes after which the leader writes `machine.idle` of an idle worker. That is a
fault of the check, not of the product, and it can happen again. The check is run as committed. Only
when a measured refused write of phase 1, or a request of part (3), moved the marks **and every event
in its window is `machine.idle`** (and, in phase 1, the revision is the same), `wrapper.py` sends that
one request once more at once (the harness-fault exception of `TESTER.md`: the failed part, once).

- Both observations are written to the results and both are reported.
- The summary's lists keep the first one; its count of refused writes is then one higher per repeat.
- Any other event, or a moved revision in phase 1, is not repeated and is reported as it was seen.
- At most one repeat per request.
