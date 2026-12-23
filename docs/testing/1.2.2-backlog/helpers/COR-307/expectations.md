# COR-307 expectations, fixed before any run

## The pass criteria, sentence by sentence

1. "In-process cluster, simulated, 6 machines in 3 zones (2 per zone), 20 seeds with random free room."
2. Spread: "an app of 3 pods lands one per zone;"
3. "6 pods land one per machine;"
4. "4 pods land 2, 1, 1 over the zones and never 2 on one machine while another machine without a pod of the app had room;"
5. "with zone a of three machines and zone b of one machine, 2 pods land in two different zones"
6. "and 4 pods land one per machine (3 in zone a, 1 in zone b, never 2 and 2);"
7. "if one zone is full the pods still run (none pending while a machine fits)."
8. Pack: "with two machines tied on app count and on the app's pods in their zone, the one with strictly less remaining CPU and memory is chosen in every seed;"
9. "a second app's pod chooses the fullest machine, not the emptiest."
10. "Labels set on half the machines change no placement."
11. "Re-running a seed gives identical placements."
12. "Pass: zero violations over at least 1000 placements."
13. "Live run on 3 Docker machines: 6 small pods land 2, 2, 2."
14. "Negative control: a build scoring emptiest first for pack must fail the pack check;"
15. "a build that balances zones before machines must fail the 4-pod case of the unequal zones;"
16. "a build with no zone preference must fail the 2-pod case."
17. "Also, with no zones: 3 and 7 machines, 1,000 seeds each with random free capacity, several apps and 1 to 20 pods per app: whenever every eligible machine had room the per-machine counts of an app differ by at most 1,"
18. "and among the machines holding the fewest pods of the app the chosen one is the fullest that fits."
19. "Live: three small apps of `scale=1` deployed one after another land on the same VM while it has room."
20. "Evidence: commit hash, seeds, placement tables, run log."

## How the record is read on 1.2

| The record says | Read as | Where it comes from |
|---|---|---|
| In-process cluster, simulated | A live cluster of Docker machines (systemd containers, each 2 CPUs, 3 GiB and its own Docker), machine state on a tmpfs | the reading used in this backlog; no reading table covers it |
| 6 machines in 3 zones, zone a of three and zone b of one | The zone a machine reports comes from its cloud instance metadata. A fake metadata service on the cluster's network (`imds.py`, named by `metadata_url` of `/etc/nca/config.json`) serves a zone per machine address; the daemons are restarted to read it. The zones the API then reports are recorded and checked | no table covers it |
| no zones | The fake service answers no zone, and `GET /v3/machines` reports `zone: null` | |
| random free room / free capacity | One filler app per machine, pinned there with `requires`, reserving a random amount. Its image cannot be pulled (its layer is removed from the registry), so it reserves room and runs nothing | no table covers it |
| a pod of an app | An `App` with `port=None`; `cpu` is `reserved_cpu` | table |
| small pods | `reserved_cpu` of 5 to 20 millicores and `reserved_memory` of 6 to 24 MiB. `max_cpu` is 1 and `max_memory` 64 MiB, because a container does not start under a limit that small; the reservation is what places a pod | |
| "the fullest (least remaining allocatable room)" | Every reservation (fillers and pods) is a whole number of units of 5 millicores and 6 MiB, and all machines have the same allocatable, so that the machine with less CPU left also has less memory left. The record does not say how to order two machines of which one has less CPU and the other less memory, so no such pair is made. The one exception is the narrow-margin case below, which moves both by 1 millicore and 1 MiB in the same direction | settled here |
| a placement | The `machine_id` of each pod in `GET /v3/apps/{id}/pods` | |
| seed | See below. The record's `NCA_FULL` has no meaning here | |
| VM | A machine container | |

## The seeds

Each seed is `random.Random("COR-307/<phase>/<seed>")`.

- `n3`, `n7` (3 and 7 machines, no zones; seeds 1 to 1000 each): a random used amount per machine, then 2 to 4 apps, each with 1 to 20 pods of one random size (1 to 4 units), deployed one after another. Every app deploy is judged from the state read just before it. One seed in four is "tight": each machine keeps only 0 to 60 units free. Then everything of the seed is removed and the machines read as empty before the next seed.
- `z31` (zone a: m1, m2, m3; zone b: m4; seeds 1 to 20): random used amounts; then, each from the same state, one app of 2 pods (`D2`) and one app of 4 pods (`D4`).
- `z6` (zones a: m1, m2; b: m3, m4; c: m5, m6; seeds 1 to 20): random used amounts; then, each from the same state, `C3` (3 pods), `C6` (6 pods), `C4` (4 pods), `PK` (app P of 1 pod, then app Q of 1 pod), `NARROW`, `MIX` (3 apps of 8 to 20 pods, one after another) and `FZ` (both machines of a random zone filled completely, then an app of 5 to 16 pods, waited until all run).
- Each `z31` and `z6` seed is run three times, with the same app ids: `A`; `B`, the same again (re-run); `C`, with the label `tier=gold` set on a random half of the machines.
- The placements counted towards "at least 1000" are those of run `A` of `z31` and `z6` only (about 1,400). Runs `B` and `C`, and the `n3` and `n7` placements, are reported separately.

