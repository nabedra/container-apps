# EDGE-304: pods a new machine cannot fix are not counted, zones are reported separately

First attempt. The expectations are in `helpers/EDGE-304/expectations.md`, committed before the first run.

## Rerun

The product run (about 30 minutes; the script makes its own cluster):

    export LIVE_PREFIX=nca-bl-edge304 LIVE_SUBNET_PREFIX=172.31.237 LIVE_CLONE=t5
    bash docs/testing/1.2.2-backlog/helpers/EDGE-304/run.sh OUT_DIR

The negative control, after `~/nca123/bin/live clean` (`helpers/EDGE-304/count-every-pending-pod.patch` built with
`~/nca123/bin/mutant <patch> ~/nca123/rel/mut-EDGE-304 be1fcf99`):

    NCA_BIN=~/nca123/rel/mut-EDGE-304 bash docs/testing/1.2.2-backlog/helpers/EDGE-304/run.sh OUT_MUT a
