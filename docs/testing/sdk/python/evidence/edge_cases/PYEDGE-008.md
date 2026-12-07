# PYEDGE-008

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#ListResult._fetch and __iter__`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Wire check passed both the empty-page-with-token recovery and TransportError on a repeated token within two requests. The baseline silently ended on the repeated token. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540). With L=100, ordered live secrets and events covered both collections at 0, 1, 99, 100, 101, 200 and 201 results, with no gaps or duplicate entries. Each empty result required one discovery request. The installed scripted test passed the empty-intermediate and repeated-token cases. [Boundary counts](../laptop-2026-12-07/paging-boundaries-observations.jsonl), [scripted suite](../laptop-2026-12-07/wire.txt). The rebuilt client stopping on the first empty page failed the installed scripted case as required. [Matched control](../laptop-2026-12-07/control-empty-v2.txt).
- Outstanding: Clarify the zero-item request threshold. Both empty live collections took one discovery request, while ceil(0/L) is zero.
- Performance: Scripted repeated token capped at two requests. Live ceil(N/L) page counts unmeasured.
