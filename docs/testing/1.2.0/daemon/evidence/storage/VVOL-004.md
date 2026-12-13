# VVOL-004 · BLOCKED

On 2026-12-12 the operator restricted verification to local fixtures and explicitly excluded a billable AWS rehearsal. The [frozen gate](../../rubrics/storage.csv) requires a live isolated rehearsal with the packaged image digest, provisioning and joining EC2 workers, EBS sentinel recovery, EFS sharing, failover and a final cleanup inventory.

There is no approval for those cloud effects. No AWS resources were created for this evaluation. Local provider results alone cannot satisfy this gate. The factory requires an explicit image and the candidate must remain unpublished.

## Local responder replay

The supplemental packaged run passed the same 26 positive cases and detected the expected duplicate in the event-ID token control. The positive cases recorded zero duplicate resources, zero worker-bound breaches and 11 accepted volume terminal transitions across 11 operations. The attachment started 1.1503 seconds after eligibility. Drain and cleanup completed at 605.4822 seconds of simulated elapsed time. The replay still uses scripted controllers and advances the drain clock.

The local candidate was built with `aws-handler/Dockerfile`. Its OCI index SHA-256 is `c80ae466998e5ff8a0379009b9500352799b85598cd1859905906146cd554a7f`, and its Linux amd64 manifest SHA-256 is `dddc0db58d7f463e2e958e8759105704427a657293fb13023ab8f45231b8b7ee`. The disposable registry returned the original index bytes. The local Docker engine pulled that digest and ran the image with `--network none`, the Dockerfile's UID 65534, Python 3.12.16 and the image's installed SDK, boto3 1.35.99 and botocore 1.35.99. Each attempt used `/app/aws_handler.py`, or a temporary copy for the negative control, and the same fail-closed loopback guard as the source run. [OCI index](assets/VVOL-004/provider-manifest.json) · [Packaged replay trace](assets/VVOL-004/packaged-replay.jsonl) · [Packaged replay helper](../../helpers/storage/VVOL-004/replay-packaged.sh)

Run the packaged replay with the verified reference already in the local Docker cache and pass the corresponding fixture registry reference at the same digest.

```bash
bash docs/testing/1.2.0/daemon/helpers/storage/VVOL-004/replay-packaged.sh \
  "$cached_digest_ref" "$fixture_digest_ref" > packaged-replay.jsonl
```

### Earlier source replay

The local run passed 26 positive cases and detected the expected duplicate in one negative control. The positive cases recorded zero duplicate resources, zero worker-bound breaches and 11 accepted volume terminal transitions across 11 operations. One repeated callback was acknowledged without accepting another transition.

The source fixture invokes the responder's process entry point and the real v3 Python SDK. It sends signed EC2 and EFS requests through boto3 to a provider double and daemon calls to scripted loopback HTTPS endpoints. Docker used the cached Python 3.12.16 base with networking disabled. The fixture required an interface inventory containing only loopback, installed the existing Python socket guard, and started each attempt with synthetic credentials and an allowlisted environment. boto3 1.42.8 and botocore 1.42.97 came from a pre-existing offline installation. [Replay script](../../helpers/storage/VVOL-004/replay.py) · [Provider double](../../helpers/storage/VVOL-004/provider.py)

The matrix covers the factory contract, CPU and memory sizing, architecture and largest-pod constraints, unsupported labels, enrolled workers and pending joins, replay and growth, both worker bounds, subnet priority and zone validation, template ID and name, attempt budgets, and drain outcomes. The idle responder reads the fixture's current `worker_count` via `GET /v3/machines/{id}/drain` before and after the drain. Stale notices at the floor left the worker in place. [Recorded matrix](assets/VVOL-004/local-replay.jsonl)

The provider accepted mutations and closed connections before sending reply bytes. The next attempts used a replacement HTTPS controller backed by the same fixture state. The trace compares IDs, arguments, client tokens and callbacks for EC2 launch, EBS create, attach, detach, resize and delete, and EFS access-point creation and deletion. An EBS create replay remained idempotent when a stale tag lookup hid the accepted disk and a new notice reached the replacement. Both create calls used identical arguments, including the request-scoped tag and token. Shared attach returned the same NFS export and access-point ID as creation. The event-ID token control, run against a temporary copy of the handler, produced two distinct EFS access points and triggered the duplicate detector.

In the concurrent case, attach reached the provider 1.9513 seconds after eligibility while drain was still running. After the fixture advanced the idle attempt's clock by 600 seconds, the attempt completed drain, termination and removal at 604.0799 seconds of simulated elapsed time. Controller replacement uses scripted endpoints, worker enrollment is fixture state, and NFS resolution is checked as an address. The packaged responder digest, live provider behavior, live daemon and controller failover, ten minutes of wall-clock overlap, EBS sentinel recovery, and EFS sentinel reads remain unverified by this run.

Run from the repository root in an environment with the cached base and an offline Python dependency directory containing boto3, botocore and their dependencies.

~~~sh
docker run --rm --pull=never --network none \
  -v "$PWD:/repo:ro" \
  -v "$PWD/docs/testing/1.2.0/daemon/evidence/storage/assets/VVOL-004:/evidence" \
  -v "$VVOL004_PACKAGE_DIR:/offline:ro" \
  -e PYTHONPATH=/offline \
  -e VVOL004_OFFLINE_PACKAGES=/offline \
  -e PYTHONDONTWRITEBYTECODE=1 \
  python:3.12-slim \
  python /repo/docs/testing/1.2.0/daemon/helpers/storage/VVOL-004/replay.py \
  --out /evidence/local-replay.jsonl
~~~
