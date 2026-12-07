# PYCMP-004

## Code and performance review

- Verdict: UNVERIFIED
- Source: `sdk/python/pyproject.toml and package imports`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: At 0118c99 the isolated installer completed wheel/sdist inventories and pip checks for all nine jobs. Four Ubuntu legs then passed the full installed wire suite. Windows failed only the stream witness and macOS only the fixture chain. The targeted f69d662 rerun passed installed runtime checks on Windows and macOS 3.14 without altering the installer. [Nine installs](https://github.com/nabedra/container-apps/actions/runs/47721439398), [targeted installed runtime](https://github.com/nabedra/container-apps/actions/runs/47722653977). The December 7 WSL wheel passed all 16 selected T8 tests under CPython 3.11–3.14 and each run reported zero unexpected import roots. A rebuilt wheel with an added requests import failed in an otherwise dependency-free venv. The same artifact installed and passed the inventory check on all four native Windows interpreters. Avast replaced the forwarded certificate with an untrusted issuer, preventing the native live suite from starting. [Environment matrix](../laptop-2026-12-07/README.md), [dependency control](../laptop-2026-12-07/runtime-dependency-control.txt). The later full WSL T8 replay passed all 17 test cases per interpreter on 3.11–3.14 and reported no unexpected import roots. [Full local matrix](../laptop-2026-12-07/README.md).
- Outstanding: Complete the full native Windows live run and post-run import census on the verified fixture endpoint.
- Performance: No separate performance obligation.
