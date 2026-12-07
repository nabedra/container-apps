# PYCMP-008

## Code and performance review

- Verdict: UNVERIFIED
- Source: `sdk/python/pyproject.toml and sdk/python/tests/review_distribution.py`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Both artifacts are built from the SDK source, with SHA-256, canonical metadata, py3-none-any wheel tag and py.typed. At 0118c99 all nine legs completed pip install, pip check and equal installed inventories, including offline sdists. Four Ubuntu wire legs passed, and f69d662 completed the exact Windows/macOS 3.14 runtime legs after independent repairs. [Distribution artifacts](https://github.com/nabedra/container-apps/actions/runs/47721439398), [cross-platform runtime](https://github.com/nabedra/container-apps/actions/runs/47722653977).
- Outstanding: Run both artifact variants in live connect-and-status in every Python version and execute the missing-py.typed artifact file-list mutation.
- Performance: No separate performance obligation.
