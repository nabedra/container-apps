# PYCMP-005

## Code and performance review

- Verdict: UNVERIFIED
- Source: `sdk/python/pyproject.toml and transport.py#Transport.__init__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Changed supported Python from 3.9 to 3.11 in metadata. On hosted Python 3.10 pip rejected the artifact. The wire CA strict-mode test was skipped as expected on Python 3.11. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Hosted 3.13/3.14 strict results and live T8 on all versions, WSL-specific runs and exact OpenSSL negative results.
- Performance: No separate performance obligation.
