# EDGE-018 Zero pods and back, on the commit that ships

`release/1.2.5` at `982a4fc9` (F). Run once on 2026-12-23 on a GitHub runner:
https://github.com/nabedra/container-apps/actions/runs/51311156938 (Ubuntu 26.04.1, kernel 7.0.0-1024-azure,
4 CPUs, Docker 29.4.2, Python 3.14.4). The run built commit `169ca3a1`, which differs from F in `docs/` only
(0 other files). Binary `nca 1.2.5 (admin API v3)`, 38,835,608 bytes, SHA-256
`93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` (the shipping binary), the same on all
four machines. Scripts and expectations: `docs/testing/1.2.5/daemon/helpers/EDGE-018/final/`
(`EXPECTED.md` committed before the run). Raw results: `assets/EDGE-018/final/`.

The job shows `failure`: the committed check recorded `analyze exit 1` for the product run (29 of 30).

## Two texts that cannot both hold: the DNS answer at zero pods

| Text | Says |
|---|---|
| The record | "`<app-id>.internal` returns no address record"; "DNS returns no address record" |
| The committed `analyze.py`, check "zero: DNS from the calling pod returns no address..." | no address **and** `nslookup` exits nonzero (`rc != 0`), for `db`, `0.db` and `1.db` |

On F, `db.internal` asked by the pod of the connected app answers success with no address (exit 0, A and
AAAA); the earlier run saw `NXDOMAIN`. It is what `docs/api/v3.md` says ("with no address while there is
none") and `daemon/src/net/dns.rs:352` does. So the committed check's one failure is its `rc != 0`.
**Reading checked: the record's** (`record_reading.py`, fixed before the run): 6 of 6 lookups were answered
and held no address. `analyze.py` was not changed. The orchestrator decides.

## What differs from the earlier check

`run.sh`, `collect.py` and `analyze.py` ran unchanged. The cluster: the 1.2.5 fixture with `nca setup` and
`nca join` instead of `nca install` and `nca init`, same shape and order (controllers m1, m2, m4, worker m3,
ingress m1 and m2, 2 CPUs and 3 GiB each); a GitHub runner instead of the laptop; `FORWARD` on `DROP` on all
four machines. Added beside the check, judging none of its 30: `record_reading.py`, a lookup from a machine's
own network, the time of the `503`, the pods' CPU cap.

## Tester's reading

Load on the runner: 1.96 at the start and 1.27 at the end of the product run.

| Sentence | Result | Seen | Earlier run (1.2.2) |
|---|---|---|---|
| Precondition: both pods ready and markers written before the scale-down | observed true | `db:0:49` on m1, `db:1:49` on m2, ready 2 of 2; markers `marker-slot-0-b7a0c7358f5e914f`, `marker-slot-1-2d8267fc02cb8335`; route 200 on m1 and m2; `cl` reads both | the same |
| Redeploy with `scale=0`: no container within 30 s grace plus 30 s | observed true | the call returned after 0.01 s; both containers ran at 30.1 s and none existed at 31.89 s; status desired, ready, running, pending 0 | 32.68 s |
| `nca cluster resources` shows the reservation released | observed true (CPU and memory) | cpu 0.3 to 0.1, memory 100,663,296 to 33,554,432, CLI equal to SDK; disk stays 134,217,728 (the two kept volumes) | the same numbers |
| DNS returns no address record | observed true by the record's words; the committed check's `rc != 0` false | above; `0.db` and `1.db` `NXDOMAIN`; 22 of 22 poll samples from 0.1 s after the request held no address, also while the containers were still stopping | `NXDOMAIN` 6 of 6 |
| The route answers 503 | observed true | m1 and m2: `503`, `Retry-After: 5`, `Via: 1.1 Caddy`, body `no ready upstream`; 22 of 22 poll samples `503`. Time of the `503`, on the other app with `scale=0`: 0.503 to 0.506 s, 6 of 6 | `503` at once |
| `nca connections` still lists the connection (read as before: no such command) | observed true | `cl` keeps `connects_to ["db"]`, `apps.sources("db")` lists `cl` tcp; `cl` at version 1, container `9bd30ca1f05a` with the same start time at all three stages | the same |
| Redeploy with `scale=2`: slots 0 and 1 start on their volumes' home machines | observed true | ready after 1.0 s; `db:0:76` on m1, `db:1:76` on m2; volumes `v-45e8ca29e7b1c573` (m1) and `v-fff4e213d39c0cf1` (m2), `detached` at zero, `available` again | ready after 6.0 s |
| and read their own markers | observed true | the same two markers; each `/data/boots` kept its first line and gained one | the same |
| and accept the other app's connections | observed true | the unchanged `cl` read slot 0's and slot 1's marker from `0.db.internal` and `1.db.internal`; `db.internal` gave the two new addresses `100.64.0.4`, `100.64.1.3`; route 200 on m1 and m2 | the same |
| A fresh deploy with `scale=0` applies with 0 pods | observed true | deployment `ready`; desired, ready, running, pending 0; no pod, container or volume; allocation unchanged; route `503` on m1 and m2 | the same |
| Evidence: commit hash, exact commands, local run log | given, with the runner's log for the local one | this file and `assets/EDGE-018/final/check.log` | |

The fresh app's name, `fz.internal`: no address, but no answer from NCA either. From the pod of `cl` (no
connection to `fz`) and from a machine's own network it was forwarded to the machine's resolver, and failed
(`SERVFAIL`) because the fixture's machines have no upstream. The committed check's "no address" therefore
says little for this app on this fixture. What gives it some force is the control: with a pod, the same
question from the machine's network answered `100.64.0.4`. (`EXPECTED.md` reading 4 said NCA's resolver
answers this from its table. It does for `db`; an app with no pod is not in the table,
`daemon/src/net/dns.rs:74-81`.) No app connected to `fz` was deployed, so the answer such an app gets was not
asked for the fresh app; for `db` it was.

