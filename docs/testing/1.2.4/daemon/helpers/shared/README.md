# Test releases for VUPD-001 to VUPD-005

How to build a release a test cluster accepts, serve it, and hit the points a check needs. The interface is in `docs/api/v3.md`, "Updates"; the code is `daemon/src/update/`.

## A test key

A daemon trusts only the public keys compiled into it: the files that `TRUSTED_KEYS` in `daemon/src/update/release.rs` includes from `daemon/release-keys/`. A test build replaces the content of `daemon/release-keys/release-2026-12.pub.pem`. Nothing at run time adds a key.

```bash
openssl genpkey -algorithm ed25519 -out test.key          # keep it out of the clone
openssl pkey -in test.key -pubout -out daemon/release-keys/release-2026-12.pub.pem
```

Never use or ask for the real private key.

## Two releases that differ only in version

The version is `version` in `daemon/Cargo.toml` and in the `nabedra-container-apps` entry of `daemon/Cargo.lock` (both, because builds use `--locked`). Make one patch per build with `git diff`: release A with the key only (1.2.4), release B with the key and the version `1.2.5`, release C with `1.2.6`. All of them carry the same public key, or A would refuse B.

`bin/build <pushed ref> <output> <patch>` makes a release binary from a patch.

## Signing

```bash
mkdir b && cp nca-1.2.5 b/nca-linux-amd64
python3 scripts/release/sign_release.py b --version 1.2.5 --updates-from 1.2.4 \
    --key test.key --trusted test.pub.pem
```

It writes `release.json` and `release.json.sig` beside the binary. `--trusted` is the public half: the script refuses to write a release that key does not verify. For a bad case, change the files afterwards, or sign by hand:

```bash
openssl pkeyutl -sign -rawin -inkey other.key -in release.json -out sig && base64 -w0 sig > release.json.sig
```

The binary may be any file: a script that starts with `#!/bin/sh` works for a version that exits or hangs at start.

`scripts/release/updates_from.json` is only for real releases; `--updates-from` replaces it.

## A source the daemon trusts

HTTPS with a certificate from a CA in the machine's system store:

1. Make a CA and a server certificate with the source's name or IP address in `subjectAltName`.
2. On every machine, before the daemon starts: copy the CA certificate to `/usr/local/share/ca-certificates/<name>.crt` and run `update-ca-certificates`. The daemon reads the store once per run.
3. Serve the release directory, then deploy `Updates(source="https://<source>")`.

`extra_webhook_roots` in the daemon's configuration does not count for updates. The source may not be on loopback or on port 7400 of a machine. Every machine downloads the binary from the source itself. `release.json` is asked for once per check, by one controller.

## Pause points (VUPD-005 b and c)

Only in a build with the feature `integration-faults` (a patch can add `default = ["integration-faults"]` to `[features]` in `daemon/Cargo.toml`). On the machine that will move:

```bash
mkdir -p /var/lib/nca/update && touch /var/lib/nca/update/pause-before-swap
```

| File | The move waits |
| --- | --- |
| `pause-before-swap` | with the download complete and checked, the journal written and the guard running, before the rename (scenario b) |
| `pause-before-restart` | with the new binary at the installed path and the old daemon still running (scenario c) |

While it waits, `paused-before-swap` or `paused-before-restart` exists in the same directory. It goes on when the `pause-` file is removed. For a kill, remove the file in the same command, right after the kill, or the next daemon pauses again:

```bash
kill -9 "$(systemctl show nca -P MainPID)"; rm /var/lib/nca/update/pause-*
```

The guard's time does not run while the daemon that made the swap is alive.

## Constants a control build can patch

