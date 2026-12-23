# The update fixture on F (VUPD-001 to VUPD-005, final round)

F is `release/1.2.5` at `982a4fc9`, the commit that ships. These are copies of the fixture in the directory above, which was built for `release/1.2.4`. That directory is unchanged, and its `README.md` still explains test releases, the source, pause points, constants a control can patch, and what to look at on a machine.

## What differs from the original

| File | Difference | Why |
|---|---|---|
| `common.sh` | Releases are in `~/nca127/rel/updF`; the clone's root is one directory further up | New releases; this directory is one level deeper |
| `cluster.sh` | `nca setup --name ... --advertise ...` on `m1` in place of `nca install` and `nca init`; no `nca install` on the others; 240 s for `setup` and each `join` | 1.2.5 has no `install` or `init`; `setup` and `join` install the daemon |
| `source.sh` | Runs `../source_server.py`, the original | One server, not two copies |
| `releases.sh` | Default ref `982a4fc9`, default directory `~/nca127/rel/updF`; `all` also builds `A-faults` | The releases of F |
| `observe.sh` | Pods and containers also give `ip` (the label `nca.ip`), `cpu_limit` (cores) and `cpu_stat` (cgroup periods and throttling), and the pod lines print them | `docker inspect` shows no pod address since 1.2.5; `FINAL.md` asks for the pods' CPU limit and throttling |
| `clients.py` | None | |
| `patches/` | The test key and the version as patch files | So that a runner can build without this script |
| `runner/`, `prove/` | The runner build, the one proving run, its signed `release.json` files | The laptop was held by timed checks |

The versions moved up by one: **A is 1.2.5, B is 1.2.6, C is 1.2.7.** Where an earlier check says 1.2.3, 1.2.4, 1.2.5, 1.2.6, read 1.2.4, 1.2.5, 1.2.6, 1.2.7 (replace the highest first).

## What is under `~/nca127/rel/updF`

| Path | What |
|---|---|
| `A`, `B`, `C` | F with the test key at 1.2.5, 1.2.6, 1.2.7, shipping profile (fat LTO, one codegen unit), built on GitHub runners |
| `A-faults` | A with the feature `integration-faults` (the pause points of VUPD-005 b and c) |
| `release-A`, `-B`, `-C` | Signed release directories. `updates_from`: A none, B `1.2.5`, C `1.2.6` |
| `A.patch`, `B.patch`, `C.patch`, `A-faults.patch` | What each was built from, on top of `REF` |
| `REF`, `SHA256SUMS`, `README.md` | The commit, the hashes, the run URLs |

The test key is where it was: `~/nca127/keys/` (never print or commit it). All five testers read `rel/updF`; nobody writes it. Do not run `releases.sh all`.

`updates_from` is not compiled into the daemon: it is a field of the signed `release.json` (`daemon/src/update/release.rs`, `Release::accepts`). `scripts/release/updates_from.json` is read only by `sign_release.py` when `--updates-from` is absent, and `releases.sh sign` always gives it.

## Using the fixture on F

One worked example. Run it from a file with `bash -l`.

```bash
export FIX_PREFIX=nca-u1 FIX_SUBNET=172.31.201          # yours, from the table in FINAL.md
cd ~/nca127/<clone>
S=$PWD/docs/testing/1.2.4/daemon/helpers/shared/final
W=$HOME/nca127/live-$FIX_PREFIX
UPD=$HOME/nca127/rel/updF
E="--endpoint https://$FIX_SUBNET.11:7400 --endpoint https://$FIX_SUBNET.12:7400 --endpoint https://$FIX_SUBNET.13:7400"
~/nca127/bin/quiet wait

bash $S/cluster.sh up --manual                          # 3+2 on A, source serving release-A
bash $S/cluster.sh py setup-app --app web --replicas 4  # route web.test, plain HTTP
T0=$(date +%s)
bash $S/observe.sh $W/out/before --app web              # prints each pod's ip, CPU limit, throttling

bash $S/cluster.sh load start timeline timeline $E
bash $S/cluster.sh load start route requests --url http://$FIX_SUBNET.11/ --host web.test
bash $S/cluster.sh load start pod --netns m1 requests --url http://<ip of a pod not on m1>:8080/
bash $S/cluster.sh load start deploy deploy --endpoint https://<a follower>:7400
sleep 45

bash $S/source.sh publish $UPD/release-B
bash $S/cluster.sh py start
bash $S/cluster.sh py wait --version 1.2.6 $E           # exit 0 updated, 3 stopped, 4 late
sleep 30

bash $S/cluster.sh load stop
bash $S/observe.sh $W/out/after --since $T0 --app web
bash $S/cluster.sh down
```

A control build or a patched release is a patch on top of one of the releases, built on the laptop: `bash $S/releases.sh build ~/nca127/rel/<yours>/<name> A your.patch` (A, B or C; `faults` as a patch turns `integration-faults` on). It queues behind the one build lock. `FAST=1` before it leaves out the slow link step; `FINAL.md` says when that is right.

## What to expect

