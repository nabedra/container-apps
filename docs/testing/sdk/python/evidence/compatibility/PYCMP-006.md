# PYCMP-006

## Code and performance review

- Verdict: UNVERIFIED
- Source: `credentials.py#contexts_path, specs.py#Blueprint.load/save, transport.py#Transport._new_conn`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The stdlib-only wheel used normal HTTPS on hosted Ubuntu Python 3.11–3.14 and on Windows/macOS Python 3.14 after the cross-platform repairs. The Windows timeout traced to cancellation of a pending SSL read. The macOS failures traced to fixture certificate generation with OpenSSL 1.1.1; the repaired fixture verifies the chain under OpenSSL 3 before SDK calls. [Targeted Windows job](https://github.com/nabedra/container-apps/actions/runs/47722653977/job/146313733690), [targeted macOS job](https://github.com/nabedra/container-apps/actions/runs/47722653977/job/146313733637). The WSL live T8 selection passed under all four supported Python versions. All four native Windows CPythons saved identical blueprints, and WSL loaded them with equal dataclass content and multibyte value. Windows reached the TLS listener but received an Avast substitute certificate that the SDK refused. [Environment matrix](../laptop-2026-12-07/README.md), [transferred blueprint](../laptop-2026-12-07/windows-blueprint.json).
- Outstanding: Run native Windows T8 over a trusted, direct fixture path. Run the macOS live-recorded response replay and fcntl negative control.
- Performance: No separate performance obligation.
