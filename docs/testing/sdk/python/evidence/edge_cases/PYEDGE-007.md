# PYEDGE-007

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Pod.to_dict and transport.py#Transport.request`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Original live wording required the identical 131,072-byte env value used by the mock. The daemon EDGE-014 limit is 131,072 bytes for NAME=value plus trailing NUL, so a named entry containing that value cannot pass. The approved criterion now distinguishes the 131,072-byte value mock from the largest valid multibyte process entry. The new tests exercise 30 values, NUL and oversize locally, exact wire value preservation, live export/exec and one-byte-over unchanged state.
- Outstanding: Run the wire, Latin-1 mutation and live process checks on the same review source.
- Performance: 128 KiB exact/over-one boundaries unmeasured.
