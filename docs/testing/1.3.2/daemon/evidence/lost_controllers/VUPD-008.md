# VUPD-008: FAIL

The verdict is that of the third and last round, on 2027-01-01 at 5d19a70d0. It failed in one sentence of one case: in `leader` one deploy
was not ready in time, (5). What had failed in the two rounds before passed. `change` ran five times, all five hit the moment that the
repair is for, and controller 3 got its turn only when the new voting group was confirmed.

| Round | Commit | Verdict | What failed |
| --- | --- | --- | --- |
| 1, 2026-12-31 | ed1da9183 | FAIL | (7) in `kills`: for 61 s the status did not name the lost machine |
| 2, 2026-12-31 | fb1c9b348 | FAIL | (3) in `change`: a controller got its turn while another was being added. (4) in `change`: 4.9 s without a majority |
| 3, 2027-01-01 | 5d19a70d0 | FAIL | (5) in `leader`: one deploy of 70 was not ready after 25 s and was then replaced by the next one |

[Outputs of the third round](assets/VUPD-008/round-3.txt.gz) ·
[Of the second](assets/VUPD-008/round-2.txt.gz) ·
[Of the first](assets/VUPD-008/round-1.txt.gz) ·
[Journals of `change`, rounds 1 and 2](assets/VUPD-008/change.txt.gz) ·
[Journals of `change` and deploys of `leader`, round 3](assets/VUPD-008/round-3-journals.txt.gz) ·
[Commands and cases](../../helpers/VUPD-008/README.md) ·
[Attempts](../../../ATTEMPTS.md)

## What ran in the third round

1.3.2 is the program of `release/1.3.2` at 5d19a70d0 (daemon tree `3a1765c3fc94`, SHA-256 `220da44b8594455511918b4ff0c29e52bf4932025b5515a02ef6a3e8a988236b`). It moved to a second build of the
same source that calls itself 1.3.3 (`f70b1ad79024cfb43976c68ff83d3f5a88cc730f136901352b8c4a4f04aef68a`). In both only the release key was replaced by the run's own. Each case was a
cluster of its own, of three controllers and two workers as Docker containers with systemd, on a GitHub runner with 4 CPUs. It cost
nothing. The commit of the check is a1079cebe.

## The cases

The times are from the last command and from the loss to the end of the update.

