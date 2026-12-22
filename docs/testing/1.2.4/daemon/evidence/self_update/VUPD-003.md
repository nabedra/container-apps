# VUPD-003: a machine never runs a release it could not verify

First check of the record, 2026-12-22. One full run and one control run, no rerun, no harness fault.

## What ran

| | |
|---|---|
| Product | `release/1.2.4` at `12af2d56`, built with the test key by the shared fixture |
| A (1.2.4) | SHA-256 `f5da1da1a1e9a60cb8e95adcc3c92f461c7a4093a549e889452d62eb756363ad` |
| B (1.2.5) | SHA-256 `fd6d3c8a92a7ffa6bf6909b1675422a4115c88e4e1460ed940631abf82ca300e` |
| Control, A without the signature check | SHA-256 `e2a46b2bb7d0af143073df30ca7568ed03447b736bc485bb69cd3e103f63ba29` |
| Cluster | 3 Docker machines, all controllers, `--manual`, prefix `nca-u3`, subnet `172.31.203` |
| Expectations | [EXPECTED.md](../../helpers/VUPD-003/EXPECTED.md), committed as `08571a55` before the runs |
| Main run | 00:38:25 to 00:49:25 local, load average 7.9 at the start, 9.7 at the end, up to 24.8 |
| Control run | 01:00:33 to 01:02:58, load 8.9 at the start, 12.0 at the end |

Other testers' clusters and builds ran at the same time.

## Tester's reading

| Sentence of the pass criteria | Observed |
|---|---|
| Live cluster of 3 machines on A and a local source; each case followed by `cluster.updates.start()` | true: one cluster, cases 1, 2, 3, 4, 5, 6a, 6b, 7, 8, 9 in that order |
| SHA-256 of the binary on all 3 machines unchanged | true in all 10 runs of the nine cases (6 has two) |
| No daemon restarted (same process start time) | true: pids 1585, 1584, 1586 and their start times are the same after every case; no stop in any journal |
| A deploy succeeds afterwards | true 10 of 10: the call took 33 to 507 ms, the pod was Ready 13.1 to 21.5 s after the call |
| The status and an event name the reason in words, without `unknown` | true 10 of 10, table below |
| Every route, command and declaration field that takes a key, signature or skip flag is searched for, and none exists | true: none found, see "The search" |
| After the nine cases a correctly signed B is installed | true: all 3 machines B's SHA-256 and `nca 1.2.5`, `update.started`, 3 `update.machine_updated`, `update.finished`, 16.0 s; status `idle`, no target |
| Control: without the signature check the release of case 1 is installed and the check reports it | true |

The cluster also kept working on its version: after every case the status showed version 1.2.4 on 3
machines. 499 status polls, 0 errors.

### The cases

The reason text is the product's own. "Event" is `update.stopped` with `machine_id` null, except
cases 4 and 5, which have `update.machine_failed` and `update.stopped`.

| Case | `last_check.result` | Reason in the status and the event | Call | What the source sent |
|---|---|---|---|---|
| 1 other key | `refused` | the signature of release.json did not verify against any key this nca trusts | 1.07 s | `release.json`, `.sig` |
| 2 one byte of `release.json` | `refused` | the same | 0.24 s | `release.json`, `.sig` |
| 3 no signature file | `refused` | the source has no signature file (release.json.sig) beside release.json | 0.13 s | `.sig` 404 |
| 4 one byte of the binary | `update`, then `stopped` | the SHA-256 of nca-linux-amd64 is not the one release.json names | 0.15 s | m1 got all 44,009,336 bytes; m2 and m3 asked for nothing |
| 5 binary cut to half | `update`, then `stopped` | nca-linux-amd64 at the source has 22004668 bytes and release.json names 44009336 | 0.12 s | m1 took 458,752 bytes; m2 and m3 asked for nothing |
| 6a version 1.2.3 | `refused` | release 1.2.3 is not higher than nca 1.2.4, which runs here | 0.14 s | `release.json`, `.sig` |
| 6b version 1.2.4 | `up_to_date` | the cluster is up to date: every machine runs nca 1.2.4, the version the source offers | 0.17 s | `release.json`, `.sig` |
| 7 `updates_from` `1.2.3` | `refused` | release 1.2.5 can't take over from nca 1.2.4: its updates_from lists 1.2.3 | 0.14 s | `release.json`, `.sig` |
| 8 redirect to another host | `refused` | the source redirects release.json to another host (172.31.203.41), which is not followed | 0.09 s | 302; no machine reached the other host |
| 9 `release.json` of 100 MiB | `refused` | release.json at the source is larger than 65536 bytes | 0.05 s | 131,072 of 104,857,600 bytes |

In cases 4 and 5 `last_check.message` still says "nca 1.2.5 is a newer release; the cluster moves to
it"; the refusal is in the machine's `reason` and in `reason`.

