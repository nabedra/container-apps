# IDM-001 on 1.2.5: what is expected, fixed before the first run

Record: `docs/testing/daemon/rubrics/idempotency.csv`, row IDM-001, as it reads today ("nca setup run twice changes
nothing"). Product: `release/1.2.5` at `5b6b96b6`, release build `~/nca127/rel/nca-125-5b6b96b6`. Check: `check.py` in
this directory, started by `run.sh product` and `run.sh control`. Nothing below is changed after a result is seen.

## Fixture, and what it is not

The record says "Install smoke on a GitHub-hosted Ubuntu runner with real systemd". **This check does not run there**
(testers do not dispatch workflows). It runs on the machine containers of `helpers/shared/cluster.sh`: Debian trixie in
a privileged Docker container with systemd as PID 1, its own Docker Engine, 4 CPUs, 4 GiB, on WSL Ubuntu. So the words
"GitHub-hosted Ubuntu runner" are reported as not observed. There is no `sudo` in the image: commands run as root
(`docker exec`), which is what `sudo` gives.

- `m1`: a bare machine, then `nca setup` (no option). Steps (1) to (3) of the record happen while it is the only machine.
- `m2`: `nca join`, worker, label `idm=m2`. `m3`: `nca join`, controller, label `idm=m3`.
- Apps (busybox web server): `web` scale 2 (deployed while `m1` is alone); after the joins `webw` scale 2 bound to `m2`
  and `webc` scale 2 bound to `m3`.

## Order

1. `m1`: `nca setup`; settle 60 s; edit `housekeeping_interval` (+1 s); record SHA-256 of unit and config and
   `systemctl show -p MainPID nca`. Control window (W, nothing done). Run 2 of `nca setup`; wait W.
2. `web` scale 2 ready; settle 30 s; edit `resync_interval` (+1 s). Control window. Run 3; wait W.
3. Joins, `webw`, `webc`, settle 60 s. Control window. On `m2` then `m3`: edit `housekeeping_interval`, `nca setup`, wait W;
   edit `resync_interval`, `nca setup`, wait W.
4. `m1`: edit `reschedule_delay` (+1 s), run 4 of `nca setup`, wait W.
5. Recorded, not judged: `m2` with its daemon stopped, `nca setup`, wait W.

W = 90 s, longer than the daemon's own 60 s periods.

## What is read before and after each run, and what "equal" means

| # | Sentence of the record | Expected |
|---|---|---|
| E1 | "exits 0" | exit status 0 |
| E2 | "says which cluster" / "names the cluster" | stdout holds the cluster's id (the `cluster_id` of `local.db`, equal to what `m1` was given at setup) and its name `"m1"` (the host name of `m1`) |
| E3 | "exactly one systemd unit `nca.service`", "`systemctl list-unit-files 'nca*'` lists one unit" | that command prints exactly one line, for `nca.service`, before and after; the files named `nca*` under `/etc/systemd`, `/usr/lib/systemd`, `/run/systemd` are the same list |
| E4 | "byte-identical to the first" | SHA-256, mode, owner of `/etc/systemd/system/nca.service` equal to before the run and to the one recorded after the first run (`nca setup` or `nca join`). Inode and mtime reported |
| E5 | "keeps `config.json` as it is, including an operator's edits" | SHA-256, mode, owner equal before and after; every edited timer still has the edited value. Inode, size, mtime reported |
| E6 | "not restarted: its main PID stays the same" | `MainPID` equal and not 0. Also process start time (field 22 of `/proc/PID/stat`), `InvocationID`, `NRestarts`, `ExecMainStartTimestampMonotonic` equal |
| E7 | "cluster id, machine id, address block" | `cluster_id`, `machine_id`, `block` of the `identity` table of `local.db` equal (also `install_id`, `advertise`) |
| E8 | "certificates under `/var/lib/nca/tls/`" | names, mode, SHA-256 of every file there equal. In 1.2 most certificates and keys live in `local.db`, so also equal: SHA-256 (taken on the machine, the values never leave it; the first 16 hex digits are kept, as this repository is public) of `cert.pem`, `key.pem`, `ca.pem`, `ca.key`, `worker_ca.pem`, `worker_ca.key`, `data_key`, `worker_secret_cache_key` as present, every `*.pem/*.crt/*.key` file under `/var/lib/nca`, and the certificate the machine presents on port 7400 |
| E9 | "every running `nca` container (id and start time)" | the set of all containers of the machine's Docker (full id, name, status, StartedAt, Pid, RestartCount) equal, none added or missing |
| E10 | "no machine record ... added" | `GET /v3/machines` (id, role, state, address) equal; rows of table `machine` of `state.db` on `m1` equal in id, install id, state, joined, block (`changed_at` reported) |
| E11 | "no ... event is added to the cluster", "the event count unchanged" | the list of all committed events (`GET /v3/events`, paged to the end) is the same before the run and W after it. Also the machine's own daemon events (`nca events --daemon`). Events added in a control window are reported beside it; they do not turn a difference in a run's window into equality |
| E12 | "A third and any later run behave the same" | E1 to E11 on runs 3 and 4 of `m1` and on both runs of `m2` and `m3` |
| E13 | "with the same binary at the same path" | SHA-256 of `/usr/local/bin/nca` equal to the build's at every read |

The `nca` containers of E9 include the proxy's (`nca-caddy`, `nca-caddy-dns`) and the apps'. Before step 2's window and the
joined machines' windows each target machine must hold its two app instances, running; otherwise that is reported.

## Negative control

"A build whose setup rewrites `config.json` with defaults fails step 2." `control.patch`: in `cli/setup.rs`, the path
`nca setup` takes on a machine in a cluster (`resume`) first writes `NodeConfig::default()` over `/etc/nca/config.json`
(the daemon is running, so this path calls no `install_async`; a patch there would not be reached). Built with
`~/nca127/bin/build 5b6b96b6 ... control.patch`. Run on one fresh machine: `nca setup`, settle, edit, record, `nca setup`,
wait W. Expected: E5 false (the config hash changes and the edited timer is back at its default), E1 to E4 and E6 still
true. If E5 holds for the control, the control has failed and the check proves nothing about E5.

## Times

Nothing in the record is bounded in time. `uptime` is recorded at the start and end of each part and the seconds of
each command are reported as observed, not judged.
