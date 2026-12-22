# EDGE-301 Zero minimum needs an external total metric and other invalid policies are rejected

Written before the counted run: how the record is read and what is expected. The results are added below after it.

Tree: branch `bl/EDGE-301` on `ac5e756e` (`backlog/1.2.2`); `daemon/`, `sdk/python/src` and `aws-handler/` are those of `be1fcf99`. Product binary `~/nca123/rel/nca-be1fcf99`, `nca 1.2.3`, sha256 `9edad2e88306903ac1a5c7fd038761c304c21291d47095cef587bfa64e595271`. The full expectations are the header of `helpers/EDGE-301/check.py`.

## How the record is read

1. "In-process 3-node cluster" is the live cluster with its 3 controllers, which is the stronger setting (four Docker machines: controllers m1, m2, m4, worker m3; subnet `172.31.252`). Real clock.
2. "The daemon's timers shortened by configuration": `autoscale_interval` = 4 s in `/etc/nca/config.json` of every machine (`helpers/EDGE-301/up.sh`); `scale_up_cooldown` = 6 s and `scale_down_cooldown` = 20 s on the apps. Wake bound 2 x 4 + 6 = 14 s from the push of 250; sleep bound 20 + 4 = 24 s from the push of 0.
3. "A validation error": the SDK's `ValidationError` and the daemon's `400 invalid` for the same document sent to `POST /v3/deploy` over raw HTTPS. Every row is run both ways.
4. Release 1.2.2 changed one sentence. The record: "CPU-only, memory-only, default-rule, mean-aggregation and source="app" policies with min=0 are rejected whole". `docs/api/v3.md`: "`min` 0 needs at least one route, or a custom rule with `source` `"external"` and `aggregation` `"total"`. Otherwise the deploy is `400 invalid` at `scale.min`." The reading tables of the ledger settle this for PYCOR-027 ("`Autoscale(min=0)` is now accepted for an app with at least one route") and not for this record. The rows are run on apps with no route, where both texts agree, and the five `min=0` rows are run a second time with one route (`https=False`), where the texts differ. The second run is reported and decides nothing here.
5. The SPEC also names memory targets and "a custom target that is not positive"; the rejection table of the pass criteria has neither a memory row nor a target of 0. They are run as rows X1 to X3, reported apart.
6. "3 pods pending or running": 3 pods of `apps.pods` in state pending, pulling, starting, running or ready. "0 pods": `apps.pods` is empty and `desired_pods` is 0.
7. "A mean rule alongside": two apps in each repeat, `plain` with the external total rule alone and `mixed` with the same rule and an external mean rule `lag`. At the wake `lag` is 1000 (target 100), then 100, and 0 together with the queue's 0.
8. Also observed once each, outside the pass criteria (P1 to P4): the return to zero when `lag` stays at 100, when `lag` never got a sample, and with a cpu or a memory rule beside the external total.
9. Where it runs: on the laptop, not on a GitHub runner, because the record judges bounds in time.

## Rerun

    export LIVE_PREFIX=nca-bl-edge301 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3
    bash docs/testing/1.2.2-backlog/helpers/EDGE-301/up.sh
    bash docs/testing/1.2.2-backlog/helpers/EDGE-301/run.sh OUT_DIR --tag c1
    ~/nca123/bin/live clean
    # control: a daemon and an SDK copy that skip the zero-minimum check
    ~/nca123/bin/mutant docs/testing/1.2.2-backlog/helpers/EDGE-301/skip-zero-check.patch ~/nca123/rel/mut-EDGE-301 be1fcf99
    NCA_BIN=$HOME/nca123/rel/mut-EDGE-301 bash docs/testing/1.2.2-backlog/helpers/EDGE-301/up.sh
    NCA_BIN=$HOME/nca123/rel/mut-EDGE-301 bash docs/testing/1.2.2-backlog/helpers/EDGE-301/control.sh OUT_DIR
    NCA_BIN=$HOME/nca123/rel/mut-EDGE-301 ~/nca123/bin/live clean

The tag must be new for each run on one cluster.
