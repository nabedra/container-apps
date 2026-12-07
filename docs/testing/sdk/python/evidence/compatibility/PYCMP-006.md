# PYCMP-006

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#contexts_path, specs.py#Blueprint.load/save, transport.py#Transport._new_conn`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Paths use pathlib and the relevant I/O APIs are portable stdlib. Hosted Linux, macOS and Windows wheel/replay tests have been scheduled. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Laptop Windows to WSL, direct WSL suite, actual live-answer replay on macOS, Windows-to-Linux blueprint fixture and fcntl mutation.
- Performance: No separate performance obligation.
