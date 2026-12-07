# Combined publication verification

The WSL validation froze 156 daemon, SDK and toolchain files from the review worktree on December 7 at 12:31:47 UTC. The review head was `d17420f424efe5dc2f2fa6a01ee19994b7a1a2af` and its merge base with main was `783a8eb4822f93a97d240bf160a64d456d70b67f`. The final input set includes the working-tree changes and the new Rust regression fixtures. The per-file manifest uses LF for text and has SHA-256 `182c301543718f7b82e428aaea694a6dec05ed518066d3a53371c5d2408d0964`. The exact WSL input-byte manifest had SHA-256 `6665fc8e66973afa5a1ba89b550a8cf27c1e1b3c22008963f61d41253caa1bbc`. [Portable product manifest](PUBLICATION-PRODUCT-SOURCE.sha256)

| Verification | Result |
| --- | --- |
| Pinned `cargo fmt --all --check` | PASS on the final source. Formatting affected 11 Rust files already in the branch delta. |
| `cargo check --locked --offline --all-targets` | PASS on the final source at 12:38:23 UTC. The existing unused-import and dead-code warnings were present. |
| `cargo build --locked --offline --release --bin nca` | PASS in 1m50s. The resulting `nca 1.0.0` binary has SHA-256 `1b885a9be7ec06f0d51f15a1f00dac89ca4de5093d6b2dfd463365374df90f57`. |
| Targeted Rust integration | Six passed with `integration-faults` enabled. `con005_create_races`, both `review_cpu_admission` checks, `cached_starts_are_bounded_and_fenced`, `workload_lifecycle`, and `cor112_final_response_head_is_the_test_result` passed. The two timing-sensitive acceptance cases remained manual. |
| Python SDK 1.0.0 packaging | PASS for source compilation, wheel and sdist build, and fresh wheel installation under WSL Python 3.14. Wheel SHA-256 is `2430d4abb138d52e32cd7b34dc06b023cb2cb15ae9e06f5547f50c36d9e7767f`. Sdist SHA-256 is `ddf39dc9a485d1594f0fe94b8dc0c3970ca28aa1b6514cdc1a2f8ee13a94025a`. |
| Installed SDK HTTPS regressions | Ten passed in 24.647 s, covering lazy collections, retained job-run paging, legacy endpoint behavior, reference signatures, partial updates, logs, retry handling, watch recovery and chunked stream completion. |

The clean and publication builds replayed identical 13-entry pod and job logs with identical applied outcomes. The pod planner protected the last theoretical millicore across successive passes. Unversioned replicated admission still uses the original arithmetic, so RES-010 remains FAIL. The all-five-kind create regression passed after checking an apparent missing parent with a Raft read barrier. CON-005 still requires the separate 20-seed timing matrix. [CPU replay](daemon/evidence/laptop-followup/publication-cpu-replay.txt) · [Collection create race](daemon/evidence/laptop-followup/publication-create-races.txt)

The canonical T5 load was outside this combined verification. The system review retains its measured hosted and laptop results separately. The isolated cached-start and DNS comparisons in this review used clean `f510c3d5`. The latest integrated runtime's verdicts are bounded by the test scopes in the ledger. [System review](SYSTEM-CODE-PERFORMANCE.md) · [Laptop follow-up](LAPTOP-FOLLOWUP-RESULTS.md)
