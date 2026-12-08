# SEC-048 protected-restore fixture

Run `run.sh` with `NCA_BIN`, `SEC048_ARTIFACTS`, and `SEC048_EXERCISE` set to
the frozen Linux binary, a new output directory, and `exercise.py`. The runner
creates seven disposable nested-Docker machines: three source voters, an old
worker, an intermediate cutover target, a final recovery target, and a fresh
worker. The two recovery targets are separate because the intermediate restore
rotates the control root before the older backup is restored again.

The exercise uses only generated fixture credentials and synthetic vault data.
It retains backup and bearer bytes in process memory or in the disposable
machines; the evidence consists of source and helper hashes, bounded timing,
public fingerprints, key names, and sanitized authorization outcomes. A normal
authenticated overlay update is used as the control for rejecting a retired
public key; no packets are forged.

All machines and the network are removed by the runner's exit trap. A failed or
incomplete campaign is not a pass and should be recorded with its stopping
stage. Limit the campaign count to the user-provided budget.
