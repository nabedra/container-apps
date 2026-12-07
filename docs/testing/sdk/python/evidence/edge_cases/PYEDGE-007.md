# PYEDGE-007

## Code and performance review

- Verdict: UNVERIFIED
- Source: `specs.py#Pod.to_dict and transport.py#Transport.request`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Outbound JSON escapes Unicode under default ensure_ascii, which preserves code points on decode. There is no pod env NUL or byte-boundary check in the SDK. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Thirty scripted Unicode values plus 128 KiB, the same values through live env/labels, NUL and oversize validation/no truncation, Latin-1 mutation.
- Performance: 128 KiB exact/over-one boundaries unmeasured.