| What | Where |
| --- | --- |
| The guard's 2 minutes | `GUARD_TIMEOUT`, `daemon/src/update/machine.rs` |
| The 3 exits after which the guard goes back at once | `MAX_ENDS`, `daemon/src/update/machine.rs` |
| The daily check | `CHECK_INTERVAL`, `daemon/src/update/cluster.rs` |
| The periodic check itself | `UpdateTask::schedule`, `daemon/src/update/cluster.rs` |
| The signature check | `Release::verified`, `daemon/src/update/release.rs` (used by the controller and again by every machine) |
| The guard | the `guard()` call at the end of `prepare`, `daemon/src/update/machine.rs` |
| The hand-over of the lead | the branch `next.id == ctx.me` in `UpdateTask::advance` (`cluster.rs`), and `hand_over` (`machine.rs`), which does it again on a leader that is about to restart |
| One controller at a time | the checks before `propose(ctx, go(..))` in `UpdateTask::advance`, and `go` in `daemon/src/state/update.rs`, which refuses a second one in apply |
| The swap by rename | the `std::fs::rename(&new, &binary)` in `move_to`, `daemon/src/update/machine.rs` |

## Clients during a failed update

An SDK client talks to one controller. The controller whose new version does not start answers nobody until the guard has put the old one back: a few seconds when the new daemon exits at once (the guard waits for its third exit; a `kill -9` counts as one), 2 minutes when it hangs. So a deploy client that must not fail in VUPD-004 uses another controller's endpoint. Followers move first, in the order of their IDs, and the leader last: the leader's endpoint is the safe one. In an update that works a controller is away for well under a second.

A machine whose daemon is away for the 2 minutes is also unreachable for the scheduler, which starts replacements of its pods elsewhere, as for any lost machine.

## What to look at on a machine

- `journalctl -u nca` and `journalctl -u nca-update-guard`.
- `/var/lib/nca/update/`: `pending.json` (swapped or about to, not confirmed), `rollback.json` (the guard is going back), `failed.json` (the last failed try).
- `/usr/local/bin/.nca.new` and `.nca.previous`, beside the installed binary. Both are gone after an update that worked.
- The table at the top of `daemon/src/update/machine.rs` says for each point a stop can hit what is on disk and what the next start does.

## Using the fixture

The scripts beside this note do the steps above. They record; none of them decides pass or fail. Get them into your clone from the branch `check/VUPD-shared`:

```bash
git fetch origin && git checkout origin/check/VUPD-shared -- docs/testing/1.2.4/daemon/helpers/shared
```

### What exists already

| Path | What |
|---|---|
| `~/nca127/rel/upd/A`, `B`, `C` | Release builds of `7844ffaf` with the test key: 1.2.4, 1.2.5, 1.2.6. `SHA256SUMS`, `REF`, `A.patch`… beside them |
| `~/nca127/rel/upd/release-A`, `-B`, `-C` | Signed release directories. `updates_from`: A none, B `1.2.4`, C `1.2.5` |
| `~/nca127/keys/test.key`, `test.pub.pem` | The test key (0700 directory). Never print or commit it |

All testers share these. Read them, never write them: build your own binaries into your own directory. All three are rebuilt with `bash releases.sh all <ref>` (about 4 minutes each, more when builds queue).

### A worked example

Run it from a file with `bash -l`, not piped into `bash` (see Traps).

```bash
export FIX_PREFIX=nca-u1 FIX_SUBNET=172.31.201          # yours
cd ~/nca127/<clone>
S=docs/testing/1.2.4/daemon/helpers/shared
W=$HOME/nca127/live-$FIX_PREFIX
E="--endpoint https://$FIX_SUBNET.11:7400 --endpoint https://$FIX_SUBNET.12:7400 --endpoint https://$FIX_SUBNET.13:7400"

bash $S/cluster.sh up                                   # 3+2 on A, source serving release-A
bash $S/cluster.sh py setup-app --app web --replicas 4  # route web.test, plain HTTP
T0=$(date +%s)
bash $S/observe.sh $W/out/before --app web

bash $S/cluster.sh load start timeline timeline $E
bash $S/cluster.sh load start route requests --url http://$FIX_SUBNET.11/ --host web.test
bash $S/cluster.sh load start pod --netns m1 requests --url http://100.64.3.2:8080/   # an address from `py pods`
bash $S/cluster.sh load start deploy deploy --endpoint https://$FIX_SUBNET.11:7400
sleep 45

bash $S/source.sh publish ~/nca127/rel/upd/release-B
bash $S/cluster.sh py start
bash $S/cluster.sh py wait --version 1.2.5 $E           # exit 0 updated, 3 stopped, 4 late
sleep 30

bash $S/cluster.sh load stop                            # prints every summary
bash $S/observe.sh $W/out/after --since $T0 --app web
bash $S/cluster.sh down
```