`NARROW` is a second reading of sentence 8, at the smallest margin: two random machines, both without a pod of the new app and with zone count 0; A has 1 millicore and 1 MiB less left than B, and B holds 40 small pods of another app more than A. The other machines are emptier. The record says the one with strictly less remaining CPU and memory is chosen, so the pod of a new app must land on A. It is reported apart from `PK`.

## The oracle (`oracle.py`, written from the record's sentences only)

For one pod: of the machines that fit, those with the fewest pods of the app; of these, those whose zone holds the fewest pods of the app (a machine without a zone is its own domain); of these, one that no other has less remaining CPU and memory than. No machine fits: the pod stays pending. Ties are all followed, so for an app of n identical pods the oracle gives the set of legal per-machine counts, which the observed counts must be in. Labels and cloud type are not inputs.

A step violates when the observed counts are not in that set, or when the sentence of the case does not hold (sentences 2 to 9 and 17), checked on their own.

Sentence 17's "every eligible machine had room" is read as: before the deploy every machine could hold ceil(n / machines) pods of the app.

Sentence 11 and 10 are read per pod: the slot of each app is on the same machine in runs A, B and C. Whether the per-machine counts are the same is reported too.

## Live part (3 machines, no zones, empty cluster, real images)

- `L1`: one app of 6 pods, all ready: each machine holds 2 (API and each machine's `docker ps`).
- `L2`: three apps of `scale=1`, each deployed after the one before is ready: all three pods on one machine (API and `docker ps`).

## Negative controls (daemon builds, one line each, `*.patch`)

- `emptiest-first.patch`, on the `z6` topology, cases `PK` and `NARROW`, run `A`: `PK` must fail.
- `zones-before-machines.patch`, on `z31`, case `D4`, run `A`: `D4` must fail.
- `no-zone-preference.patch`, on `z31`, case `D2`, run `A`: `D2` must fail.

Run with the same check and the same seeds, each on its own new cluster.

## Rules of the run

- A call answered `503` that names no leader is sent again for up to 30 s, and counted.
- The counted run starts at a 1-minute load below 12, waiting up to 30 minutes. The record names no bound in time, so no timing is judged.
- A shake-out with one seed per phase runs first and is not counted.
- A wait that runs out (a pod that should have a machine has none after 20 s) is recorded as observed; a state that does not return to empty within 120 s stops the run.

## Round of 2026-12-23: changes, fixed before the counted run

The product is `backlog/1.2.2` at `c73230df`; PR #722 changed how the scheduler orders machines. Seeds, cases, `PK`, `NARROW`, `MIX`, `FZ`, the labels, the re-run and the live cases are as above, unchanged.

| Change | Why |
|---|---|
| `oracle.py`: of two machines of which one has less CPU left and the other less memory, the fuller has the smaller sum of the two, each as a share of the largest allocatable of the machines (`largest`). Strictly less of both still decides first. | The record gives no order for such a pair. `docs/api/v3.md`: "a pod goes to the one with the least CPU and memory left, whatever the machines' sizes". The comment on `Slot::room`: "CPU and memory, each as a share of the `largest` allocatable of the candidates". `analyze.py` counts apart every step in which the record alone would allow other counts (`two_dimensions_decided`); in the earlier cases there are none, because every reservation is a whole number of units on equal machines |
| New phase `sz`: machines m1 to m6 get 4, 3, 2, 2, 1, 1 CPUs and 6, 5, 4, 3, 2, 2 GiB (`docker update`, daemon restart; the API's allocatable is checked), no zones, 20 seeds (`COR-307/sz/<seed>`), runs `A` and `B` | The record defines the fullest machine by the room left, whatever its size; no case had machines of different sizes |
| `SZ`: W has strictly less CPU and memory left than every other machine; O is larger in both, has more left than W and a larger share of itself in use. A pod of a new app, then of a second one. Both must go to W | "the one with strictly less remaining CPU and memory is chosen in every seed"; a measure by share in use would choose another |
| `SZN`: the same with W 1 millicore and 1 to 3 MiB below O, and O holding 40 small pods more. The pod must go to W | the narrow margin, with sizes |
| `XC`: X has less CPU left than Y, Y less memory than X, both less of both than the others. By the shares of the largest, X is the fuller in odd seeds and Y in even ones. Counted apart from the record's cases | the pair the record does not order |
| The control `emptiest-first` also runs the `sz` phase (run `A`) | so that the new pack cases are shown to fail on it |
| The three `*.patch` files are cut again from `c73230df`, each still one line | the line they change was rewritten by PR #722 |
| `run.sh` takes `PHASES` and `RANGE`, so that the parts run at the same time, each on a GitHub runner of its own (`record.yml`): `live,z31,z6,sz`; `n3` seeds 1-500 and 501-1000; `n7` seeds 1-500 and 501-1000. Each seed starts from empty machines, so a range changes nothing in a seed | the whole record took 75 minutes on one cluster |
