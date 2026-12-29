# VVOL-005 · PASS

First attempt, 29 December 2026, on the final program of 1.2.12, built from `ffa9b08fa`. It took 208 s at a load of at most 0.9.
No shadow copy of Windows fell into it. Program, checks and laptop: [environment-laptop.txt](assets/environment-laptop.txt).

| | What | Limit | Observed |
| --- | --- | --- | --- |
| 1 | `stored` after 3 stops and 2 kills of the machine | on the disk and the folder, file and every line | **5 of 5** |
| 2 | Ready after the machine answers | 60 s | 2.2, 1.8, 1.8, 1.8 and 1.6 s |
| 3 | 3 restarts of the daemon | same containers, no two lines more than 3 s apart | **The same**, longest 1.5, 1.9 and 1.6 s |
| 3 | Daemon stopped, containers killed, volumes unmounted by hand | as (1) and (2) | **All there**, ready after 2.2 s |
| 4 | The folder unmounted under `web`, its health check made to fail | restarted within 90 s with the folder and every line | **32.3 s**, on the folder, every line |
| 5 | Starts with a path on the machine's own disk | none | **0 of 25** |
| 5 | Files in the folders under the mounts | none | **0** |
| 6 | A job's run whose container was made and not started when the machine was killed | succeeds, runs once | **Succeeded**, its command ran once |

[output.txt](assets/VVOL-005/output.txt) is what the check printed, [starts.jsonl](assets/VVOL-005/starts.jsonl) what each container
found when it started.

## Negative control

1.2.11 fails (1) and (5). After the first stop `stored` started with both paths on the container's own file system, 3 of 6 starts were
wrong, and 6 files lay in the folders under the mounts ([control.txt](assets/VVOL-005/control.txt)). The control ends there.

## How it was read

- (5): the machine's own disk shows as `overlay` in the container, the disk as `ext4` and the folder as `nfs4`.
- (6): Docker was held between making and starting the container by pausing `containerd`. The machine was killed in that state.

## Again

```sh
docs/testing/1.2.12-volumes/daemon/helpers/run.sh NCA OUT VVOL-005
```
