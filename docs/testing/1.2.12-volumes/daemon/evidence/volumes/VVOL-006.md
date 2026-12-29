# VVOL-006 · PASS

First attempt, 29 December 2026, on the final program of 1.2.12, built from `ffa9b08fa`. It took 209 s at a load of at most 2.1.
No shadow copy of Windows fell into it. Program, checks and laptop: [environment-laptop.txt](assets/environment-laptop.txt).

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | Each start after the three events | the volume of its own version, every line | **15 of 15** starts |
| 2 | As many pods of each version ready as before, after a stop and start of the machine | 90 s | 17.4 s |
| 2 | The same after the daemon was off, the containers killed and the volumes unmounted | 90 s | 16.8 s |
| 2 | The same after a failed health check of one pod of version 1 | 90 s | 48.6 s |
| 3 | Lines of one version in the folder of the other | none | **None**, in all 4 pods of `steps` |
| 4 | Pods of version 2 after going on to everybody | `new` with every line | **2 of 2**, 146 and 151 lines |

[output.txt](assets/VVOL-006/output.txt) is what the check printed, [starts.jsonl](assets/VVOL-006/starts.jsonl) what each container
found, and [steady.jsonl.gz](assets/VVOL-006/steady.jsonl.gz) every look at which pods were ready.

## Negative control

1.2.11, with `slot` and `slotdisk` only, fails (1) after the restart of the machine: all 3 pods started without their volume
([control.txt](assets/VVOL-006/control.txt)).

## How it was read

(2) says "as many pods of each version are ready as before it". In the setup "both deploys failed and version 1 runs": the new version
of `slot` and `slotdisk` exits after 1 s, is started again and again, and is `ready` for that second.

- **The rule**: a pod is ready once it has been so without a break for more than 5 s in one container. It is the same for every
  version and app, before and after each event. The failed versions count as 0 before and 0 after.
- **If a pod of a failed version stays ready for longer**, (2) fails. The longest seen was 0.7 s.
- **It was decided before this run**, after a rehearsal on `85abe44db`. The count until then took every pod that was `ready` at that
  moment, and it failed (2) once because it looked during that one second.

## Again

```sh
docs/testing/1.2.12-volumes/daemon/helpers/run.sh NCA OUT VVOL-006
```
