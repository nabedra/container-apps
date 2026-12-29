# Sandbox disk store

The controller signs S3 requests for the declared bucket in its own region.
The [controller policy](../../aws-handler/policies/sandboxes.json) allows
object reads and writes. The worker has no bucket role. It receives a
two-minute URL per object over the authenticated peer connection. Treat
those URLs, the block capabilities and the object keys as secrets.

## Which copies count

A generation is one immutable description of a disk. Its manifest records
the disk size and the position, checksum and random access token of each
nonzero 4 MiB block. The worker freezes the guest just long enough to make
a local copy. It compares that copy with the last committed manifest,
uploads changed blocks, and writes the new manifest last. Manifests and
blocks use separate AES-256-GCM keys derived from the controller vault.
The worker checks each block against the manifest during recovery and
publishes the reconstructed disk only after all checks succeed.

The worker starts a copy on first run, schedules the next one four minutes
from capture to allow a minute for transfer, and also copies at sleep and
save. A slow disk or a storage outage can extend that interval. Check
`copied_at` and `reason` on the sandbox. A sleeping disk stays local until a
copy of its final state succeeds. A named save whose upload fails stays
pinned locally with `stored=false`.

## Retention

Every object is under `nca-sandboxes/v1/<cluster UUID>/`. In a consistent
controller backup, read the JSON `record` in the `sandbox` and
`sandbox_snapshot` tables. Each non-null `generation` names
`manifests/<id>/<generation>` under that prefix. Retain all of these
manifests, including the previous generation while a sleep copy is pending.
The same rule applies to every older backup that may still be restored.

Each authenticated manifest lists the capabilities used by
`Signer::block` in `daemon/src/state/sandboxes/worker/storage.rs` to
resolve the corresponding `blocks/<opaque ID>` with the vault. Blocks can
be shared across generations and named saves. Object age and the presence
of a newer manifest cannot establish that an object is unused.

There is no automatic garbage collection or object listing in this version.
Superseded generations, deleted saves and interrupted uploads can leave
billed objects. Do not apply age-based expiration to this prefix. Retain
the entire prefix while the cluster or any recoverable backup depends on
it. A future collector must also protect transfers in progress.
