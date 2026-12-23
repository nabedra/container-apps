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

## On the commit that ships

Checked once more on `release/1.2.5` at `982a4fc9` (F), on 2026-12-23, on GitHub-hosted Ubuntu 26.04.1
runners, kernel 7.0.0-1024-azure, Docker 29.4.2, AppArmor profile `wg` in enforce mode. Scripts and
expectations: `docs/testing/1.2.4/daemon/helpers/VNET-004/final/` (`EXPECTED.md` was committed before the
first dispatch; it lists every change to the check). Raw results: `assets/VNET-004/final/`.
In the kept journals and kernel logs the line the kernel prints for WireGuard's author at boot is replaced
(it holds a name and an address).

| Run | Part | URL |
|---|---|---|
| 1 | `form`: sentences 1, 3, 5 and the control | https://github.com/nabedra/container-apps/actions/runs/51274317653 |
| 2 | `update`: sentences 4 and 5 | https://github.com/nabedra/container-apps/actions/runs/51274347143 |

Both ran `76ca7773`, which differs from `982a4fc9` in `docs/` only (printed by each run). Each part ran once.
Runner uptime: run 1 `07:27:42 load 1.43` to `07:36:19 load 0.31`, run 2 `07:27:25 load 1.74` to
`07:42:36 load 0.96` (UTC).

| Binary | Source | SHA-256 |
|---|---|---|
| product | F, built by run 1 | `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd` (the shipping binary, byte for byte) |
| control | `8a44782f` | `a79ceb71884809291817eebc9eb308f76d0db25a1fc48ef119d498311033e2c4` |
| A | `07e780e8` (1.2.4) + test release key | `0751764e5864cc6f5349cbc6be0e0503fa70ad3893fa74b0300528f73844bcdd` |
| B | F + test release key | `9948ae9b274791d809d6adfb3f0fef224bfd0f332b6ef8535507a195b5d48483` |

### Tester's reading

**The profile was in force** in each of the 3 machines of all three clusters, before and after their steps:
`list: wg (enforce)`; a key file under `/root` answered `fopen: Permission denied` (exit 1); the same key
through `/dev/stdin` exited 0.

**The firewall's `FORWARD` policy was `DROP`** on every machine (it was `ACCEPT` before the check set it).
The earlier check left it at `ACCEPT`.

**(1) observed true** (run 1). `nca setup` exit 0, `nca join` exit 0 on m2 and m3, 3 machines active, 3 voters,
all apps ready. The pods had no network of Docker's (runtime `nca-runc`, network mode `none`); their addresses
from the label `nca.ip` were `100.64.0.2`, `100.64.1.2`, `100.64.2.2`, each in its machine's block. 6 of 6
ordered pairs answered at the first attempt (07:33:04.3 to 07:33:06.6). `DOCKER-USER` on each machine held
`-i nca-wg -o nca0 ... --comment nca-overlay -j ACCEPT`. No denial of `wg` in the kernel log but the 6 of the
check's own probe file, and no `WARN` or `ERROR` line in the three daemons' journals.

**(2) left out**: it applies from the release that no longer uses `wg`.

**(3) observed true** (run 1). 26 of 26 comparisons equal: on each machine `wg show` listed exactly the two
other machines, each with the public key, endpoint (`<address>:51820`) and one `/24` block that `state.db`
holds for it on all three controllers.

**(4) observed true** (run 2). A cluster of three on A, updated to B by `nca update`: `update.started`
07:41:48.362, m2 updated 07:41:50.444, m3 07:41:52.574, m1 (leader) and `update.finished` 07:41:56.176. All
three then held B's binary and reported 1.2.5; the three pod containers stayed (same IDs).

- Connection (pod on m1 to pod on m2): the same `nc` process and socket (local port 44763, `ESTABLISHED` on
  both ends) before and after; lines 1 to 314 came back with none missing; largest gap 0.37 s; 166 lines after
  the update was over.
