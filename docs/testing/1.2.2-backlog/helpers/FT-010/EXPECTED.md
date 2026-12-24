# FT-010, round of 2026-12-23: what is expected, fixed before the counted run

Product: `release/1.2.5` at `78721e55`. It has the change that makes a machine follow Docker's events
and see a container's exit at once (#660). Run on GitHub runners through `record.yml`.

## The sentences and their sources

The specification: the machine retries a failed start on the same machine for as long as the allocation is
current, with exponential backoff, "first retry after 1 s, doubling to a cap of 300 s"; the pod shows
`failed`; one `pod.failed` per transition into `failed`, not one per attempt; Ready within the cap plus 30 s
once the cause is removed, with no operator action. The causes it names: a digest-pinned image missing from
the registry, registry error, wrong credentials, process exits at start. The pass criteria add, for the
missing digest: gaps never shrink and never exceed 22 s with the cap at 20 s, exactly one `pod.failed`,
Ready within 50 s of the push.

`docs/api/v3.md` says nothing about the delays between retries. It says ("Rollouts") that the first new pod
that crash-loops (at least three exits, placed at least 12 s ago) fails the rollout and that "the new pod
that failed stays too"; and ("Private images") that a wrong credential fails a preview and a direct deploy
before anything is committed, and that a secret's new value takes effect at the next pull.

## Tolerances

The same numbers as in the earlier round of this record; none is changed. They now also judge the process
that exits at start, its gap counted from the exit.

- The backoff before retry n is 1, 2, 4, 8, 16, then 20 s.
- First retry: 0.9 to 2.0 s. For a pull, from the start of the first attempt to the start of the second
  (registry's time). For an exit, from the first `die` to the next `start` (Docker's times on the machine).
- Every gap: its backoff minus 0.1 s to plus 2 s.
- Never shrink: strictly while the delay doubles; between two gaps at the cap, where the delay is the same
  20 s, by at most 2 s. Every shrink is listed with its size, so the literal reading can be judged too.
- No gap above 22 s, the one to the attempt that succeeds included.
- At least 3 gaps of 18 s or more, so the cap was reached.
- One `pod.failed` for the one transition while the cause is present.
- Ready within 50 s of the cause being removed.

## A pod whose deployment has been declared failed

The exiting process is declared a failed rollout about 12 s after placement. Its pod stays listed with its
allocation, so the allocation is current and the record's sentences hold for it unchanged: it is retried
with the same backoff, and it must be Ready within the cap plus 30 s once the cause is gone. The state of
the deployment receipt is written down and not judged. The pull causes stay below the rollout's 10 minutes,
so their deployments are not declared failed.

## The causes

| Cause | How it is made | How it is removed |
|---|---|---|
| absent | the digest of an image that the fixture registry does not hold | `docker push` after 300 s |
| error | `gate.py`, port 5000, answers 500 to every request for the repository | the switch is turned off after 300 s |
| creds | `gate.py`, port 5001, asks a login; the secret holds a wrong password | the secret is set right after 300 s |
| exit | `sh -c` that exits 1 until a server serves `go` | the file is made after 150 s |

The check deploys directly while the cause is present. The documentation says a wrong login is refused
there; in the shake-out (uncounted) the direct deploy of a digest reference with a wrong login was accepted,
and so was the one under the registry error, so both take the direct way. Should a direct deploy be refused,
the check records the refusal, commits the app while the registry is well with `requires` a machine label
that no machine has (nothing is placed, so no machine pulls), makes the cause, and labels `m3`; the attempts
count from that call.

The shake-out was the same check with the causes lasting 60 s (pulls) and 45 s (exit). No tolerance was set
or changed from what it showed. It showed the first restart after an exit at once (0.07 s), which X2 and X3
judge as written above.

For the exit, one step is added that the earlier round did not have: after Ready the file is removed and the
container killed once, so a second transition into `failed` exists. Expected: exactly two `pod.failed`
events in total, over at least two exits after the kill.

## Control

`fixed-one-second-retry.patch` (the delay is always `start_backoff_min`, 1 s), built on the runner from the
same commit, on the same check. It must fail the gap checks (A3 and A6 for each pull cause, X3 and X6 for
the exit). `pod.failed` counts and Ready are expected to hold for it too.

## Changes to the earlier check, each with its reason

1. `up.sh`: `nca setup` instead of `nca install` and `nca init`, which 1.2.5 does not have.
2. `up.sh`, `gate.py`: the two failing registries for the registry error and the wrong login, not run before.
3. `up.sh`: one image for each pull app; the digest of the absent one is learned from a push to a second
   registry that no machine knows, because a runner's Docker does not give an image's manifest digest as
   its ID.
4. `check.py`: one app after the other for the four causes, each judged by the checks that judged the
   missing digest before. The exit case, "beside the criteria" before, is now judged (X0 to X9), with the
   gap counted from the exit.
5. `check.py`: the pod's one-machine check (P2) starts at the first sample that has a machine. Before, a
   sample taken before the placement failed it.
6. `run.sh`: the causes are an argument, so that they can run on separate runners; the control's binary is
   the one the workflow built from the patch.
7. `check.py` keeps the daemon's journal of each machine.