| Case | What was done after the loss | Over after the last command | After the loss | Voters at the end | Run |
| --- | --- | ---: | ---: | --- | --- |
| `before` | Removed, a controller with the old version joined | 41 s | 258 s | 1, 3, 6 | [53123195394](https://github.com/nabedra/container-apps/actions/runs/53123195394) |
| `daily` | Removed, one with the new version joined | 32 s | 841 s | 1, 3, 6 | [53123166937](https://github.com/nabedra/container-apps/actions/runs/53123166937) |
| `none` | Nothing: worker 5 took the vote | 31 s after the vote | 399 s | 1, 2, 5 | [53123182625](https://github.com/nabedra/container-apps/actions/runs/53123182625) |
| `moving` | Removed, one with the old version joined, 4 minutes later `nca update` | 41 s | 554 s | 1, 3, 6 | [53123180852](https://github.com/nabedra/container-apps/actions/runs/53123180852) |
| `moving-one` | Removed, one with the old version joined | 33 s | 306 s | 1, 2, 6 | [53123201197](https://github.com/nabedra/container-apps/actions/runs/53123201197) |
| `kills` | Nothing: a worker took the vote | Stopped, as it has to be | - | 1, 3, 5 | [53123178503](https://github.com/nabedra/container-apps/actions/runs/53123178503) |
| `one` | Removed, one with the new version joined | 27 s | 240 s | 1, 3, 6 | [53123199167](https://github.com/nabedra/container-apps/actions/runs/53123199167) |
| `leader` | Removed, one with the old version joined | 37 s | 249 s | 2, 3, 6 | [53123197171](https://github.com/nabedra/container-apps/actions/runs/53123197171) |
| `two` | Removed, one with the new version joined | 3 s | 63 s | 1, 3, 6 | [53123209120](https://github.com/nabedra/container-apps/actions/runs/53123209120) |
| `worker` | Both removed, a worker joined | 0 s | 220 s | 1, 2, 3 | [53123207369](https://github.com/nabedra/container-apps/actions/runs/53123207369) |
| `remove-before` | Removed | 32 s | 247 s | 1, 3 | [53123203421](https://github.com/nabedra/container-apps/actions/runs/53123203421) |
| `remove-one` | Removed | 23 s | 234 s | 1, 3 | [53123205337](https://github.com/nabedra/container-apps/actions/runs/53123205337) |
| `change 1` | Removed, one with the old version joined | 42 s | 261 s | 1, 3, 6 | [53123170164](https://github.com/nabedra/container-apps/actions/runs/53123170164) |
| `change 2` | Removed, one with the old version joined | 40 s | 258 s | 1, 3, 6 | [53123171799](https://github.com/nabedra/container-apps/actions/runs/53123171799) |
| `change 3` | Removed, one with the old version joined | 42 s | 260 s | 1, 3, 6 | [53123173702](https://github.com/nabedra/container-apps/actions/runs/53123173702) |
| `change 4` | Removed, one with the old version joined | 39 s | 262 s | 1, 3, 6 | [53123175307](https://github.com/nabedra/container-apps/actions/runs/53123175307) |
| `change 5` | Removed, one with the old version joined | 40 s | 258 s | 1, 3, 6 | [53123176924](https://github.com/nabedra/container-apps/actions/runs/53123176924) |

In `two` the update ended before anybody acted, as the last controller already had its turn. So the lost machine was removed as soon as
that was seen, and not after 3.5 minutes.

## What was seen

| Sentence | Observed |
| --- | --- |
| (1) It ends by itself | In the table. The daily check started the update 1 s after its time. In `none` worker 5 voted 368 s after the loss |
| (1) `moving` | `stopped` in 271 of 271 answers in 3 minutes, no other machine got a turn, and `nca update` brought it to its end |
| (1) `kills` | One machine was lost. The update stopped 305 s after that, and a worker voted after 367 s. For 5 more minutes it stayed stopped (451 of 451 answers) and nobody got a turn. Then `nca update` was run, and the next controller was lost 9 s later |
| (2) Votes and tables | Exactly the controllers that were there vote, and all 115 tables are the same. The sixth machine got a snapshot in `daily`, `one` and `leader`, and none was refused |
| (3) Never at the same time | No turn of a controller met a change of the voting group. The tester's restart was found in all five runs of `change` |
| (4) Always a majority | At most 3.9 s without one, in `leader` and `two` when the leader was lost, where 30 s are allowed. No other gap of 1 s or more |
| (5) Requests and deploys | 147,044 of 147,044 requests were answered, the slowest after 1.0 s. 1,477 of 1,477 deploys were accepted, the slowest after 2.3 s. **FAIL in `leader`**: one was not ready in time, see below |
| (6) No pod restarts | None of the containers that nobody deployed, on the machines that stayed |
| (7) What the status says | The sentence below, in every answer but 4 of 1,016 in `kills`. There it began 155 s after the loss. Nobody was asked to remove a controller that only restarted |
| (8) A machine that comes back | Removed: it doesn't get in again. Not removed: it moved too, has no vote, and the update was over after 8 s |

> the update waits for controller 0000000000000002, which is not reachable: start it again or, if it won't come back, let another
> controller join and remove it with `nca machine remove 0000000000000002 --force`

And in a stopped update:

> machine 0000000000000002 could not be updated: it was lost on its way to nca 1.3.3 and no reachable controller runs 1.3.3 yet:
> `nca update` tries again once the voting group is whole

**Control holds.** The published 1.3.1 as the old version waited 10 minutes after the last command and said nothing about it, in `before`
([53123188809](https://github.com/nabedra/container-apps/actions/runs/53123188809)) and in `remove-before` ([53123191972](https://github.com/nabedra/container-apps/actions/runs/53123191972)). In `before` the changed row and the container restarted by hand were both reported.

## What failed in `leader`

Run [53123197171](https://github.com/nabedra/container-apps/actions/runs/53123197171). Times are from the loss of the leader.

| Time | |
| --- | --- |
| 0 s | Machine 1, the leader, is lost. Machine 2 leads next |
| 40 s | Machine 2 restarts for its own update, and machine 3 leads |
| 100.8 s | The lost machine is marked as unreachable. In round 1, where machine 3 led at once, that was at 65 s |
| 103.6 s | Deploy 27 is sent, for the app `rolling-2` |
| 128.7 s | It is not ready yet, and the load replaces it with the next deploy of the same app |
| 133.2 s | The three deploys after it, of other apps, become ready together |

(5) asks that a deploy is ready within 60 s, unless it was sent up to 90 s after a loss. This one was sent after that and was never ready, so
the sentence was not observed. The load deploys each of its five apps again every 25 s, so nobody can say whether it would have
been ready within 60 s. Those sent right after it were ready at 133.2 s, which would have been 30 s for this one. The probe's slowest sync in this run was
0.013 s, so the run is not void.

It is probably not new. Round 2 went the same way, with 100.8 s too, and there deploy 27 was ready after 24 s, 1 s before it would have been replaced.

## `change`, five times

Every run passed all 20 sentences, and every one hit the moment: machine 1 was restarted while it copied its state to machine 6, and controller 3
was still waiting for its turn. Times are from the start of the check.

| Run | Copy began | Leader restarted | Voting group confirmed | Controller 3 got its turn |
| --- | ---: | ---: | ---: | ---: |
| 1 | 255.22 s | 255.61 s | 256.72 s | 258.15 s |
| 2 | 251.45 s | 251.54 s | 253.64 s | 253.78 s |
| 3 | 254.9 s | 255.39 s | 255.52 s | 256.93 s |
| 4 | 259.93 s | 260.36 s | 261.49 s | 261.89 s |
| 5 | 255.13 s | 255.46 s | 256.57 s | 256.99 s |

In run 2 machine 6 had joined so early that the copy began 0.2 s before the lost machine's vote was gone.

The probe on the runner's disk ran in all 24 runs of the round. Its slowest sync took 0.8 s, so no run is void and none was repeated.

## The second round: FAIL

It ran on fb1c9b348. `change` failed in (3) and (4), the other 12 cases and the control showed what they should.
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
