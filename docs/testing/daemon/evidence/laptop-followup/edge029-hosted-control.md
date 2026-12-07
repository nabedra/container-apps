# EDGE-029 hosted negative control

The hosted job at `11fa80b05817051bf20a65c73a8e64e06dfa793e` and the repeat at `6831e4b326093b5808b06a8ea90b68dc6b621000` both ran all twenty seeds with the ordinary clamp. The dedicated negative-control step in each job changed only the bounded scale choice. Under that control, seed 0 requested ten replicas and got ten where the test expected five. The step passed by detecting the expected assertion failure. [First control job](https://github.com/nabedra/container-apps/actions/runs/47724508502/job/146319533133) · [Repeat control job](https://github.com/nabedra/container-apps/actions/runs/47729432029/job/146335175510)

The following Git blobs or function bodies have the same normalized UTF-8 SHA-256 for both hosted revisions and the fresh laptop revision `f510c3d5a2e4df1d01f15fb0187b384de0ebb18e`.

| Compared source scope | SHA-256 |
|---|---|
| Replicated `scale` body in `daemon/src/state/blueprint.rs` | `87836c523ee5253e911afb449f4d0b4543359c6244a654e3d5ca41de1de18922` |
| `autoscale` body in `daemon/src/scaling/mod.rs` | `001c69636bbbe6366588826470c769606436c1802ca857a7a361651c6b402cb1` |
| Full `daemon/tests/review_manual_scale.rs`, including metric and cooldown inputs | `3883dda4a421baaf020cb80e7942ac48ac6f32b5b6c35333ce6b1f68b9a69fb1` |

The fresh laptop runtime executed the clean stock twenty-seed test. The negative-control observations above retain their hosted provenance. [Fresh clean-build test](core-salvaged-EDGE-029-attempt-1.log)
