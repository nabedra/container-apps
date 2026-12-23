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

## On the commit that ships

2026-12-23, on the laptop. One full run and one control run, no rerun, no harness fault.

### What ran

| | |
|---|---|
| Product | F, `release/1.2.5` at `982a4fc9` (the clone at `c7c3f7181`; no difference in `daemon`, `sdk`, `scripts`, `aws-handler`) |
| A (1.2.5) | F with the test key, shipping profile, SHA-256 `3d4b1a357f370c47d35508926375092d27c846eb4c8f73162c91579a0bb894bc` |
| B (1.2.6) | SHA-256 `97f18e9952107ced48dfd6d47d3c28d7fc2424f215a043a23916d6b558e7a589` |
| Control, A without the signature check | SHA-256 `0953140959c18eba626ee1353d87fb8e61ba1c0eae381d85963c4c953ed73dc5`, built with `FAST=1` |
| Cluster | 3 Docker machines, all controllers, `--manual`, prefix `nca-u3`, subnet `172.31.203` |
| Expectations and scripts | [final/EXPECTED.md](../../helpers/VUPD-003/final/EXPECTED.md), committed as `09f7bebb4` before the runs |
| Main run | 11:52:31 to 12:03:24 WET, load average 1.97 at the start, 11.53 at the end, up to 23.18 |
| Control run | 12:03:39 to 12:06:26, load 10.64 at the start, 11.47 at the end |

Other testers' clusters ran beside both runs, and the control build ran beside the start of the main run.

Changes to the committed check: versions one higher (A 1.2.5, B 1.2.6, and so the numbers of cases 6a, 6b
and 7), the fixture for F (`nca setup` and `nca join`), my own cases directory, and `help_walk.sh` also
walks the hidden `nca daemon`. No expectation or bound was loosened.

### Tester's reading

| Sentence of the pass criteria | Observed |
|---|---|
| Live cluster of 3 machines on A and a local source; each case followed by `cluster.updates.start()` | true: one cluster, cases 1, 2, 3, 4, 5, 6a, 6b, 7, 8, 9 in that order |
| SHA-256 of the binary on all 3 machines unchanged | true in all 10 runs of the nine cases |
| No daemon restarted (same process start time) | true: pids 1584, 1576, 1584 and their start times are the same after every case; no stop in any journal |
| A deploy succeeds afterwards | true 10 of 10: the call took 24.5 to 146.9 ms (first check 33 to 507 ms), the pod was Ready 12.1 to 20.9 s after the call (13.1 to 21.5 s) |
| The status and an event name the reason in words, without `unknown` | true 10 of 10, table below |
| Every route, command and declaration field that takes a key, signature or skip flag is searched for, and none exists | true: none found, see "The search" |
| After the nine cases a correctly signed B is installed | true: all 3 machines B's SHA-256 and `nca 1.2.6`; `update.started`, 3 `update.machine_updated`, `update.finished` 8.1 s after the start (16.0 s); status `idle`, no target; each daemon away 0.21 to 0.34 s |
| Control: without the signature check the release of case 1 is installed and the check reports it | true |

The cluster kept working on its version: all 478 status polls before the good release showed 1.2.5 on 3
machines. 530 polls in the whole run, 0 errors. `m1` led from the start until it handed the lead over in
the good update.

### The cases

| Case | `last_check.result` | Reason in the status and the event | Call | What the source sent |
|---|---|---|---|---|
| 1 other key | `refused` | the signature of release.json did not verify against any key this nca trusts | 0.50 s | `release.json`, `.sig` |
| 2 one byte of `release.json` | `refused` | the same | 0.14 s | `release.json`, `.sig` |
| 3 no signature file | `refused` | the source has no signature file (release.json.sig) beside release.json | 0.15 s | `.sig` 404 |
| 4 one byte of the binary | `update`, then `stopped` | the SHA-256 of nca-linux-amd64 is not the one release.json names | 0.12 s | m2 got all 38,835,608 bytes; m1 and m3 asked for no binary |
| 5 binary cut to half | `update`, then `stopped` | nca-linux-amd64 at the source has 19417804 bytes and release.json names 38835608 | 0.12 s | m2 took 131,072 bytes; m1 and m3 asked for no binary |
| 6a version 1.2.4 | `refused` | release 1.2.4 is not higher than nca 1.2.5, which runs here | 0.12 s | `release.json`, `.sig` |
| 6b version 1.2.5 | `up_to_date` | the cluster is up to date: every machine runs nca 1.2.5, the version the source offers | 0.12 s | `release.json`, `.sig` |
| 7 `updates_from` `1.2.4` | `refused` | release 1.2.6 can't take over from nca 1.2.5: its updates_from lists 1.2.4 | 0.17 s | `release.json`, `.sig` |
| 8 redirect to another host | `refused` | the source redirects release.json to another host (172.31.203.41), which is not followed | 0.22 s | 302; no machine reached the other host |
| 9 `release.json` of 100 MiB | `refused` | release.json at the source is larger than 65536 bytes | 0.03 s | 131,072 of 104,857,600 bytes |

