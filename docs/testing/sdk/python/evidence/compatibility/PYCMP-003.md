# PYCMP-003

## Code and performance review

- Verdict: FAIL
- Source: `status.py#Quantity.from_dict and ClusterStatus.from_dict; credentials.py#Credentials.ca_pem`. Python source paths are relative to `sdk/python/src/nabedra_container_apps` unless another directory is shown.
- Verification: The exact eight-class MRO and malformed revision regression passed. Quantity.from_dict still executes float(cpu) or arithmetic on unchecked nested contents. A successful resources response with a nonnumeric cpu can raise ValueError across the public resources call. [Baseline wire](https://github.com/nabedra/container-apps/actions/runs/47717959026), [repaired wire and build](https://github.com/nabedra/container-apps/actions/runs/47718474090), [installed and live matrix](https://github.com/nabedra/container-apps/actions/runs/47718921540).
- Outstanding: Run 40 faults over 30 public calls, 50 invalid spec constructions and the TLS exception mutation. Normalize all remaining incorrect standard exception escapes.
- Performance: Fault corpus completion times remain unmeasured.