Bring-up takes about 70 s and `setup-app` 4 s. The update from 1.2.4 to 1.2.5 took 10 to 17 s on 3+2 machines. Outputs stay in `$W/out` after `down`; copy what you keep into your evidence directory.

### The functions

`releases.sh` (builds wait for `quiet` and queue behind one lock):

| Call | Arguments and result |
|---|---|
| `key [NAME]` | Makes `~/nca127/keys/NAME.key` and `.pub.pem` if missing (default `test`) |
| `patch A\|B\|C\|faults OUT` | Writes one patch against the ref (`FIX_REF`, default the commit in `rel/upd/REF`) |
| `build OUT A\|B\|C [PATCH…]` | Release build of that release plus your patches; `faults` as a patch turns `integration-faults` on. The combined patch is saved as `OUT.patch` |
| `sign FILE VERSION DIR [--key NAME] --updates-from [V…]` | DIR serves FILE (any file) as that version, signed |
| `all [REF]` | Rebuilds the shared A, B and C. Not while others use them |

`cluster.sh` (needs `FIX_PREFIX`, `FIX_SUBNET`):

| Call | Arguments and result |
|---|---|
| `up [--binary F] [--serve DIR] [--controllers 3] [--workers 2] [--ingress m2] [--manual] [--no-updates]` | Machines `m1…`, controllers first, at `FIX_SUBNET.11`, `.12`…; `m1` (init) and `--ingress` are the ingress machines; CA installed; `Updates(source=…)` deployed, `--manual` with `automatic=False`, `--no-updates` leaves the default source |
| `down` | Removes every container, network, volume and image tag of the prefix, the key and the CA |
| `endpoints`, `leader`, `ip mN` | Name, machine id, role, raft role, ingress, endpoint |
| `py CMD…` | One `clients.py` command (`status`, `start`, `pods`, `setup-app`, `declare`, `wait`); endpoint `m1` unless `--endpoint` |
| `load start NAME [--netns mN] CMD…`, `load stop [NAME…]` | A client that runs until stopped, output `$W/out/NAME.jsonl` and `.summary.json`. `--netns` runs it in that machine's network, for pod addresses |
| `mx mN CMD…`, `cli mN ARGS…` | A command on a machine; `nca --json` on a machine (`cli m1 update status`) |
| `block-source mN`, `unblock-source mN` | nftables rule on that machine that drops packets to `FIX_SUBNET.40` |

`clients.py` (the clients; each line has `wall` and `mono`):

| Client | Arguments | One line per |
|---|---|---|
| `requests` | `--url`, `--host`, `--rate 20`, `--timeout 2` | Request: `ms`, `status`, `error`, `ok`, `late_ms` |
| `deploy` | `--endpoint`, `--app rolling`, `--apps 5`, `--replicas 1`, `--interval 5`, `--ready-timeout 60` | Deploy: `app`, `deploy_ok`, `deploy_ms`, `ready`, `ready_ms`, `ready_state`, `error` |
| `timeline` | `--endpoint` (repeat for failover), `--events update.*`, `--interval 1` | Status poll (`update`, `leader_id`, `machines`), and each event from the start of the cluster |

`source.sh` (`NAME` is `source` at `.40`, or `other` at `.41` for the redirect):

