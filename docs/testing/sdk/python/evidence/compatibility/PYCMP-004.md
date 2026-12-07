# PYCMP-004

## Code and performance review

- Verdict: UNVERIFIED
- Source: `sdk/python/pyproject.toml and package imports`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At 0118c99 the isolated installer completed wheel/sdist inventories and pip checks for all nine jobs. Four Ubuntu legs then passed the full installed wire suite. Windows failed only the stream witness and macOS only the fixture chain. The targeted f69d662 rerun passed installed runtime checks on Windows and macOS 3.14 without altering the installer. [Nine installs](https://github.com/nabedra/container-apps/actions/runs/47721439398), [targeted installed runtime](https://github.com/nabedra/container-apps/actions/runs/47722653977).
- Outstanding: Actual WSL and laptop Windows runs, repeat 3.11–3.13 Windows runtime with the stream repair on a single reviewed revision, post-live-suite full module census and import-requests negative control.
- Performance: No separate performance obligation.
