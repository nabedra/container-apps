# VCTL-007 · PASS

[Initial run](assets/VCTL-007/run1.jsonl) · [Targeted diagnosis](assets/VCTL-007/run2.jsonl) · [Claim controls](assets/VCTL-007/controls.jsonl) · [Helper](../../helpers/VCTL-007/check.py)

Linux clone at `4015c102416c5cc1b84ea86316e865ac8e1e5979`, including the final 1.2.9
installer teardown changes. The 1.2.10 binary from `4c64ad672` had identical daemon
sources and SHA-256 `037b43fba29886fd032efb5bf7fd10e621919975d67ced71240a69ce9fdd99fc`.
WSL Ubuntu, Docker 29.1.3, isolated Debian systemd machines with 1.5 CPUs and 2 GiB each.
The bundled provider, node operations, daemon and handler ran locally. Docker supplied
prepared machines. Local doubles supplied cloud APIs, metadata, target health and secret
storage. The simulator captured the scaler deployment and simulated the handler's cluster
transport. Live AWS installation and teardown remain outside this record.

- Regenerating in a temporary directory matched all 30,918 Small and 49,658 Resilient
  bytes. Small created one public setup host and requested zero more.
- Resilient planned two missing controllers and three ingress workers after setup.
  Three actual voters agreed on membership in three simulated zones. Each zone also had
  a separate ingress worker. Launches matched the plan's subnet, instance profile and
  security groups. The templates restricted join reads by instance, kept provisioning
  permissions on controllers and exposed app traffic through the load balancer.
  Only voters registered for the private API. All three ingress nodes passed their actual
  readiness check before HTTP and HTTPS registration. Nine registrations in total.
- Five claims went through instance-tagged private storage and join stdin. All five
  secrets were deleted. No invitation or administrator value appeared in command scripts,
  installation state or command replies. Replaying a launch returned the same instance.
  A second execution on the same stack returned identical outputs with zero extra launches.
- Two simultaneous requests via different voters returned the same reservation for
  controller cB in us-east-1b with its previous machine ID. Another administrator received
  zero reservations. The installer launched one replacement. The race stopped at launch.
- One controller and 500 simulated joined worker identities in the disposable state
  database yielded target three and a shortage of two. Both zero budget and an
  infrastructure caller with budget two produced zero reservations or launches.
  The latter received HTTP 403 `forbidden`. An authorized budget of two requested exactly
  two controllers in the remaining zones.
- A separate clean machine bound a single-use controller invitation (HTTP 201). A different
  instance 9,823 ms before expiry and a fresh claim 343 ms after expiry both received
  HTTP 409 `conflict`, measured against the daemon's deadline on its host.
- A capacity event requesting controller privileges reached the SDK as one worker
  invitation and launched one ordinary worker without an instance profile. Idle and
  lost events targeting a controller, or a worker becoming trusted while the handler
  waited, produced zero terminations and zero removals.

## Diagnostic limits

The initial EC2 double omitted a launch read-back. The first infrastructure CLI assertion
also failed without saving its error category. The targeted run provided the read-back and
captured the daemon's HTTP denial directly. It then hit an **extra** positive claim on
the synthetic 500-worker database after the two requested placements were observed.
The CLI exited 1 with `unavailable`. The cause is unresolved. A five-second reservation
expiring normally would give `conflict`, and confirmation has a five-minute window.
The failed call was not repeated. The two unexecuted rejection probes ran separately.
A future investigation should capture daemon health and distinguish issuance from
confirmation on a population built through normal enrollment.

## Reproduction

Use an isolated Linux clone with the local `nca-live-machine:1` image, Python with
boto3 and PyYAML, and a relocatable CPython 3.11 tree mounted read-only inside the
machines. Set `NCA_BIN` to the absolute binary path and `PY_HOME` to that tree.
Use an environment without AWS credentials. The helper uses internal subnet
`172.31.207.0/24`.

```sh
d=docs/testing/1.2.10/daemon/helpers/VCTL-007
python3 -u -B "$d/check.py"
```

The targeted invocation used `check.py --diagnose` for the worker handler and
external provisioning only. If the synthetic positive claim stops the checks before
the two rejection probes, run `python3 -u -B "$d/controls.py"` for those probes alone.