## Control

- **`scale1`** (every "scale=0" deployed as `scale=1`, fresh cluster, same binary): 12 of 30 fail, as in the
  earlier run. The containers are still there after 120 s; desired 1; allocation falls only to cpu 0.2,
  memory 67,108,864; `db.internal` held `100.64.0.3` in 97 of 97 samples; route `200` in 97 of 97; slot 0
  never restarted; the fresh app has 1 pod and its route answers `200`. `record_reading.py` fails (2 of 6
  lookups hold an address, 4 of 6 pass).
- **`--swap-markers`** (offline, the product run's data with the two slots' markers exchanged): 5 of 30 fail:
  the four marker checks of the earlier run, and the DNS check that fails on the product run's data anyway.
  `EXPECTED.md` said 4 and did not count that one.

## Seen besides

- One warning in m1's journal, at the moment the stop grace ran out and the drained pod's container exited
  (`10:50:37.27`): `WARN ... pod interface guard incomplete; retried every pass error=unavailable: container
  3d3e5608... is not running` (`daemon/src/net/ports.rs:439`). Nothing failed with it. No such line in the
  control run's journals.
- The pods are capped at 0.1 of a core (`cpu.max 10000 100000`, from `reserved_cpu` 0.1). At the end of the
  product run the two `db` pods had each been throttled in 5 of 17 periods, `cl` in 60 of 126.

## Not covered

Virtual machines (the "3 VMs" are 4 machine containers on one runner); the time of the `503` for `db` itself
during zero pods; a lookup of `db.internal` from a pod of another machine; an app that exits at once on
`SIGTERM` (the pods lasted the 30 s grace); a fresh `scale=0` app with a volume or with a connected caller.

## Run it again

    gh workflow run record.yml --ref final/EDGE-018 -f record=EDGE-018 -f ref=final/EDGE-018 \
      -f command='bash docs/testing/1.2.5/daemon/helpers/EDGE-018/final/runner.sh "$RECORD_OUT"'
