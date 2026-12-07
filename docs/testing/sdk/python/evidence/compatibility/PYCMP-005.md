# PYCMP-005

## Code and performance review

- Verdict: UNVERIFIED
- Source: `sdk/python/pyproject.toml and transport.py#Transport.__init__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Python 3.10 pip rejected the artifact. Ubuntu Python 3.11–3.14 live fleet passed; the 3.13 and 3.14 live driver checks strict flags. f69d662 positive chain verification, no-AKI certificate issuance and exact negative verification passed on hosted macOS and Windows 3.14. [Four live jobs](https://github.com/nabedra/container-apps/actions/runs/47720770054), [hosted cross-platform trust](https://github.com/nabedra/container-apps/actions/runs/47722653977).
- Outstanding: Run the specified WSL-native matrix. Hosted Ubuntu is evidence for Linux but those runs use GitHub-hosted kernels.
- Performance: No separate performance obligation.
