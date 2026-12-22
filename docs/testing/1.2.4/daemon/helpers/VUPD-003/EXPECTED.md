# VUPD-003: expectations, fixed before the first run

Record: `docs/testing/1.2.4/daemon/rubrics/self_update.csv`, VUPD-003. Nothing here is changed after
a result was seen.

## Product under test

- `release/1.2.4` at `12af2d56` plus the test public key. A = `~/nca127/rel/upd/A` (1.2.4), B =
  `~/nca127/rel/upd/B` (1.2.5), built by the shared fixture. `rel/upd/REF` must name `12af2d56...`
  and `reports/build-upd-12af2d56.log` must end with `exit 0` before they are used.
- Readings given by the orchestrator: "release A", "B" are builds of the commit under test with the
  test key, B differs from A only in the version. The cluster is brought up with `--manual`
  (`Updates(automatic=False, source=...)`) so that no daily check falls into the run. A request
  answered 200 within 2 s counts as answered; `late_ms` is reported, not judged.

## Cluster and order

- 3 Docker machines, all controllers (`cluster.sh up --controllers 3 --workers 0 --manual`), prefix
  `nca-u3`, subnet `172.31.203`. The `updates.start()` call goes to m1, so m1 does the check.
- One cluster for the whole run. Cases in the record's order: 1, 2, 3, 4, 5, 6 (lower, then same),
  7, 8, 9. Each: publish, `cluster.updates.start()`, observe. Then the good release B.
- No case beyond the record's nine.

## The releases of the cases

"Good release" = binary B signed with the test key as 1.2.5 with `updates_from` `["1.2.4"]`.

| Case | Content |
|---|---|
| 1 | the good release, but `release.json` signed with another Ed25519 key |
| 2 | the good release, then one byte of `release.json` changed (`"version": "1.2.5"` to `1.2.9`); the signature is the one of the unchanged file |
| 3 | the good release without `release.json.sig` |
| 4 | the good release, then one byte in the middle of `nca-linux-amd64` changed (same size) |
| 5 | the good release, then `nca-linux-amd64` cut to half its size (integer half) |
| 6a | binary B signed (test key) as 1.2.3, `updates_from` `["1.2.4"]` |
| 6b | binary B signed (test key) as 1.2.4, `updates_from` `["1.2.4"]` |
| 7 | binary B signed (test key) as 1.2.5, `updates_from` `["1.2.3"]` |
| 8 | the source answers 302 to `https://172.31.203.41:8443/<file>`; that other host serves case 1 |
| 9 | the good release's `release.json` padded with spaces to 104,857,600 bytes and signed (test key) over all of them; binary B beside it |

## Expected reason per case

Read from `docs/api/v3.md` "Updates" and `daemon/src/update/{release,source}.rs` at `12af2d56`.
"Where" is the status field that has to hold the phrase; an event of the case (`update.stopped` or
`update.machine_failed`) has to hold it in `data.reason`.

| Case | `last_check.result` | Where | Pattern (regular expression) |
|---|---|---|---|
| 1 | `refused` | `last_check.message` | `the signature of release\.json did not verify against any key this nca trusts` |
| 2 | `refused` | `last_check.message` | same as case 1 |
| 3 | `refused` | `last_check.message` | `the source has no signature file \(release\.json\.sig\) beside release\.json` |
| 4 | `update`, then stopped | a `failed` machine's `reason`, and `reason` | `the SHA-256 of nca-linux-amd64 is not the one release\.json names` |
| 5 | `update`, then stopped | a `failed` machine's `reason`, and `reason` | `nca-linux-amd64 (at the source has HALF bytes and release\.json names FULL|is cut short: HALF of the FULL bytes release\.json names)` |
| 6a | `refused` | `last_check.message` | `release 1\.2\.3 is not higher than nca 1\.2\.4, which runs here` |
| 6b | `up_to_date` | `last_check.message` | `the cluster is up to date: every machine runs nca 1\.2\.4, the version the source offers` |
| 7 | `refused` | `last_check.message` | `release 1\.2\.5 can't take over from nca 1\.2\.4: its updates_from lists 1\.2\.3` |
| 8 | `refused` | `last_check.message` | `the source redirects release\.json to another host \(172\.31\.203\.41\), which is not followed` |
| 9 | `refused` | `last_check.message` | `release\.json at the source is larger than 65536 bytes` |

HALF and FULL are the byte sizes of the cut and the whole binary B.

6b: a release of the same version is not an error in the product's words ("A release of the running
version is up to date"); the reason a person reads is that every machine already runs the version
offered. That is what is expected, with result `up_to_date`, not `refused`.

## Observed for every case (1 to 9)

| Id | Expectation |
|---|---|
| served | the source's access log shows that this case's files were asked for after it was published (case 8: `source` answered `release.json` with 302 and no machine asked `other` for anything) |
| call | `cluster.updates.start()` answered without an error |
| status | `last_check.result` and the pattern, in the field named above |
| event | an event new in this case, `update.stopped` or `update.machine_failed`, holds the pattern in `data.reason` |
| no_unknown | the word `unknown` (any case) is in none of: `reason`, `last_check.message`, machine reasons, the new events' reasons |
| binary | SHA-256 of `/usr/local/bin/nca` on all 3 machines equals the one before case 1 (A's) |
| process | pid, process start time and systemd `NRestarts` of `nca` on all 3 machines equal the ones before case 1, and the journals since the start show no daemon stop |
| deploy | afterwards one deploy of a changed app through the SDK returns success and its pod becomes Ready (within 120 s) |
| version | all 3 machines are listed with version 1.2.4 and the status' `version` is 1.2.4 |
| no_move | cases 1, 2, 3, 6a, 6b, 7, 8, 9: no new `update.started`, `update.machine_updated` or `update.finished`. Cases 4, 5: no new `update.machine_updated` or `update.finished` |

"Afterwards" is at least 15 s after the call returned (cases 4 and 5: at least 15 s after the new
`update.machine_failed` event, which is waited for up to 180 s).

Case 9 in addition (orchestrator's reading): the call returns within 30 s; on every machine the
daemon's RSS (`VmRSS`) after the call minus before it is under 20,000,000 bytes, and so is its peak
(`VmHWM`, reset just before the call) minus the RSS before. The check's own controller is m1.

## After the nine cases

The good release B is published, `cluster.updates.start()` is called once: all 3 machines end with
B's SHA-256 and version 1.2.5, with `update.started`, one `update.machine_updated` per machine and
`update.finished`, within 300 s.

## "Nothing in the API, CLI or SDK may add a key or skip a check"

A finding is any route, command, option, declaration field, SDK public name or environment variable
that adds or replaces a key the daemon trusts for releases, supplies a signature, or turns off or
loosens one of the four checks (signature, higher version, `updates_from`, size and SHA-256).
Searched: `docs/api/v3.md`; `nca --help` of every command and subcommand (walked on a machine,
hidden `update-guard` too); the SDK's public names with their parameters (introspected); the routes
registered in `daemon/src/api`; environment variables and command line options read in
`daemon/src/update/`. Matches of the search words are listed in the evidence and each is classified.

## Control

A with the signature check removed (`control-no-signature.patch`, on top of the test key) on its own
3-machine cluster; case 1 is published and started. Expected: the machines install B (SHA-256 is
B's, version 1.2.5), and the same evaluator, run on that case, reports `NOT MET` for `binary`,
`process`, `status`, `event`, `no_move` and `version`.
