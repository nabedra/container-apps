# PYCOR-019

## Code and performance review

- Verdict: UNVERIFIED
- Source: `transport.py#_lines and handles.py#PodInstance.logs/_log_line`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: _lines previously dropped blanks. The repair strips only the line ending and yields empty strings. The added wire test asserts 10,000 strings, 1,999 blanks, malformed UTF-8 replacement, five 16 KiB lines and one request. [Round-one framing evidence](https://github.com/nabedra/container-apps/actions/runs/47718474090).
- Outstanding: The real HTTPS fixture passed all 10,000 mixed lines in one request, including 1,999 empty lines and five 16 KiB lines. Timed live follow, numbered output continuity and the dropped-empty-line mutation remain. [Wire witness](https://github.com/nabedra/container-apps/actions/runs/47740751649/job/146371143339).
- Performance: Follow line delivery must be within 200 ms, unmeasured.
