# PYCMP-004

## Code and performance review

- Verdict: UNVERIFIED
- Source: `sdk/python/pyproject.toml and package imports`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The build produced wheel and sdist and source imports are stdlib-only or relative. The first isolated matrix stopped before installation when its harness cleared the virtual environment. The repaired harness is now in hosted CI. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Installed results in every hosted interpreter and live T8 in an isolated venv. The rubric further requires actual WSL and laptop Windows runs, a post-suite module census and import mutation.
- Performance: No separate performance obligation.
