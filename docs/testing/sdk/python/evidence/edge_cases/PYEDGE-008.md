# PYEDGE-008

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#ListResult._fetch and __iter__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Wire check passed both the empty-page-with-token recovery and TransportError on a repeated token within two requests. The baseline silently ended on the repeated token. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: All live secrets/events population boundaries and stop-at-empty mutation.
- Performance: Scripted repeated token capped at two requests. Live ceil(N/L) page counts unmeasured.
