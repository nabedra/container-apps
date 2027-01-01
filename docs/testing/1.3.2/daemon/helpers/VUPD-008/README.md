# VUPD-008

A controller is lost for good before or during an update. One cluster and one run for each case. The cluster, the release source and
the load are those of [VUPD-006](../../../../1.3.1/daemon/helpers/VUPD-006/README.md).

| File | What it does |
| --- | --- |
| `higher.sh` | Builds the checkout a second time with the next version, so that there is something to update to |
| `lost.py` | The cases, listed at its top, and the sentences of the record |
| `probe.py` | Writes and syncs a few bytes on the runner's disk, outside the containers, and keeps the times. `run.sh` starts it in every run. It only measures |
| `trial.patch` | Calls 1.3.1 1.3.2. For trials from the published 1.3.1 before there was a 1.3.2 |
| `../VUPD-009/way_out.sh` | What `docs/api/v3.md` says to do in a cluster that is stuck on its way to 1.3.2, word for word |

Who votes and when a daemon restarted is read from the journals of the raft library and of systemd, not from what NCA says of itself.

A judged case on a GitHub runner (all on one line). CASE is one of those in `lost.py`, OLD the version of the ref:

    gh workflow run record.yml -f record=VUPDCASE-1 -f ref=REF -f command='h=docs/testing/1.3.2/daemon/helpers/VUPD-008;
      o=docs/testing/1.3.1/daemon/helpers/VUPD-006; export CASE=before JUDGE=count UPDATES_FROM=OLD; bash $h/higher.sh ~/higher &&
      FROM_NCA=daemon/target/release/nca bash $o/build.sh ~/vupd008 ~/higher && bash $o/run.sh ~/vupd008 gone "$RECORD_OUT"'

The negative control starts from the published 1.3.1 and moves to the program of the ref:

    ... export CASE=before JUDGE=control; FROM=1.3.1 bash $o/build.sh ~/vupd008 daemon/target/release/nca &&
      bash $o/run.sh ~/vupd008 gone "$RECORD_OUT"'

The clusters of VUPD-009, all with `FROM=... bash $o/build.sh ~/vupd009 daemon/target/release/nca` first:

    from 1.2.12 or 1.3.1   FROM=1.3.1 ... && FROM=1.3.1 bash $o/run.sh ~/vupd009 count "$RECORD_OUT"
    mixed                  export CASE=mixed JUDGE=count; FROM=1.2.12 ... && bash $o/run.sh ~/vupd009 gone "$RECORD_OUT"
    the way out            export CASE=before JUDGE=control WAY_OUT=$PWD/docs/testing/1.3.2/daemon/helpers/VUPD-009/way_out.sh;
                           FROM=1.3.1 ... && bash $o/run.sh ~/vupd009 gone "$RECORD_OUT"
    the control            build the checkout again with control.patch of VUPD-006, give build.sh both programs, and run.sh the mode control

Without `JUDGE` a run judges nothing. `CASE=outside` has the same losses with no update: what the bounds were set by.
