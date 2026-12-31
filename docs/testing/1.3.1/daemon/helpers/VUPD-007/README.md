# VUPD-007

An update from 1.2.12 to 1.3.1 that does not go straight through: a worker is off, an old controller leads again halfway, and
versions that never answer are deployed on the way. It uses the programs, machines and load of [VUPD-006](../VUPD-006/README.md).

| File | What it does |
| --- | --- |
| `mix.py` | The sentences of the record |
| `rare.py` | It judges nothing: a controller that ran 1.3.1 for a moment, went back to 1.2.12 and then needs a snapshot from a leader on 1.2.12 |
| `lost.py` | It judges nothing: a machine that is lost for good before or during the update, and the ways out. `CASE` names the case; they are listed in the file |

`run.sh` makes machine 5, a worker, an ingress machine too, so that an ingress on 1.2.12 can meet a leader on 1.3.1. The source of
the release holds the move three times, with a download that takes some minutes. They run on a GitHub runner (all on one line):

    gh workflow run record.yml -f record=VUPD-007 -f ref=BRANCH -f command='h=docs/testing/1.3.1/daemon/helpers/VUPD-006;
      bash $h/build.sh ~/vupd006 daemon/target/release/nca && JUDGE=yes bash $h/run.sh ~/vupd006 mix "$RECORD_OUT"'

Without `JUDGE=yes` it is a trial that judges nothing. For the others take the mode `rare` with `REMEDY` or `lost` with `CASE` in place of
`JUDGE=yes`, and a record name such as `VUPDRARE-7` or `VUPDLOST-11`:

| `REMEDY` | What it tries on the controller that is stuck |
| --- | --- |
| `join-stopped`, `replace-stopped` | Remove and join, or 1.3.1 by hand, with the update stopped |
| `join`, `replace` | The same with the update open |
| `entries` | Nothing. It measures how fast the log of the cluster grows |
