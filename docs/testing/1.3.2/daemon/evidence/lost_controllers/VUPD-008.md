# VUPD-008: FAIL

On 2026-12-31 two judged rounds of 13 cases and a control were run, and each failed in one case. In the second, which is the last,
`change` failed in (3) and (4). After its restart the leader gave another controller its turn while a new one was still being added to
the voting group. The other 12 cases and the control showed what they should. In all 13 the update came to its end, or stopped where
it has to, without a person who puts a program on a machine. No request, deploy or data was lost.

[Outputs of the second round](assets/VUPD-008/round-2.txt.gz) ·
[Outputs of the first round](assets/VUPD-008/round-1.txt.gz) ·
[Journals of `change`, both rounds](assets/VUPD-008/change.txt.gz) ·
[Commands and cases](../../helpers/VUPD-008/README.md) ·
[Attempts](../../../ATTEMPTS.md)

## What ran

1.3.2 is the program of `release/1.3.2` at fb1c9b348 (daemon tree `72e874377b91`, SHA-256 `9ed4fd1ca67b316948bf6f2859b2ca32bf5c2047150e5a3df0876364c3bec196`). It moved to a second build of the
same source that calls itself 1.3.3 (`1e962fae28ef8c610c9e5cb92cf27a3501f393d76426dc9542687cfb9513ff4c`). In both only the release key was replaced by the run's own. Each case was a
cluster of its own, of three controllers and two workers as Docker containers with systemd, on a GitHub runner with 4 CPUs. It cost
nothing. The commit of the check is 82993bfde.

## The cases

The times are from the last command and from the loss to the end of the update.

