# VBOX-007

Use the [VBOX-005 prerequisites](../VBOX-005/README.md) in a fresh Linux
clone. Keep this host's systemd sandbox slot exclusive. Use the restored
engine, tools disk and matching notices from the 1.3.0 release inputs.
Start below a one-minute load of 8.

```bash
h=docs/testing/1.3.0/daemon/helpers
b=../build
bash "$h/VBOX-005/build.sh" "$b"
bash "$h/VBOX-007/run.sh" "$b" "$proof" "$stage" vbox023-python:da3428a54
```

The runner uses VBOX-005's DNS-enabled controller, Linux bridge, systemd,
KVM guests and two Docker listeners at their scheduled app addresses.
The app and ingress adapters use the integration doubles. The second
machine stays off. The signed private release gets up to ten minutes to
prepare the runtime and default Python image. Only temporary executable
copies trust the fixture release key.

Both teams create without a labels field. Compare all 16 by-name sandbox
operations plus snapshot deletion and creation from a named snapshot.
Compare full JSON responses after stripping the per-request ID. Compare
the before and after records in read-only SQLite and the last sandbox
event sequence. Use disposable values for the secret checks and retain
only the matching result. The admin reads a file from each guest after
the scoped calls.

Replace the red team's quota between cases. The app holds 3 cores, 7 GiB
and one pod at its limits. A guest adds one core, 1 GiB and one pod.
Release three simultaneous creates after all TLS connections open.
Check the full quota charge through the API. The machine reserves 250
millicores per virtual CPU, a separate value in the local holding table.
With only the pod limit set, growing from one core to two adds zero pods.
The two other cases request one extra unit of the limited resource.

Observe a command-list request wake a sleeper and queue. Check its
pending reason before sleeping the winner. Measure from before the sleep
request until a waiter is running. Inspect the event order and individual
holdings to check for overlap. If the wake is still queued, remove its
target during cleanup. This ends the waiting HTTP request with a 404.
