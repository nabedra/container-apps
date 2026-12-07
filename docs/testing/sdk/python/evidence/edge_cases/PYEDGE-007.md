# PYEDGE-007

## Code and performance review

- Verdict: PASS
- Source: `specs.py#Pod.to_dict and transport.py#Transport.request`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: Original live wording required the identical 131,072-byte env value used by the mock. The EDGE-014 limit is 131,072 bytes for NAME=value plus trailing NUL. The revised criterion verifies each distinct boundary. Real HTTPS passed all 30 Unicode values and a mock-accepted 131,072-byte value across the relevant fields, with NUL and oversize locally rejected. The Latin-1 scratch mutation failed. On the real fleet a 131,055-byte multibyte value was recovered from the running container and blueprint export, and the 30 small label/env values matched. A 131,073-byte total entry was refused with a server request ID and no revision or blueprint change. [Live boundary](https://github.com/nabedra/container-apps/actions/runs/47724004551/job/146318964447), [wire and control](https://github.com/nabedra/container-apps/actions/runs/47724538353/job/146319617495). The installed December 7 wire and live reruns preserved the exact 131,055-byte multibyte value. Its 131,072-byte complete environment entry reached a running process and matched blueprint export. One encoded byte beyond the limit was safely rejected with a request ID and no revision advance. [Live measurement](../laptop-2026-12-07/live-observations.jsonl), [wire suite](../laptop-2026-12-07/wire.txt).
- Outstanding: none
- Performance: Accepted value was 131,055 bytes and the complete entry was 131,072 bytes. The mock preserved a separate 131,072-byte value. Exactly one excess encoded byte triggered rejection before commit.