| Case | What was done after the loss | Over after the last command | After the loss | Voters at the end | Run |
| --- | --- | ---: | ---: | --- | --- |
| `before` | Removed, a controller with the old version joined | 39 s | 258 s | 1, 3, 6 | [53040163079](https://github.com/nabedra/container-apps/actions/runs/53040163079) |
| `daily` | Removed, one with the new version joined | 29 s | 967 s | 1, 3, 6 | [53040160581](https://github.com/nabedra/container-apps/actions/runs/53040160581) |
| `none` | Nothing: worker 5 took the vote | 25 s after the vote | 394 s | 1, 2, 5 | [53040164860](https://github.com/nabedra/container-apps/actions/runs/53040164860) |
| `moving` | Removed, one with the old version joined, 4 minutes later `nca update` | 39 s | 552 s | 1, 3, 6 | [53040167335](https://github.com/nabedra/container-apps/actions/runs/53040167335) |
| `moving-one` | Removed, one with the old version joined | 32 s | 304 s | 1, 2, 6 | [53040170470](https://github.com/nabedra/container-apps/actions/runs/53040170470) |
| `kills` | Nothing: a worker took the vote | Stopped, as it has to be | - | 1, 3, 5 | [53040172046](https://github.com/nabedra/container-apps/actions/runs/53040172046) |
| `one` | Removed, one with the new version joined | 27 s | 240 s | 1, 3, 6 | [53040174134](https://github.com/nabedra/container-apps/actions/runs/53040174134) |
| `leader` | Removed, one with the old version joined | 31 s | 243 s | 2, 3, 6 | [53040176424](https://github.com/nabedra/container-apps/actions/runs/53040176424) |
| `two` | Removed, one with the new version joined | 2 s | 69 s | 1, 3, 6 | [53040179373](https://github.com/nabedra/container-apps/actions/runs/53040179373) |
| `worker` | Both removed, a worker joined | 0 s | 219 s | 1, 2, 3 | [53040180537](https://github.com/nabedra/container-apps/actions/runs/53040180537) |
| `remove-before` | Removed | 31 s | 247 s | 1, 3 | [53040183182](https://github.com/nabedra/container-apps/actions/runs/53040183182) |
| `remove-one` | Removed | 23 s | 235 s | 1, 3 | [53040185152](https://github.com/nabedra/container-apps/actions/runs/53040185152) |
| `change` | Removed, one with the old version joined | 42 s | 258 s | 1, 3, 6 | [53040187309](https://github.com/nabedra/container-apps/actions/runs/53040187309) |

In `two` the update ended before anybody acted, as the last controller already had its turn. So the lost machine was removed as soon as
that was seen, and not after 3.5 minutes.

## What was seen

| Sentence | Observed |
| --- | --- |
| (1) It ends by itself | In the table. The daily check started the update 1 s after its time. In `none` worker 5 voted 369 s after the loss |
| (1) `moving` | `stopped` in 273 of 273 answers in 3 minutes, no other machine got a turn, and `nca update` brought it to its end |
| (1) `kills` | One machine was lost. The update stopped 305 s after that, and a worker voted after 367 s. For 5 more minutes it stayed stopped (450 of 450 answers) and nobody got a turn. Then `nca update` was run, and the next controller was lost 7 s later |
| (2) Votes and tables | Exactly the controllers that were there vote, and all 115 tables are the same. The sixth machine got a snapshot in `daily`, `one` and `leader`, and none was refused |
| (3) Never at the same time | **FAIL in `change`**, see below. In the other cases no turn of a controller met a change of the voting group |
| (4) Always a majority | **FAIL in `change`**, 4.9 s where 3 s are allowed, see below. Else at most 3.7 s, in `leader` and `two` when the leader was lost, where 30 s are allowed |
| (5) Requests and deploys | 120,725 of 120,725 requests were answered, the slowest after 1.0 s. 1,211 of 1,211 deploys were accepted, the slowest after 3.6 s |
| (6) No pod restarts | None of the containers that nobody deployed, on the machines that stayed |
| (7) What the status says | The sentence below, in every answer of 12 cases. In `kills` it was there 154 s after the loss and in 1,011 of 1,015 answers of `GET /v3/cluster/status`. Nobody was asked to remove a controller that only restarted |
| (8) A machine that comes back | Removed: it doesn't get in again. Not removed: it moved too, has no vote, and the update was over after 8 s |

> the update waits for controller 0000000000000002, which is not reachable: start it again or, if it won't come back, let another
> controller join and remove it with `nca machine remove 0000000000000002 --force`

And in a stopped update:

> machine 0000000000000002 could not be updated: it was lost on its way to nca 1.3.3 and no reachable controller runs 1.3.3 yet:
> `nca update` tries again once the voting group is whole

**Control holds.** The published 1.3.1 as the old version waited 10 minutes after the last command and said nothing about it, in `before`
([53040189819](https://github.com/nabedra/container-apps/actions/runs/53040189819)) and in `remove-before` ([53040194623](https://github.com/nabedra/container-apps/actions/runs/53040194623)). In `before` the changed row and the container restarted by hand were both reported.

## What failed in `change`

[Run 53040187309](https://github.com/nabedra/container-apps/actions/runs/53040187309). The times are those of its journals, in UTC.

**(3) is the product's.** The tester restarted the leader, machine 1, while it added machine 6, as the case asks.

| Time | |
| --- | --- |
| 21:36:35.461 | Machine 1 begins to copy its state to machine 6. The change is under way from here |
| 21:36:35.739 | The tester restarts machine 1. It leads again at 35.837 |
| 21:36:36.255 | Machine 3 has been given its turn and downloads 1.3.3 |
| 21:36:41.916 | Machine 3 restarts, while only 1 and 3 vote |
| 21:36:42.842 | The voting group with machine 6 is confirmed |

So the leader, once it led again, did not hold the turn back for a copy that had begun before its restart. In this run the change was
confirmed all the same, and the update was over 42 s after the last command.

**The first round passed `change` without testing this.** There machine 3 had its turn 8 s before the copy began and was done 1 s before
it, so no other controller was waiting for a turn when the leader restarted. The runs don't say whether ed1da9183 does the same.

**(4) is probably the runner's.** For 4.9 s from 21:37:31 no controller heard a majority. The update had ended about 15 s before, and no
daemon was restarting. Machines 6 and 1 began an election at 34.093 and 34.491, and both went on in the same millisecond, 35.850, as if
the disk that they share had stood still. Five shorter gaps, of 1.0 to 2.9 s, came between 21:37:09 and 21:38:10. Deploys took up to 3.6 s
in that time, and all 1,584 requests were answered within 12 ms. In the other 12 cases only the loss of a leader left a gap. The run
recorded nothing about the disk, so this is not proven, and the record makes no exception for it.

## The first round

It ran on ed1da9183. In `kills`, `GET /v3/cluster/status` named the lost machine until the update stopped, 308 s after the loss. From
then until the worker voted, 61 s later, it said only `waiting for sustained loss or recovery`. That was 534 of 1,032 answers with the
sentence, where (7) asks for 19 of 20, so that round is a FAIL too ([53033606639](https://github.com/nabedra/container-apps/actions/runs/53033606639)). All other sentences were
observed. In the second round it was 1,011 of 1,015.

The set-up of `daily` also found that `nca uninstall --purge` left `/etc/nca` where `/var/lib/nca` is a mount point. That was repaired
too, and in the second round the strict set-up went through.
