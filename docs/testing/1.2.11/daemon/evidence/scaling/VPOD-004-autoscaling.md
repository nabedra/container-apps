# VPOD-004 autoscaling regression

The autoscaling case passed on the second attempt in WSL Ubuntu with three voting
controllers on loopback, simulated workers and a controlled clock. This covers the 1.2.11
scaling expectations only. Metering and the separate historical control were excluded.

1. **BLOCKED** at `32231e557e8c4e2507317541f38491f4d2b40d1e`.
   Setup timed out after 60 seconds before any scaling assertion. The fixture waited for
   the `worker_receipts` flag retired in `6cf60e535`. One-minute load rose from 0.34 at
   launch to 12.21 while compiling and measured 9.92 early in the test.
   Test binary SHA-256 `e3ba4e5d8ff1e63b0579bade3f441930ea6ae45aa4313b5bc8cbfe3b18f57a20`.
2. **Autoscaling passed** at `321e393dfef14e1f0f1cefcc519dfdd066beeba7` after removing
   the obsolete flag check. Launch load was 2.88 after precompilation. Cargo reported
   one pass, zero failures and one filtered case in 13.72 s. The outer login shell
   returned 1 on logout, also reproduced with an empty script explicitly exiting 0.
   Test binary SHA-256 `1d78a36071716627caa082a4dcf938eba586d864e48eef8c21d691b9b49447ff`.

At a 70% target, 1.4 of 2 vCPU and 768 of 1,024 MiB each requested two pods. Both
examples cap at two, so these counts alone cannot distinguish the old reservation formula.
For a portless app, CPU-only and memory-only policies with a zero minimum were rejected.
Seeds 0–19 matched all 40 expected changes. Two identical deploys and a leader change
preserved counts through 59,999 ms. Counts reached their minima at 60,000 ms within two
evaluation intervals. A fresh total of 3 at target 2 woke two pods. Redeploying while
suspended left the start count at two. Explicit start restored two ready pods.

```bash
export CARGO_TARGET_DIR="$HOME/.cache/nabedra-pr1-target"
cargo test --manifest-path daemon/Cargo.toml --offline --locked --jobs 2 --test v3_scale_meter --no-run
bash docs/testing/1.2.0/daemon/helpers/resource_management/VPOD-004/run.sh autoscaling
```
