# PYCTL-001 · PASS

One local run of `ddaf4ab339b7a7695e4758cc671ee7dc6e99aea1` in a separate WSL2
Ubuntu 26.04.1 x86-64 clone with Python 3.14.4 and rustc 1.94.1. Two attempts
remained before the run. No fix or rerun. The helper built the 1.2.10 wheel
offline and verified the import came from its temporary installation. The
[run output](assets/PYCTL-001/run.txt) includes the wheel, generator and CLI
fixture SHA-256 hashes.

| Loopback HTTPS scenario | Observed |
| --- | --- |
| Owner, infrastructure caller, legacy server | One default lookup each. The invitation requested `auto`, `worker` and `worker`, respectively. The legacy lookup returned 404. |
| Explicit grants | One request each for `worker`, `controller` and `auto`. No default lookups. |
| Label or multiple uses | Both requested `worker`, preserving `rack=a` and two uses in their respective requests. |
| Lost response | The fixture issued an inactive invitation and dropped the reply. The SDK repeated the same body and idempotency key once. Only after the replay returned the invitation did the SDK confirm its ID. One issued, one confirmed, one active. |
| Negative control | The restricted caller requested `auto` once. The server returned 403. The SDK raised `ForbiddenError` without retrying as a worker. Zero issued, confirmed or active. |
| Machine reads | The old worker had no constraint or vote fields. The SDK inferred `worker` and false. The new controller retained its separate `auto` constraint and true vote. |

The HTTPS fixture served the output of the daemon's unmodified Rust
`bootstrap_script` function, compiled separately with fixture types. The
owner's returned script ran under `/bin/sh` with an old CLI fixture requiring
an explicit peer and a new one checking the invitation's embedded address.
Each received exactly `join --peer 127.0.0.1:7400 --token-stdin` and the
invitation plus a newline on stdin. Both exited 0 with empty stdout and
stderr. The CLI logs, SDK diagnostics, token representations and captured
output contained zero matches for the synthetic secrets, including when
the 403 response echoed the caller's key. This exercised simulated servers
and installed CLI interfaces. It did not download a binary or join a live host.

Run the [helper](../../helpers/PYCTL-001/check.py) from a Linux checkout
with pip, setuptools 77+, wheel, OpenSSL and rustc available locally.

```sh
python3 -IB docs/testing/1.2.10/sdk/python/helpers/PYCTL-001/check.py
```
