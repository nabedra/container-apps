# VNET-004: machines reach each other on a host that confines the `wg` program

Checked on 1.2.5 (`release/1.2.5` at `3f963154`) on GitHub-hosted Ubuntu 26.04.1 runners, kernel
7.0.0-1024-azure, Docker 29.4.2, AppArmor profile `wg` in enforce mode. Scripts and expectations:
`docs/testing/1.2.4/daemon/helpers/VNET-004/` (`EXPECTED.md` was committed before the first run). Raw
results: `assets/VNET-004/`.

| Run | Part | URL |
|---|---|---|
| 1 | `form`: sentences 1, 3, 5 and the control | https://github.com/nabedra/container-apps/actions/runs/51145583111 |
| 2 | `update`: sentences 4 and 5 | https://github.com/nabedra/container-apps/actions/runs/51145618369 |

Both ran the scripts of `5df86055`, which differs from `3f963154` in `docs/` only (printed by each run).
Each part ran once. Runner uptime: run 1 `19:15:49 load 3.82` to `19:23:27 load 0.35`, run 2
`19:16:05 load 3.50` to `19:25:41 load 1.02`.

| Binary | Source | SHA-256 |
|---|---|---|
| product | `3f963154` | `465d41e7d419e9992ea69231759b12f2370a8d03d861acd2c963fa2a671a8c87` |
| control | `8a44782f` | `a79ceb71884809291817eebc9eb308f76d0db25a1fc48ef119d498311033e2c4` |
| A | `07e780e8` (1.2.4) + test release key | `76d8ffeaed81cd6616c23d479f9f6e03630b899a28098301c79bf793c6a4663a` |
| B | `3f963154` (1.2.5) + test release key | `3d4da3821822fb3563bcd5e0fac8db35c06ebc0fe7ba3c290265e7346d0c9017` |

## Tester's reading

**The profile was in force.** In each of the 3 machines, before and after each cluster's steps: the kernel's
list had `wg (enforce)`; `wg set ... private-key /root/vnet004-probe.key` answered `fopen: Permission denied`
(exit 1); the same key through a pipe on `/dev/stdin` exited 0.

**(1) observed true** (run 1). `nca setup` exit 0, `nca join` exit 0 on m2 and m3, 3 machines active, 3 voters,
one pod per machine (`100.64.0.2`, `100.64.1.2`, `100.64.2.2`). 6 of 6 ordered pairs answered at the first
attempt. The kernel log had no denial of `wg` but the 6 of the check's own probe file.

**(2) left out**: it applies from the release that no longer uses `wg`.

**(3) observed true** (run 1). 26 of 26 comparisons equal: on each machine `wg show` listed exactly the two
other machines, each with the public key, endpoint (`<address>:51820`) and one `/24` block that `state.db`
holds for it on all three controllers.

**(4) observed true** (run 2). A cluster of three on A updated to B by `nca update`: `update.started`
19:24:51.943, m2 updated 19:24:54.091, m3 19:24:56.386, m1 (leader) 19:25:00.396. Every `nca.service` was
stopped and started; all three then held B's binary and reported 1.2.5; the pod containers stayed.

- Connection (pod on m1 to pod on m2): the same `nc` process and socket (local port 39023, `ESTABLISHED`)
  before and after; lines 1 to 321 came back with none missing; largest gap 0.30 s; 162 lines after the update
  was over.
- Handshakes: all 6 were `1797967452` before and after, so each stayed; none moved forward, since no rekey
  fell between the two readings (about 45 s apart). 123 readings in between (41 per machine, one a second): no
  peer missing, no zero, none lower.
- `wg set nca-wg listen-port ... private-key` ran 3 times in the run, once per machine when the cluster was
  formed on A, and not after the update (`update/wg-arguments.txt`; each call shows 4 times, one per PATH entry).

**(5) observed true** (runs 1 and 2). No hit for any form of any key.

| Run | Keys searched | Probe keys / probe runs | Files, bytes | Lost tracer events | Hits |
|---|---|---|---|---|---|
| 1 | 15: 3 overlay, 12 captured (6 of the daemon's probe, 6 of the check's own) | 6 / 6 | 65, 3,093,324 | 0 | none |
| 2 | 16: the same kinds and the test release key | 6 / 6 | 57, 4,432,275 | 0 | none |

The overlay keys read from the machines' files were each among the keys captured from the kernel. The console
output of both runs was searched again at the end: no hit. `wg` got `/dev/stdin` in every call that set a key
in the product.

## Control

**The build of `8a44782f` fails sentence 1, as expected** (run 1, profile loaded with `apparmor_parser -r`,
in force in 3 of 3 machines). `nca setup` and both `nca join` exited 0, 3 machines active, all apps ready, and
**0 of 6** pairs answered (18 attempts, each `wget: download timed out`). Kernel log: 105 lines
`apparmor="DENIED" operation="open" profile="wg" name="/var/lib/nca/overlay.key"`. Daemon journals, 35, 36 and
35 lines: `overlay update failed: unavailable: wg could not configure the local WireGuard identity and port`.

## Readings made

| Texts | Reading checked |
|---|---|
| The implementer's note: the old release's network does not come up with the profile loaded, so unload it for sentence 4. The task: the release before is `07e780e8`, which has the same key fix | The task's. A's network came up with the profile in force; it was never unloaded |
| Record: "`nca setup` and `nca join`". 1.2.4 has no `nca setup` | Sentence 4's starting cluster was made with `nca install`, `nca init`, `nca join` |
| "What the cluster's own state says": `GET /v3/machines` has no overlay key and no pod block | `state.db` of each controller; the API only for the address |
| Record: no bound in time. Sentence 4: the connection stays open and carries data throughout | No two lines more than 5 s apart (observed 0.30 s) |
| Record: an update; NCA updates by itself daily or on `nca update` | Started by hand with `automatic: false` |

## Faults of the check

- The lines `CHECK control mN daemon log, overlay failures: 0 lines` of run 1 are wrong: the script counted two
  messages the old build does not write. The counts above are from the uploaded journals. Nothing was rerun
  for this; the script is left as it ran.
- `control/search.json` says `search_finds_each_key_where_it_is: false`: the tracer was off during the
  control, so only its three overlay keys were searched (no hit). It is not part of sentence 5.

## Not covered

- Sentence 2. The refusal of a host where the key cannot be set (in the record's specification, not in a pass
  sentence) was not provoked, so its error texts were not searched.
- A handshake that moves forward across an update (no rekey fell in the window).
- The daily automatic check; arm64; a connection between other pairs of machines than m1 and m2.
- Logs of the pods' and proxy containers are not journals and were not searched.

## Run it again

```bash
for part in form update; do
  gh workflow run record.yml --ref check/VNET-004 -f record=VNET-004 -f ref=check/VNET-004 \
    -f command="bash docs/testing/1.2.4/daemon/helpers/VNET-004/run.sh $part \"\$RECORD_OUT\""
done
```