As in the first check, in cases 4 and 5 `last_check.message` still says "nca 1.2.6 is a newer release; the
cluster moves to it"; the refusal is in the machine's `reason` and in `reason`. The first machine to move
was `m2` here (`m1` in the first check).

Case 9, memory of the daemon, peak reset just before the call:

| Machine | RSS before | RSS after | Peak |
|---|---|---|---|
| m1 (did the check) | 82,378,752 | 82,403,328 | 82,403,328 |
| m2 | 79,740,928 | 79,740,928 | 79,740,928 |
| m3 | 76,337,152 | 76,337,152 | 76,337,152 |

### The search

| Where | Result |
|---|---|
| `docs/api/v3.md` | `GET /v3/update`; `POST /v3/update:start` takes nothing or `{}`; `updates` has `automatic` and `source` only. New since the first check: `/v3/links`, whose `POST` takes `token`, a website's address, secret code and scope; none of it is a release key |
| `nca --help`, every command and subcommand on a machine (104, before 101) | `nca update` and `update status` take `--json` and `--context` only. Other matches: `--restore-authority-sha256`, `--token-stdin`, `--api-key-stdin`, `--force` of `machine remove` and `cert remove`, the link token of `nca setup [TOKEN]`, `nca token` |
| Hidden `nca update-guard --data-dir DIR` and `nca daemon --config PATH` | No key, signature or flag. No field of the daemon's configuration (`NodeConfig`, `daemon/src/lib.rs:322`) adds a key or skips a check |
| SDK public names (586, before 572) | `UpdateCollection.status()` and `.start()` take nothing; `Updates(automatic, source)`; new `LinkCollection.list()` and `.remove(id)`; `webhook.verify` checks webhooks, not releases |
| Environment and options in `daemon/src/update/` | No environment variable. `source.rs:70` reads `allow_loopback_webhooks` (which address a source may have) |
| Keys | `release.rs:16`, compiled in; `Release::verified` is called at `cluster.rs:58` and, on every machine, `machine.rs:772` |

### Control

A without the signature check, case 1: all 3 machines installed B (1.2.6), `update.finished` arrived, each
daemon restarted, and `evaluate.py` reported `NOT MET` for `binary`, `process`, `status`, `event`, `no_move`
and `version`, the six fixed beforehand.

### Seen on the way

- `m2` still holds `/var/lib/nca/update/failed.json` (case 5) after the good update, as `m1` did in the
  first check.
- `m2` logged once `pod interface guard incomplete; retried every pass ... container ... is not running`.
- Under load `m1` logged many `failed to send a heartbeat` warnings, and at 11:56:38 `a quorum acknowledges
  this leader again` after 3.2 s without. No leader change followed.
- The probe app's pods are capped at 0.05 of a core and were throttled (3 to 9 of 5 to 21 periods in the
  snapshots); every deploy became Ready.

### Not covered

- As in the first check: cases 5 and 9 were refused from the length the source announced (`source.rs:167`,
  `source.rs:109`); a source that announces none was not run. Only `updates.start()`; no daily check, no
  worker, no arm64, not the default GitHub source, not the real signing key.
- The unknown-field refusal of the two request types was read, not sent.
- The findings by reading of the first check were not run here either. The lines they rest on are still in
  F: `machine.rs:484` and `:501` compare a swap's label with the running version only.

### Run it again

```bash
H=docs/testing/1.2.4/daemon/helpers/VUPD-003/final
S=docs/testing/1.2.4/daemon/helpers/shared/final
bash $H/make_cases.sh                                   # needs ~/nca127/rel/updF and the test key
bash $H/run.sh main OUT                                 # about 11 minutes
python3 -I $H/evaluate.py OUT ~/nca127/rel/f-u3/cases --good
FAST=1 bash $S/releases.sh build ~/nca127/rel/f-u3/A-nosig A $PWD/$H/control-no-signature.patch
bash $H/run.sh control OUT2 ~/nca127/rel/f-u3/A-nosig   # about 3 minutes
python3 -I $H/evaluate.py OUT2 ~/nca127/rel/f-u3/cases --cases c1
```

Raw records are in [assets/VUPD-003/final](assets/VUPD-003/final). Journals and timelines are compressed:
`gunzip` a copy before `evaluate.py`, which then gives the same judgement (`not met: 0`, control `not met: 6`).
