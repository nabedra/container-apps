# PYEDGE-006

## Code and performance review

- Verdict: PASS
- Source: `specs.py#Blueprint.save/load/validate and transport.py#Transport.request/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The scoped three-voter fleet at 28d5d93 validated, saved, loaded, planned, applied and exported 4,089,446 bytes of seed-1 blueprint with zero replicas. Applying exactly 4,194,304 bytes also succeeded. Both 4,194,305 and 4,299,161 bytes raised ValidationError and preserved revision 41. The 1 MiB SDK upload-cap scratch build failed live apply as intended. [Live acceptance and control](https://github.com/nabedra/container-apps/actions/runs/47724004551/job/146318964447). The December 7 replay validated, planned, applied and exported 4,089,446 bytes. Exact 4,194,304 bytes also applied. Both 4,194,305 and 4,299,161 bytes returned ValidationError and preserved revision 43. The earlier hosted 1 MiB cap witness detected the deliberate mutation. [WSL measurements](../laptop-2026-12-07/live-observations.jsonl).
- Outstanding: none
- Performance: On hosted Python 3.11, 4,089,446 bytes validated in 0.358 ms, planned in 43.4 ms and applied in 208.8 ms with 8,189,779 B peak traced apply memory (2.00×). Exact 4 MiB applied in 227.4 ms. 4 MiB + 1 and 4.1 MiB were rejected in 17.1 ms and 16.0 ms.
