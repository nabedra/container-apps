# EDGE-022 Machine without free pod address ineligible

The counted run has not been made yet.

## Before the run

The expectations and readings are in `helpers/EDGE-022/EXPECTATIONS.txt`. The counted run is made on the laptop, not on a
GitHub runner: `live prepare && live enroll` runs `nca init` without `--machine-prefix`, so it cannot give /29 blocks, and the
run is longer than 40 minutes. Estimated cluster time from the one-seed shake-out (load 8 to 27): 6 minutes for part L and
about 5 minutes per seed, so about 4.5 hours for 50 seeds. Nothing is cut: every seed and every sentence of the record is run.
It is run as one pass over the seeds on one cluster, in pieces of at most 2 hours.

## Rerun

    export LIVE_PREFIX=nca-bl-edge022 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9
    bash docs/testing/1.2.2-backlog/helpers/EDGE-022/run.sh OUT_DIR

Negative control (part L and seed 1):

    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-022/count-cpu-memory-only.patch ~/nca123/rel/mut-EDGE-022 be1fcf99
    NCA_BIN=~/nca123/rel/mut-EDGE-022 CHECK_ARGS="--seeds 1" bash docs/testing/1.2.2-backlog/helpers/EDGE-022/run.sh OUT_DIR
