# EDGE-026: a cron run with retries 0 runs one attempt

The reading and the expectations are in [expectations.md](../helpers/EDGE-026/expectations.md), written before the first run.

## Rerun

    export LIVE_PREFIX=nca-bl-edge026 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3
    ~/nca123/bin/live prepare && ~/nca123/bin/live enroll
    bash docs/testing/1.2.2-backlog/helpers/EDGE-026/run.sh OUT_DIR
    # control: ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-026/treats-0-as-one-retry.patch ~/nca123/rel/mut-EDGE-026 be1fcf99
    # then `live clean` and the same commands with NCA_BIN=~/nca123/rel/mut-EDGE-026 (exit 1)