| Call | Result |
|---|---|
| `start [NAME]`, `remove [NAME]` | `up` starts `source`; start `other` yourself |
| `publish DIR [NAME]` | Serves a copy of DIR from the next request (DIR needs `release.json`, or set `FIX_PUBLISH_ANY=1`) |
| `rate BYTES_PER_S [NAME]` | `rate 2000000` is 2 MB/s (about 22 s per binary); `rate 0` removes the limit |
| `redirect URL\|off [NAME]` | 302 to `URL/<file>` |
| `stop [NAME]`, `resume [NAME]` | Container stopped (connects time out) and started again |
| `url [NAME]`, `log [NAME]`, `trust CONTAINER` | The source URL; the access log (`start` and `end` line per request, `t` in Unix seconds, `client` the machine's address); the CA into a machine |

`observe.sh OUTDIR [--since UNIX_SECONDS] [--app ID…]` writes `observe.json` (per machine: binary SHA-256, `nca version`, pid and process start time, update files, containers with start times, `daemon_gaps` from the journal; per app: pods with their containers), the journals `mN.nca.log` and `mN.guard.log`, and the source's access log.

### Releases for the cases

```bash
R=$HOME/nca127/rel/<yours>
printf '#!/bin/sh\nexit 1\n' >$R/dies      && bash $S/releases.sh sign $R/dies  1.2.5 $R/b1 --updates-from 1.2.4   # VUPD-004 (1)
printf '#!/bin/sh\nexec sleep infinity\n' >$R/hangs && bash $S/releases.sh sign $R/hangs 1.2.5 $R/b2 --updates-from 1.2.4   # VUPD-004 (2)
bash $S/releases.sh sign ~/nca127/rel/upd/B 1.2.5 $R/other-key --key other --updates-from 1.2.4                    # VUPD-003 (1)
bash $S/releases.sh build $R/A-faults A faults                                                                     # VUPD-005 (b), (c)
```

For the other cases of VUPD-003, sign a good release and then change its files before `publish`. For VUPD-005 (b) and (c) the pause points must be in the daemon that does the swap, so the cluster runs `A-faults` (`up --binary $R/A-faults`); the served release can stay `release-B`.

A control or a patched build is a patch file on top: for the 60 s check interval of VUPD-002, change `CHECK_INTERVAL` in `daemon/src/update/cluster.rs`, save `git diff` to a file, undo the change, and run `releases.sh build $R/A-60 A that.patch`. A cluster that moved to an unpatched B checks once a day again, so decide in `EXPECTED.md` which B you publish.

### Traps

- `cluster.sh mx` passes its stdin to the machine. In a script piped into `bash`, it swallows the rest of the script: run scripts from a file, or add `</dev/null`.
- The daily check is at a time of day fixed by the cluster's id and can fall inside your run: it was 13 hours away on one cluster and 27 minutes on the next. `up` prints `next_check`. With automatic updates on, a published newer release is then installed without `start`.
- A rolling update holds each new pod healthy for 10 s before the old one goes (`HEALTHY_HOLD_MS`, `daemon/src/state/rollout.rs`), so an update of an app is ready after about 13 s, and one app deployed every 5 s is superseded before it is ready, update or no update. The deploy client therefore rotates over `--apps 5` apps of one pod. `--apps 1` deploys the same app each time.
- A pod address answers from the network of a machine that has a pod or is an ingress (`m1`, `m2`, `m3` in the run). From `m5`, which had neither, the connection got nothing.
- A container's label is `nca.alloc=web/main/0`; the API's pod id is `web:0:58`. `observe.sh` joins them by slot.
- A client started with `--netns mN` loses its network when that machine container is stopped. For VUPD-005 (e) put it on a machine you don't kill. Stopping and starting a machine container (`docker kill`, `docker start $FIX_PREFIX-mN`) was not tried while building the fixture.
- A stopped source does not refuse connections, they time out.
- Requests you make to the source yourself are in its access log too (`agent` names them).
- `load start` replaces the output of an earlier client of the same name. `up` moves an earlier cluster's outputs and source state to `$W/prev-<time>/`.
