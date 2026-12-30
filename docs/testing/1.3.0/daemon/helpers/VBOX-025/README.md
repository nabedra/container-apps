# VBOX-025

Use the [VBOX-023 prerequisites](../VBOX-023/README.md) with a fresh
Linux x86_64 clone, a staged runtime and its Python fixture image. Also
provide a Python interpreter with botocore for the AWS handler. Reserve
the exclusive guest and timing slot. Start below one-minute load 8.
The two real periodic intervals take about eight minutes in total.

```bash
h=docs/testing/1.3.0/daemon/helpers/VBOX-025
bash "$h/build.sh" ../build-025
bash "$h/run.sh" ../build-025 "$proof" "$stage" vbox023-python:da3428a54 "$provider_python"
```

The driver links the candidate daemon with its integration endpoints.
VBOX-024 signs a private release and substitutes the fixture trust root
in a temporary copy. VBOX-013 supplies the worker's bridge and LinuxNet
policy. The app runtime, ingress and the controller network adapter use
repository doubles. A Docker registry and a private network namespace
serve the local cluster. Only worker processes have the XFS formatter.
A two-second capacity grace period keeps the first request short. The
storage timer runs unchanged.

The controller submits a real sandbox before any worker joins. The
provider helper replays the resulting event through the AWS handler
with synthetic type descriptions. Each case offers one advertised
x86 type alongside smaller AMD and Graviton alternatives. For ordinary
demand, omit the sandbox flag and select each processor architecture.
Record what reaches RunInstances. No AWS requests leave the fixture.

The controller alone receives a temporary role from the metadata
fixture. Separate worker endpoints return no role credentials. The
receiver verifies each URL's SigV4 signature, method, path, headers,
expiry and the resource and actions of the shipped policy. A replay
against another bucket must fail both the signature and policy checks.
Object names, URLs and credentials stay out of the evidence. The
authenticated peer traffic is encrypted. The check observes the worker's
requests and the role service, and reads the grant contract in
[storage.rs](../../../../../../daemon/src/state/sandboxes/worker/storage.rs)
to distinguish per-object encryption material from AWS signing credentials.

The guest creates a 32 MiB file with numbered pages. At upload time the
receiver opens a read-only descriptor to the worker's unlinked frozen
disk copy. It locates contiguous file pages at a 4 MiB disk boundary.
The guest replaces exactly one such block. Compare every nonzero
block with the previous frozen copy, including filesystem metadata.
Compare changed counts with accepted PUTs, scan all ciphertext for
the two markers and verify the whole file checksum on a new worker.
The worker uses a new data directory after the old machine drains and
leaves. A successful restore requires actual block GETs.

Finally deny the role, check the locally saved snapshot and sleeping
disk, and ask to drain the worker. The API must show the failure and
keep the only usable local copies. The runner stops the fixture,
unmounts its volume and removes its private files on exit.
