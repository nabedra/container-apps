# PYCMP-003

## Code and performance review

- Verdict: PASS
- Source: `status.py#Quantity.from_dict`, `status.py#ClusterStatus.from_dict`, `transport.py#Transport.request`, `specs.py#_validate_decoded_spec`, and `units.py#parse_duration`/`parse_size`. Resource quantity decoders check numeric shapes, and transport converts network and TLS failures to the published classes. Direct spec and unit decoders validate malformed input while preserving Python's wrong-signature error.
- Verification: At `ddccc392`, `review_fault_matrix.ExceptionMatrix` and the real HTTPS protocol suite passed all 1,200 calls (40 named faults × 30 public calls), 50 invalid constructor values and the exact eight-class MRO. A scratch build leaking `ssl.SSLError` failed on an untrusted leaf before authentication as intended. At `df59650`, the hosted matrix repeated the 1,200 calls and 50 constructor cases and passed nine additional direct invalid-input checks plus successful calls and `TypeError` on a missing argument. [Matrix and scratch controls](https://github.com/nabedra/container-apps/actions/runs/47731979026), [final parser round](https://github.com/nabedra/container-apps/actions/runs/47735285442/job/146353790140).
- Outstanding: none
- Performance: No separate timing threshold in this rubric.
