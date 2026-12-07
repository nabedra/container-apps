# PYCMP-003

## Code and performance review

- Verdict: UNVERIFIED
- Source: `status.py#Quantity.from_dict`, `status.py#ClusterStatus.from_dict`, `transport.py#Transport.request`, `specs.py#_validate_decoded_spec`, and `units.py#parse_duration`/`parse_size`. Resource quantity decoders check numeric shapes, and transport converts network and TLS failures to the published classes. Direct spec and unit decoders validate malformed input while preserving Python's wrong-signature error.
- Verification: At `ddccc392`, `review_fault_matrix.ExceptionMatrix` and the real HTTPS protocol suite passed all 1,200 calls (40 named faults × 30 public calls), 50 invalid constructor values and the exact eight-class MRO. A scratch build leaking `ssl.SSLError` failed on an untrusted leaf before authentication as intended. A separate direct decoder witness covers nine additional inputs plus successful calls and `TypeError` on missing arguments. [Hosted matrix and scratch controls](https://github.com/nabedra/container-apps/actions/runs/47731979026).
- Outstanding: Verify the additional direct decoder witness on the hosted runner at the current source revision. The earlier assertions do not cover direct converters outside the fault grid.
- Performance: No separate timing threshold in this rubric.
