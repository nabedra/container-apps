# VFRESH-001 · One current installation with automatic updates

Run on 2026-12-24 in an isolated Ubuntu WSL clone on x86_64.
[Selected output](assets/VFRESH-001/results.txt) contains the tool versions, exact commit and hashes.

## What was observed

- At `6cf60e53558dfb696d79b3867cedaa0dafb395d3`, the locked integration build
  compiled the daemon and all 20 integration targets in 10 min 33 s. Cargo warned about
  the two license fields in the manifest.
- The current router serves `/v3/info`. Inspection of the daemon found no old admin router,
  proxy takeover, prior release gates or retired command markers. The release manifest
  declares no source version. The daily scheduler verifies releases. The machine verifies
  the signed manifest and keeps a rollback path if the new version fails to start.
- Python 3.14.4 reported 363 tests in 135.171 seconds, OK with 7 skips. The skipped cases
  cover another interpreter, optional typing checks, live private registry setup and slow
  cases. In the mismatch control the simulated server returned `410 incompatible_api`.
  Further reads and watches failed locally with no more requests reaching the server.
  The initial version mismatch check also passed.
- `v3_certificates` passed `selection_and_render` in 2.39 seconds. All three
  `v3_machine_scale` cases passed in 134.69 seconds. The daemon hash matched before and
  after the cases. The WSL login shell returned 1 during logout after Cargo reported
  success. An empty script ending with `exit 0` reproduced the logout result.
- The only subsequent change to product code removed a restore query for an unused
  `replaced/` marker. The daemon at `251b63d8a085be740fccc8b20ae90963931003e5`
  built separately with locked dependencies in a profile inheriting Cargo's dev settings.
  It reported `nca 1.2.6` and SHA-256
  `55293f6b4df8ecad0d3d8b40fce61b27a90b31f800b8bf1066cf6f839cd71632`.
  No passing integration cases were repeated.

## Scope

PASS for the [fresh-install record](../../rubrics/install.csv). This local run checked the
scheduler, signature and rollback paths by inspection. It did not wait for a daily check,
force a rollback, run a restore or measure performance. The Python and inspection sections
ran alongside the build. Rust cases ran sequentially once the one-minute load fell below 8.

## Reproduce

From the repository root in an isolated Linux checkout of the tested commit, use Python 3.14
and the pinned Rust toolchain. With a shared Cargo cache, set `CARGO_TARGET_DIR` to its absolute
path.

```sh
export CARGO_INCREMENTAL=0 CARGO_PROFILE_TEST_DEBUG=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_BUILD_JOBS=4
bash docs/testing/fresh-install/daemon/helpers/VFRESH-001/check.sh
```