6b: a release of the same version is reported as `up_to_date`, not as refused. `EXPECTED.md` fixed
that before the run, from v3.md.

Case 9, memory of the daemon, peak reset (`clear_refs`) just before the call:

| Machine | RSS before | RSS after | Peak |
|---|---|---|---|
| m1 (did the check) | 83,099,648 | 83,099,648 | 83,099,648 |
| m2 | 75,104,256 | 75,104,256 | 75,104,256 |
| m3 | 74,035,200 | 74,035,200 | 74,035,200 |

### The search

| Where | Result |
|---|---|
| `docs/api/v3.md` | `GET /v3/update`; `POST /v3/update:start` takes nothing or `{}`; the `updates` declaration has `automatic` and `source` only. Unknown fields are refused by both types (`v2/wire.rs`, `deny_unknown_fields`; read, not sent) |
| `nca --help`, every command and subcommand on a machine | `nca update` and `nca update status` have `--json` and `--context` only. Matches elsewhere (`--restore-authority-sha256`, `--api-key-stdin`, `--force` of `machine remove` and `cert remove`) are about other things |
| Hidden `nca update-guard --data-dir DIR` | No key, signature or flag. It acts on the journal in DIR and needs root to write a binary |
| SDK public names (572 lines, introspected) | `UpdateCollection.status()` and `.start()` take nothing; `Updates(automatic, source)`; `webhook.verify` checks webhooks, not releases |
| Environment and options in `daemon/src/update/` | No environment variable. `source.rs:70` reads `allow_loopback_webhooks` (which address a source may have); no command or route sets it |
| Keys | `release.rs:16`, compiled in; `Release::verified` is called at `cluster.rs:58` and, on every machine, `machine.rs:296` |

`source` chooses where to ask. It does not change what is accepted.

### Control

A without the signature check, case 1: all 3 machines installed B (SHA-256 `fd6d3c8a...`, 1.2.5),
`update.finished` arrived, and `evaluate.py` reported `NOT MET` for `binary`, `process`, `status`,
`event`, `no_move` and `version`, as fixed in `EXPECTED.md`.

## Found by reading the code (no case added, none of these was run)

1. **The downloaded binary's own version is never compared with the signed one.** After the swap, a
   daemon whose version differs from `pending.json`'s `to` takes itself for the old binary and
   removes the journal (`daemon/src/update/machine.rs:481`), which also ends the guard. So a signed
   release whose binary was built with another version gets no rollback. Built with the old version,
   the machine would download and restart again and again until `MOVE_TIMEOUT` (45 minutes,
   `cluster.rs:32`). Built with a third version, its peers would refuse it and nothing would put the
   old one back. It takes a mistake by the holder of the signing key: `release.yml` compares the tag
   with `Cargo.toml`, `sign_release.py` takes any `--version`. "The version is higher than the one it
   runs" is judged on the label only.
2. After a stopped update, a later refusal that names no version (signature, redirect, size) leaves
   `state` `stopped`, the old `target` and the old reason in place (`state/update.rs:301`).
3. `release.json` carries no expiry. A source can keep offering an older, genuinely signed release
   that is still higher than what the cluster runs.

## Seen on the way

- `m1` still holds `/var/lib/nca/update/failed.json` (case 5) after the good update. Nothing but
  `nca uninstall` removes it.
- While an update is `stopped` (cases 4 and 5) the daemons keep accepting peers of 1.2.5, the version
  whose binary was refused, until a later check clears the target. v3.md says so.

## Not covered

- Cases 5 and 9 were refused from the `Content-Length` header (`source.rs:167`, `source.rs:109`).
  A source that sends no length, so that the count while reading has to refuse (`source.rs:114`,
  `source.rs:217`), was not run.
- Only `updates.start()`; no refusal by the daily check. No worker, no arm64, not the default GitHub
  source.
- The unknown-field refusal of the two request types was read, not sent.

## Run it again

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-003
bash $H/make_cases.sh                                   # needs ~/nca127/rel/upd and the test key
bash $H/run.sh main OUT                                 # about 11 minutes
python3 -I $H/evaluate.py OUT ~/nca127/rel/t-u3/cases --good
FIX_REF=12af2d56 bash docs/testing/1.2.4/daemon/helpers/shared/releases.sh build ~/nca127/rel/t-u3/A-nosig A $PWD/$H/control-no-signature.patch
bash $H/run.sh control OUT2 ~/nca127/rel/t-u3/A-nosig   # about 3 minutes
python3 -I $H/evaluate.py OUT2 ~/nca127/rel/t-u3/cases --cases c1
```

Run `run.sh` from a shell or a script file, not piped into `bash`. Raw records are in
[assets/VUPD-003](assets/VUPD-003); `evaluate.py` gives the same judgement on them.
