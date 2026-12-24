# IDM-001 on a GitHub-hosted runner: what is expected, fixed before the first dispatch

Record: `docs/testing/daemon/rubrics/idempotency.csv`, row IDM-001, as it reads today. Product: `release/1.2.5` at
`3b5e15ad`; the run builds this branch, which differs from it in `docs/` only (printed by the run). The first check
([`../EXPECTED.md`](../EXPECTED.md)) ran on machine containers and left "Install smoke on a GitHub-hosted Ubuntu runner
with real systemd" unobserved. This is the rest of that check. Its expectations E1 to E13 and its meaning of "equal"
(its table) hold unchanged; nothing below is changed after a result is seen.

## What the runner changes

| First check | On the runner |
|---|---|
| `m1` is a Debian machine container, commands run as root with `docker exec` | `m1` is the runner itself (`ubuntu-latest`, real systemd), commands run with `sudo`; the first and every later setup is `sudo nca setup` with no option |
| E2 expects the cluster name `"m1"` | the runner's host name (`/proc/sys/kernel/hostname`), for the same reason: it is the default name |
| app image from the fixture's registry | busybox from a registry container on `127.0.0.1:5000` of the runner. It is on the same Docker, so E9 also holds it unchanged |
| `m2`, `m3` joined, `webw`, `webc` | **not run**: no sentence of the pass criteria names a second machine. The specification's sentences for a machine that came in by `nca join` are not observed here |
| run 4 of `m1` after the joins | run 4 right after run 3, after editing `reschedule_delay` |
| daemon stopped on `m2`, recorded | daemon stopped on the runner, recorded, not judged |
| control on a fresh machine container | control on a runner of its own (its own dispatch), built there from `control.patch` |
| `control.patch` for `5b6b96b6` | the same lines at the start of `resume`, against `3b5e15ad` (`resume` has another signature there) |

Programs the daemon needs and the check reads with (`wg`, `nft`, `ip`, `sqlite3`, `openssl`) are installed with `apt-get`
when the image has none of them; which ones is printed.

## Order

1. State of the runner before (no `nca` unit, directory or container expected). `sudo nca setup`; settle 60 s; edit
   `housekeeping_interval` (+1 s). Record, with the record's own commands, `sha256sum` of the unit and the config,
   `systemctl show -p MainPID nca`, `systemctl list-unit-files 'nca*'`. Control window c0 (nothing done, W). Run 2; wait W.
2. `web` scale 2 ready; settle 30 s; edit `resync_interval` (+1 s). Control window c1. Run 3; wait W.
3. Edit `reschedule_delay` (+1 s). Run 4; wait W.
4. Recorded, not judged: `systemctl stop nca`, `sudo nca setup`, wait W.

W = 90 s. The same three record commands are run again W after each of the runs 2, 3 and 4.

## Added to what is recorded

What `systemctl list-unit-files 'nca*'` prints after the first and after the second `sudo nca setup` is reported as
printed. E3 still expects one unit, `nca.service`. A second unit, such as `nca-update-guard.service` of 1.2.4, would
make E3 false and is reported as it is.

## Negative control

"A build whose setup rewrites `config.json` with defaults fails step 2." Expected: `sudo nca setup`, settle, edit, record,
`sudo nca setup`, wait W; E5 false (the hash of the config changes and `housekeeping_interval` is back at its default);
E1 to E4 and E6 true. If E5 holds, the control has failed.

## Times

Nothing in the record is bounded in time. `uptime` is recorded at the start and end of each part.
