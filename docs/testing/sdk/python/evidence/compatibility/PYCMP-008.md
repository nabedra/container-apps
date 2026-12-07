# PYCMP-008

## Code and performance review

- Verdict: UNVERIFIED
- Source: `sdk/python/pyproject.toml and sdk/python/tests/review_distribution.py`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Build produced both artifacts, with self-contained project readme. First installed test matrix had no results because its harness deleted the launcher. Corrected isolated installer verifies names, tag, digest, Requires-Python and package file inventory. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: All four wheel and offline sdist installs and live connect/status smoke in both. Missing py.typed mutation remains.
- Performance: No separate performance obligation.
