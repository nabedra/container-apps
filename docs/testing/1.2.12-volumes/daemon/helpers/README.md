# The checks of the volumes

One machine in a container with real mounts: systemd, a Docker of its own, loop devices as the disks and an NFSv4 server.
Linux or WSL with Docker, Python 3.11 or newer, `sudo` without a question (`losetup`, `modprobe`, `e2fsck`) and the image
`nca-live-machine:1` of `scripts/live`.

```sh
helpers/run.sh NCA OUT                              # the official run: VVOL-005 to 009, one after another
helpers/run.sh NCA_1.2.11 OUT --control VVOL-005 VVOL-006 VVOL-007 VVOL-008
helpers/run.sh NCA_8cd695fc1 OUT --control VVOL-009
```

- Each check waits for the lock of the live checks (`~/nca1212.lock`, or `NCA_LIVE_LOCK`), cleans up after itself, also after an
  error, and has its own names (`nca-vol-...`) and a free network, so other checks run beside it.
- An official run always takes that lock. A rehearsal of VVOL-006 or 007 may name another one, at a load below 8 and with at most 8
  other machines in containers: above about 13 a killed one can't boot again (`fs.inotify.max_user_instances`).
- Nothing may enter the machine before its systemd has made its cgroups. Else no container starts there until the next boot, which
  looks like a fault of NCA. `Kit.boot` waits for it.
- `OUT/<ID>/summary.txt` has a verdict for each sentence of the rubric: PASS, FAIL or NOT OBSERVED. A control says whether it failed
  the sentences that it has to fail. `results.jsonl` has every measured value, `containers.log` what each container wrote,
  `mounts.jsonl` where each disk was mounted every 50 ms, `events.json` what the provider was asked, `journal.txt` the daemon.
- [shared/kit.py](shared/kit.py) is the machine, its API and the verdicts, [shared/inside.py](shared/inside.py) runs in the machine.
- The apps say at every start which filesystem is behind each path, how many lines are there and the SHA-256 of their file, before
  they write. Then they write a numbered line a second with fsync.
- A disk is attached and detached by its link in `/dev/disk/by-id`, which is where the daemon looks for the disk of a provider.
- VVOL-007 kills each container at most 10 s after its app is ready again from the case before, without a pause. Until #977 the
  daemon then still counted the failed starts of that case: on `6b971ec3f` the pod was `failed` without its volume until 119.5 s
  (limit 45 s), and the disk was mounted 255 s after it was back (limit 150 s). `85abe44db` fails (2) too, `5806b4ffe` passes.
- VVOL-006 does not count the pods of the versions that exit after 1 s. They are `ready` for that second.
- A disk is adopted only while its app has no pod, so VVOL-009 removes the app first. The refusal does not say why, which stays an
  open point after 1.2.12.
