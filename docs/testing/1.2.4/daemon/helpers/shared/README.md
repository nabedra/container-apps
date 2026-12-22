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
