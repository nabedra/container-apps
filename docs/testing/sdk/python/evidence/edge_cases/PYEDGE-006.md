# PYEDGE-006

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Blueprint.save/load/validate and transport.py#Transport.request/_exchange`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The original fleet fixture kept prior applications because it used the default non-pruning apply, so its full-blueprint equality failed. The scoped fixture uses prune=True and tests exact size. At 45d2a75 all four hosted live suites passed. Python 3.11 installed wheel applied and read back 4,089,446 and exactly 4,194,304 bytes with zero replicas. The daemon rejected 4,194,305 and 4,299,161 bytes with ValidationError and preserved revision 41. [Original fleet](https://github.com/nabedra/container-apps/actions/runs/47718921540), [45d2a75 live](https://github.com/nabedra/container-apps/actions/runs/47720770054/job/146308762900).
- Outstanding: A 1 MiB SDK upload-cap negative control is still required.
- Performance: On hosted Python 3.11, 4,089,446 bytes validated in 0.063 ms, planned in 35.2 ms and applied in 134.1 ms, with 8,189,451 B peak traced apply memory (2.00×). Exact 4 MiB applied in 137.9 ms. 4 MiB + 1 and 4.1 MiB were rejected in 14.4 ms and 17.8 ms.
