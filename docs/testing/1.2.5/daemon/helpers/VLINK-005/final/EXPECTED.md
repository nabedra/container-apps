# VLINK-005 on the commit that ships: what is expected, fixed before the first dispatch

Record: `rubrics/cluster_link.csv`, VLINK-005. Product: `release/1.2.5` at `982a4fc9` (F). The check is the
committed one, [../EXPECTED.md](../EXPECTED.md) with [../check.py](../check.py) and
[../control.patch](../control.patch): its readings, fixture, app, preconditions, gate, scenarios, bounds and
control hold word for word. The whole check once (scenarios 1 to 5 on one cluster) and its control once.
Nothing below is changed after the first dispatch that injects a fault.

## Reading taken over

`docs/testing/1.2.5/READINGS.md`, VLINK-005: "no request to the app failed" is checked as written. One failed
request in a scenario makes the sentence false there, whatever its cause. What is recorded to explain a failure
decides nothing.

## The texts that differ

The specification says the pause grows "from 1 s to at most 30 s"; the pass criteria say "pauses between
attempts of 1 s to 31 s". Judged at 31 s, anything above 30 s reported (reading 4 of the first check).

## What differs from the committed check, because of where it runs

1. A GitHub-hosted `ubuntu-latest` runner through `record.yml` (4 CPUs) in place of the laptop. The wait for a
   1-minute load below 8 is against the runner's load.
2. The runner has no `~/nca127/bin/quiet` (the laptop's hold), no `/mnt/c` and possibly no `bc`: a `quiet` that
   returns at once is written, the directory is made, `bc` installed. No script of the check changes for it.
3. **The firmware is hidden in all five machines**, with a unit that does it again at every boot (scenario 5
   restarts three of them). The runner's firmware names Azure, so a daemon would ask the metadata address at
   every start; the machines of this record stand behind the firewall of VLINK-001 and are on no cloud
   (READINGS, VLINK-001; the laptop has no such firmware). What each daemon sees is recorded at the end.
4. The control is its own dispatch: the workflow builds F, the runner then builds F with `control.patch`, which
   applies with an offset of 38 lines and no change.

## What differs, to record more

- [check.py](check.py) imports the committed `check.py` and runs it unchanged, except that the request client is
  the one of the diagnosis run ([../diagnose/client.py](../diagnose/client.py): the same rate, 2 s timeout, pool,
  one connection per request and rule for a failed request; added: the header `X-Req`, the local port, the
  connect time, the failing step), and that the start and end of each scenario are written down.
- The recorders of the diagnosis run go with the client: each pod's CPU counters and listen drops once a second on
  `m4` and `m5`, the pods and the leader as `m1` lists them once a second (started again after `m1` restarts),
  packet captures on `m4` and `m5` (ports 80, 8080, 2053), `docker events`, the proxy's and DNS container's logs,
  the five journals, the runner's load once a second. [summary.py](summary.py) puts them side by side for each
  scenario and each failed request.
- [run.sh](run.sh) is `../run.sh` with the hidden firmware, the two files above and, as in the diagnosis run, a
  secret search that removes a file with a hit before it is uploaded.

The app is as `../EXPECTED.md` has it: 2 pods, `reserved_cpu` 0.05 and no `max_cpu` (a hard cap of 0.05 core).

## The rehearsal

`runner.sh rehearse` brings the cluster up, deploys, starts the client and the recorders, restarts the machine
`m1` once (to see that the firmware stays hidden and the pod list is recorded again) and collects. It runs no
scenario and injects none of the record's faults on a measured window. It is there so that a fault of this harness
is found before the one run. Its failed requests are reported.
