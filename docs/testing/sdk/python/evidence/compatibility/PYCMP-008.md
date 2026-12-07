# PYCMP-008

## Code and performance review

- Verdict: PASS
- Source: `sdk/python/pyproject.toml and sdk/python/tests/review_distribution.py`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Both artifacts are built from the SDK source, with SHA-256, canonical metadata, py3-none-any wheel tag and py.typed. At 0118c99 all nine legs completed pip install, pip check and equal installed inventories, including offline sdists. Four Ubuntu wire legs passed, and f69d662 completed the exact Windows/macOS 3.14 runtime legs after independent repairs. [Distribution artifacts](https://github.com/nabedra/container-apps/actions/runs/47721439398), [cross-platform runtime](https://github.com/nabedra/container-apps/actions/runs/47722653977). The December 7 wheel and offline sdist each installed into fresh venvs under WSL CPython 3.11 through 3.14. Their inventories matched at 19 files and both returned the live cluster name and three voters on all four interpreters. The wheel tag, package metadata and SHA-256 values were checked. A rebuilt wheel lacking py.typed failed the same installed-inventory check. [Artifact and interpreter matrix](../laptop-2026-12-07/README.md), [missing-marker build](../laptop-2026-12-07/no-marker-control.txt).
- Outstanding: none
- Performance: No separate performance obligation.
