# PYCOR-019

## Code and performance review

- Verdict: PASS
- Source: `transport.py#_lines and handles.py#PodInstance.logs/_log_line`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: _lines previously dropped blanks. The repair strips only the line ending and yields empty strings. The added wire test asserts 10,000 strings, 1,999 blanks, malformed UTF-8 replacement, five 16 KiB lines and one request. [Round-one framing evidence](https://github.com/nabedra/container-apps/actions/runs/47718474090). The installed HTTPS corpus matched 10,000 mixed lines, including blank lines, CRLF, non-ASCII text, replacement of invalid UTF-8 and a 16 KiB line. All ten paced lines arrived within 42 ms of send, with follow=1 on the request. The live workload yielded all 10,000 numbered lines in order. The rebuilt empty-line filtering wheel failed the 10,000-line assertion. [Wire suite](../laptop-2026-12-07/wire-observations.jsonl), [paced and live stream](../laptop-2026-12-07/log-observations.jsonl), [negative wheel](../laptop-2026-12-07/control-drop-empty-log-v2.txt).
- Outstanding: none
- Performance: Follow line delivery must be within 200 ms, unmeasured.
