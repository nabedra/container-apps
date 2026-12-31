# VUPD-006

A cluster on the published 1.2.12 moves to 1.3.1 by its own daily check, under load, and what it has afterwards. The model is
[VBOX-022](../../../../1.3.0/daemon/helpers/VBOX-022/README.md).

| File | What it does |
| --- | --- |
| `aws.sh` | The judged run: the check and then the control, on one EC2 machine that `scripts/aws/check` starts and ends |
| `build.sh` | Downloads the published 1.2.12, checks its signature, and puts the release key of the run into it and into 1.3.1. No other byte changes |
| `run.sh` | Three controllers and two workers as Docker machines, the release source, the usage receiver, then `check.py` |
| `before.py` | What exists before the move. It runs with the SDK of 1.2.12 |
| `check.py` | The move and the sentences of the record |
| `usage.py` | The usage records against the event log |
| `live.py` | Machines, load, and the tables of the controllers |
| `control.patch` | A 1.3.1 that removes the containers it finds at its start and counts 30 s of each open meter again |

1.2.12 checks once a day, at a time that follows from the random ID of its cluster. So `first.sh` of VBOX-022 sets up and purges
clusters until one has its check 8 to 17 minutes ahead.

The source holds the move: when two controllers have the new program, the third gets its download at a rate at which it takes 75 s,
and so does the last worker. A hold is a slow download and nothing else, so no program had to change for it.

    scripts/aws/check run VUPD-006 --ref BRANCH --out DIR

A run that judges nothing, on a GitHub runner, with the update started by hand (all on one line):

    gh workflow run record.yml -f record=VUPD-006 -f ref=BRANCH -f command='h=docs/testing/1.3.1/daemon/helpers/VUPD-006;
      bash $h/build.sh ~/vupd006 daemon/target/release/nca && bash $h/run.sh ~/vupd006 quick "$RECORD_OUT"'

For the control add `-f patch=docs/testing/1.3.1/daemon/helpers/VUPD-006/control.patch`, give `build.sh` the program twice and use the
mode `control-quick`.