The proving run: https://github.com/nabedra/container-apps/actions/runs/51279321039 (`runner/prove.sh`, a GitHub runner with 4 CPUs, load 0.4 to 1.3, 3 controllers and 2 workers, source at 2,000,000 bytes per second). One run, on a runner, not the laptop.

| | Seen |
|---|---|
| Bring-up (`cluster.sh up`) | 52 s |
| `update.started` to `update.finished` | 106.4 s; one machine every 21 s, of which 19.4 s are its download |
| Order | m2, m3, m1 (the leader at the start, after the lead went to m2), m4, m5 |
| Daemon away per machine, from the journal | 0.066 to 0.248 s |
| Requests to the route, 20 a second | 3800 sent, 0 failed, longest 65 ms |
| Requests to a pod address, 20 a second | 3795 sent, 0 failed, longest 98 ms |
| Deploys, one every 5 s over 5 apps | 38 sent, 38 returned (longest 195 ms), 38 ready (median 12.1 s, longest 13.2 s) |
| Status polls | 191, no error |
| The 4 `web` pods | Same containers before and after; `cpu_limit` 0.05; throttled in 4 to 7 of about 900 to 1,900 periods |
| Journals | `WARN` only: openraft heartbeats to a machine while it restarted, and once on m2 `pod interface guard incomplete; retried every pass` (a container that was no longer running) |

`nca update status` on a worker is refused with `forbidden` (the same text as in 1.2.4), so the line in VUPD-001's `run.sh` that records it on `m4` records that refusal.

Not tried: anything of this directory on the laptop; `releases.sh build` and `all`; `up` with `--no-updates`, with one controller or with no worker; `source.sh` `stop`, `resume`, `redirect`; `block-source`.

## Pointing the earlier checks at it

Copy your record's scripts to `helpers/<ID>/final/`. A copy lies one level deeper, so in every script `../../../../../..` becomes `../../../../../../..`, `$ROOT/.../helpers/shared` becomes `$ROOT/.../helpers/shared/final`, and `$HERE/../shared` becomes `$HERE/../../shared/final`. Then:

| Record | Script | Change |
|---|---|---|
| all | | `rel/upd` is `rel/updF` (also inside `analyze.py` and `evaluate.py`); versions up by one in scripts and analysis |
| VUPD-001 | `run.sh` | The `REF` test is `^982a4fc9`; drop the test of `reports/build-upd-12af2d56.log` (no such log: check `SHA256SUMS`); `py wait --version 1.2.6`; your own path for `A-control` |
| | `join_old.sh` | Delete the line `mx m6 nca install` (`nca join` installs) |
| | `analyze.py` | `"/rel/upd/B"` becomes `"/rel/updF/B"`; `"daemon version 1.2.4"` becomes `"daemon version 1.2.5"` |
| VUPD-002 | `lib.sh` | `SHIPPED=$HOME/nca127/rel/nca-125-6b8e39dc` |
| | `releases.sh` | `FIX_REF=982a4fc9`; sign 1.2.5, 1.2.6 from 1.2.5, 1.2.7 from 1.2.6. `A60`, `B60`, `C60` and `A60-noperiodic` are yours to build: both patches apply on F |
| VUPD-003 | `make_cases.sh` | Good: 1.2.6 from 1.2.5. c2 `sed` looks for `1\.2\.6`. c6a 1.2.4, c6b 1.2.5 (both from 1.2.5). c7 1.2.6 from 1.2.4 |
| | `evaluate.py` | The texts of `c6a`, `c6b`, `c7` and the version checks name the new numbers |
| VUPD-004 | `run.sh` | `b1`, `b2`: 1.2.6 from 1.2.5; `py wait --version 1.2.6`; `noguard.patch` applies on F |
| VUPD-005 | `build.sh` | `A-faults` exists in `rel/updF`: do not build it. `FIX_REF=982a4fc9` for the control |
| | `run.sh` | `UPD=$HOME/nca127/rel/updF`; `b` and `c` use `$UPD/A-faults`; `A-inplace` in your own directory; `py wait --version 1.2.6` |
| | `inplace.patch` | **Does not apply on F**: make it again. `move_to` in `daemon/src/update/machine.rs` now syncs `.nca.new` before the rename |
| | `analyze.py` | `ALLOWED_VERSIONS`, the `"to":"1.2.5"` and the `"1.2.5"` tests |

All other control patches apply to F (checked with `git apply --check` on top of the release patch; not compiled).

## Traps

The traps of the original README still hold. New on F:

- The fixture's `web` app has `reserved_cpu=0.05` and no `max_cpu`, so each pod is capped at 0.05 core. It was left as it was. A pod at that cap can fail requests by itself: keep the app, and record `cpu_limit` and `cpu_stat` from `observe.sh` before and after, as `FINAL.md` says.
- A pod's address is `py pods` `addresses`, or `ip` in `observe.json`. `docker inspect` in a machine shows none.
- `nca setup` saves the admin key as `m1`'s current context, so `nca` on `m1` calls the API over HTTPS at `m1`'s address, not the socket. `--context local` is the socket.
- A check that starts its own machine (VUPD-001's `m6`) runs `nca join` on a bare machine with the binary copied in; there is no `nca install`.
