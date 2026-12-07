# Reviewed local candidate

The 09:14 UTC candidate uses committed base `bc1c4ee32194b2cffd721514f3c9cd859c3efa6b` and the previously tested app job-run snapshot. It carries the committed create guard, app job-run route and SDK call, CLI log framing and remote exit propagation, and the per-workload Docker PIDs limit.

The 09:12 UTC freeze at `1f7919c0e08616bc1f634eeaed37dc701adae288` failed to compile because concurrent restart-observation changes referenced `ingest_restarts` and `RestartLock` before their definitions were available. The reviewed candidate excludes those later changes.

[Freeze metadata](freeze.json) · [Source checksums](source.sha256) · [Exact patch against the base archive](reviewed-candidate.patch) · [Recorded release checksum](release.sha256)

From the repository, set an absolute path for this evidence directory and extract the base into a new Linux scratch directory.

```bash
evidence=/absolute/path/to/laptop-review-candidate
source_dir=$(mktemp -d)
git archive bc1c4ee32194b2cffd721514f3c9cd859c3efa6b \
    daemon sdk/python rust-toolchain.toml README.md LICENSE | tar -xf - -C "$source_dir"
python3 "$evidence/normalize_base.py" "$source_dir"
cd "$source_dir"
git apply "$evidence/reviewed-candidate.patch"
sha256sum -c "$evidence/source.sha256"
cd daemon
cargo build --release --locked --offline --bin nca -j 4
```

The archived patch was applied to a separate copy of the base and all 150 source checksums matched. The reference build used Rust 1.94.1. The release checksum identifies the binary used by the local runtime and benchmark campaigns.