- Handshakes: all 6 were `1798011668` before and after, so each stayed; none moved forward (no rekey fell
  between the two readings). 117 readings in between (39 per machine, one a second): no peer missing, no zero,
  none lower.
- After `nca update` there was no `wg set nca-wg` call on any machine: no key and no peer was written again.
- What the update changed beside the binary: each new daemon reloaded Docker (`systemctl reload docker`,
  3 machines) and Docker asked `nca-runc` for its features; 1.2.4's unmarked `DOCKER-USER` rule became one
  rule with the comment `nca-overlay`.
- The only `WARN` or `ERROR` lines of the run: 2 each on m1 and m2, a Raft heartbeat refused while the other
  machine's daemon was restarting.

**(5) observed true** (runs 1 and 2). No hit for any form of any key.

| Run | Keys searched | Probe keys / probe runs | Files, bytes | Lost tracer events | Hits |
|---|---|---|---|---|---|
| 1 | 15: 3 overlay, 12 captured (6 of the daemon's probe, 6 of the check's own) | 6 / 6 | 68, 3,183,693 | 0 | none |
| 2 | 16: the same kinds and the test release key | 6 / 6 | 63, 4,521,300 | 0 | none |

The console output of both runs was searched again at the end: no hit.

### Control

**The build of `8a44782f` fails sentence 1, as expected** (run 1, profile loaded with `apparmor_parser -r`,
in force in 3 of 3 machines, `FORWARD` on `DROP`). `nca setup` and both `nca join` exited 0, 3 machines
active, all apps ready, and **0 of 6** pairs answered (18 attempts, each `wget: download timed out`, 07:34:02
to 07:36:13). Kernel log: 110 lines `apparmor="DENIED" ... profile="wg" name="/var/lib/nca/overlay.key"`.
Daemon journals: 40, 39 and 37 lines of overlay failures, `overlay update failed: unavailable: wg could not
configure the local WireGuard identity and port`. Its `DOCKER-USER` had no accept rule; the earlier run, with
`ACCEPT`, also had 0 of 6, so the policy alone does not explain the failure.

### Changes and readings

| Texts | Reading checked |
|---|---|
| The earlier run printed `overlay failures: 0 lines` for the control: the script searched only `overlay repair failed` and `overlay session check failed`, which the old build had not written | The search now also has `overlay update failed`, which it does write. The counts above are from it |
| Task: read a pod's address from the label `nca.ip` or from `nca`. Pods of 1.2.4 and of the control have no label | The label where the container has it, else Docker's own answer |
| Earlier check: firewall as the machines start. `FINAL-NOTES.md`: a check of connections between machines sets `FORWARD` to `DROP` | `DROP`, set before `nca setup`; in run 2 after the fixture had formed the cluster on 1.2.4, before the apps |
| `FINAL-NOTES.md`: an app that answers traffic needs `max_cpu` 1. The committed check's pods have 0.05 | Unchanged. Every pod had `cpu.max 5000 100000` and was throttled (form run: 9 to 10 of 18 to 22 periods); no request or line was lost |

### Not covered

- Sentence 2. The refusal of a host where the key cannot be set (in the specification, not in a pass
  sentence) was not provoked.
- A connection across an update between pods that have `nca`'s own network: the pods of run 2 were made by
  1.2.4, on Docker's network, and keep it. New connections after the update were not tried.
- A handshake that moves forward across an update; the daily automatic check; arm64; a connection between
  other machines than m1 and m2. Logs of pod and proxy containers are not journals and were not searched.

### Run it again

```bash
for part in form update; do
  gh workflow run record.yml --ref final/VNET-004 -f record=VNET-004 -f ref=final/VNET-004 \
    -f command="bash docs/testing/1.2.4/daemon/helpers/VNET-004/final/run.sh $part \"\$RECORD_OUT\""
done
```
