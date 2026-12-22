# VUPD-002: expectations, fixed before the first run

Record: `docs/testing/1.2.4/daemon/rubrics/self_update.csv`, VUPD-002. Product under test: `release/1.2.4` at
`12af2d56`. Nothing here is loosened after a result is seen.

## Readings fixed by the orchestrator

- "Release A", "B", "C" are builds of the commit under test with the test key; B and C differ from A only in
  the version.
- A request answered 200 within 2 s counts as answered (no request client runs in this record).
- VUPD-002 is the one record where the cluster is not brought up with `--manual`.
- Part 1 runs the build as shipped (`~/nca127/rel/nca-12af2d56`: real key, default source, no `Updates`
  declared, `up --no-updates`). The default source is on github.com; a check that falls inside the run asks it
  and finds no release, which is expected. Clusters of one machine are enough for the pairs: the 3-machine
  cluster and five 1-machine clusters, paired in the order created, each pair created within the same minute.
  One pair more than 10 minutes apart is enough; no further clusters once a pair shows it.
- Part 2: a cluster that moved to an unpatched B checks once a day and could not install C within 10 minutes,
  so the two sentences of the record cannot both hold as written. A, B and C of part 2 all carry the same
  one-constant patch (`CHECK_INTERVAL` 60 s, `interval60.patch`) and nothing else differs from the shared A, B
  and C. Three builds, plus the control (A with the 60 s patch and the periodic check removed,
  `noperiodic60.patch`).
- "Within 10 s of the time the status named": the `next_check` read from the status before each check, compared
  with the access log's time of the `release.json` request.
- "One request per interval": over at least 5 consecutive intervals with nothing new published.

## Fixture

- The shared fixture of `helpers/shared`, unchanged. Clusters of 3 Docker machines that are all controllers
  (`--controllers 3 --workers 0`); 1-machine clusters for the pairs (`--controllers 1 --workers 0`).
- Releases signed with the test key: `release-A60` (1.2.4, `updates_from` none), `release-B60` (1.2.5, from
  1.2.4), `release-C60` (1.2.6, from 1.2.5).
- Three runs of part 2 on separate clusters: `main.sh` (nca-u2: B, C, interval timing), `outage.sh` (nca-u2b:
  source stopped, then `automatic=False`), `control.sh` (nca-u2c).

## Definitions

- "A machine runs release X": the file `/usr/local/bin/nca` and the executable of the running daemon
  (`/proc/<MainPID>/exe`) both have the SHA-256 of X, and the unit is `active`.
- "Installed within N minutes of being published": the first poll (every 5 s) at which all 3 machines run X,
  minus the time of the source's `published` line.
- "No machine changes": installed SHA-256, running SHA-256 and main PID of every machine are the same at the
  start and the end of the window.
- "Cluster created": the timestamp of the cluster's `cluster.initialised` event.
- "Created in the same minute": the two creation times differ by less than 60 s.
- "Next-check times more than 10 minutes apart": as times of day, so the shorter way round 24 h
  (`min(d, 86400 - d)`) is over 600 s. Stricter than the difference of the two timestamps.
- "A request at the source": a `start` line of the access log. "One request for `release.json`": a `start`
  line with path `/release.json` (the request for `release.json.sig` is not counted).
- "The time the status named" for a request at time t: `next_check` of the last status read that was made
  before t.

## Expectations

| Id | Sentence of the record | Observed true only when |
|---|---|---|
| E1 | Part 1: daily update on, default source, next check at most 24 h after creation | On the fresh 3-machine cluster of the shipped build: 3 machines on 1.2.4; `automatic` true; `source` = `https://github.com/nabedra/container-apps/releases/latest/download`; `next_check` not null, later than the time it was read, and at most 86,400 s after the cluster was created |
| E2 | Two clusters created in the same minute more than 10 minutes apart in one of three pairs | At least one pair created less than 60 s apart has next-check times of day more than 600 s apart |
| E3 | B published is installed on all 3 machines within 10 minutes, with no API call after the cluster is created | All 3 machines run B within 600 s of the publish; `main.sh` makes no API call between the end of `up` and the end of the C window (it looks at the machines with `docker exec` and at the access log only); read afterwards, the events hold `update.started` and `update.finished` for 1.2.5 |
| E4 | C is installed the same way | All 3 machines run C within 600 s of the publish, again with no API call; read afterwards: every machine 1.2.6, state `idle`, no target |
| E5 | One request per interval, within 10 s of the time named | Over at least 5 consecutive intervals with nothing new published (status read every 1 s): every named time has exactly one `release.json` request, the request is within 10 s of it, and there is no other `release.json` request in the window. Every other `release.json` request of the run is listed |
| E6 | Source stopped for 3 intervals | Stopped at least 180 s with B published meanwhile. At least 3 scheduled checks while stopped, each with `last_check.result` `unreachable`, a non-empty message, and a `next_check` that is not null, in the future and at most 60 s after `last_check.at`; `state` `idle`, no target; no machine changes |
| E7 | The first check after the source returns installs the release | The first `release.json` request at the source after it listens again is within 10 s of the time named, `update.started` follows it within 30 s (no earlier one for 1.2.5), and all 3 machines run B within 600 s of the return. No call to `start` |
| E8 | After `Updates(automatic=False)` a newer release is not installed for 5 intervals and there is no request | C published after the declaration returned; for at least 300 s from the publish: no request of any path from a machine, no machine changes; the status says `automatic` false and `next_check` null |
| E9 | `cluster.updates.start()` then installs it | The call answers, and all 3 machines run C within 600 s of it |
| E10 | Control: without the periodic check, B is not installed within 10 minutes | With `noperiodic60.patch`: 600 s after B was published all 3 machines still run A, and the source got no `release.json` request. Then, to show the release itself was installable, one `cluster.updates.start()` installs B within 600 s (not a sentence of the record) |

## Running it

One run of each script. A part is run again only for a fault of this harness, once, and said so.
