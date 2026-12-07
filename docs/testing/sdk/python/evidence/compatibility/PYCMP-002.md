# PYCMP-002

## Code and performance review

- Verdict: UNVERIFIED
- Source: `errors.py#error_from_response and transport.py#Transport.request/stream`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The wire suite passed the 70 code/route combinations plus three malformed or unknown envelopes. The baseline incorrectly used the HTTP status to classify non-JSON 404. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Live revoked/read/missing/conflict/server-invalid/no-quorum outcomes and raw client comparison. A targeted unavailable-map mutation remains pending.
- Performance: Request recorder showed one request for each complete error on these ten routes.
