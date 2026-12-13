# VVOL-003 durable volume callbacks

The WSL Docker fixture ran three voting controllers and one worker on executable SHA-256 `353aa9b9c14c9e7f221977aedb93f5b598e1e37ad2cafe1464a3a8c4cc418c03`. A scripted, local provider used a preformatted ext4 loop device for a persistent slot. A designated infrastructure job consumed notices, and a fixture infrastructure key supplied callbacks. No cloud API was used.

Create, resize, detach, attach and delete each had a distinct operation request ID on the same physical volume. For every operation, the fixture closed the HTTP connection without reading its reply after observing the durable operation receipt, stopped the leader, waited for a surviving voter to lead and sent five identical callbacks through two controllers. All 25 replies returned `200 {"applied":true}`. Inventory and matching event IDs were unchanged across each group of replays. The re-elected leader held one terminal receipt for each request. The fixture attached and detached the single device twice and deleted its backing file once. Callback resize verified the durable size change from 128 MiB to 192 MiB against a device already sized at 192 MiB.

No workload container or mount existed while the initial create and the later attach were pending. Malformed or irrelevant fields, incorrect attach identity, a volume ID in place of a request ID, an unknown request, and a read-only principal were refused. During pending delete, a conflicting detach and a conflicting attach were refused. An identical terminal detach replay returned success and left delete pending. The same ext4 UUID, physical ID and 64 MiB SHA-256 survived the reviewed reattachment.

A shared create refused absent or malformed NFS data and a block device field. A permanent failure survived a lost reply and a sixth leader change, with five identical callbacks returning the original success. The inventory exposed a digest reference in place of the synthetic confidential reason. Conflicting success and failure answers returned conflict. Redeploy produced a new request and physical ID, and an identical late failure reply left that request unchanged until a current callback cleaned up the fixture.

On the rebuilt executable SHA-256 `8ce4a5cb01dd68f1e01ef64b5638ce951ac8b0c0709c5ac9dffd483094ed402e`, two shared creates opened separate pending requests. A running infrastructure job's own attempt credential received `403 forbidden` when answering the other request and successfully failed its own request. The other request remained unchanged.

Removing the app with the failed create exposed a cleanup bug on that executable. The app returned 404 and the volume inventory was empty, but an external volume resource with no backing remained in the committed state. Both responder runs were terminal. Removing the idle responder returned `409 conflict` because that orphaned resource still required it.

On the corrected executable SHA-256 `477451bd883872c998b0c7794bba20bf9d06ebec4f54340a5ca6451bf25cc679`, removing a failed shared create and a separate zero-scale shared declaration left no orphaned volume resource. The responder could then be removed. The loop-backed control reran all five block operation replays and kept the backed record through app removal and reattachment, with the original ID, ext4 UUID and canary hash.

## Controlled clock and seeded failover

The supplemental Rust integration test ran the production Raft, volume publication and v3 callback code with three loopback voters and one simulated storage worker. The fixture advanced its process clock at the ten-minute publication boundaries and used a local signed HTTPS webhook as its designated responder. For each of create, resize, detach, attach and delete, the leader published one original and one repeat. Its successor published the second repeat. All 15 publications used distinct event and delivery IDs. Each operation kept its request ID and target throughout. All voters agreed on the pending state, and create and attach waited for valid completion before the workload started.

The fixture discarded six original HTTP responses after their receipts committed, including one permanent failure. Five concurrent fresh HTTP requests through the two surviving voters reproduced each original outcome. The 30 replays added zero notices, volume changes, provider actions, mounts or starts. The lifecycle recorded eight distinct requests on one simulated block volume, with three mounts, three unmounts and one grow to 192 MiB. The fixture also changed the worker's committed provider identity and confirmed a `409` with the original create still pending. Both a conflicting stale attach and an identical terminal replay left a superseding attachment unchanged.

The permanent failure exposed a digest reference in place of its canary. An independent open create published and delivered a repeat during each of three ten-minute intervals. The failed create kept its original event and one delivery through all three intervals. Redeploy opened a fresh request. A stale identical failure returned the original success and a conflicting failure was refused. The current successful callback mounted the fresh backing and started its workload.

Twenty seeded orderings interleaved two identical failure callbacks, a competing failure callback, an unknown operation ID, a physical volume ID and a read-only principal around leader loss. Sixteen first terminal callbacks committed before election and four after. Each sequence recorded one terminal transition, zero mount changes and agreement across the three voters. A separately designated infrastructure job used its real attempt key to complete its own request and received `403` for a crossed request. The unrelated pending request stayed unchanged.

Both negative controls ran in separate loopback fixtures using the same executable. The volume-ID control remapped a late detach to the current request on that physical volume. The callback incorrectly advanced delete and the unchanged-state assertion failed. The receipt-loss control cleared the terminal receipt in the promoted voter's disposable database and the original-outcome assertion caught the changed HTTP replies.

- [Local provider and reproducer](../../helpers/storage/VVOL-003/callbacks.py)
- [Callback and failover trace](assets/VVOL-003/callbacks.jsonl)
- [Shared validation and permanent failure trace](assets/VVOL-003/shared-failure.jsonl)
- [Job authorization reproducer](../../helpers/storage/VVOL-003/job-scope.py)
- [Job authorization trace](assets/VVOL-003/job-scope.jsonl)
- [Orphaned resource and cleanup refusal](assets/VVOL-003/pre-fix-orphan.jsonl)
- [Final candidate block and shared callback regression](assets/VVOL-003/callback-regression.jsonl)
- [Failed-create and zero-scale cleanup regression](assets/VVOL-003/cleanup-regression.jsonl)
- [Production Rust integration fixture](../../../../../../daemon/tests/v3_volume_callbacks.rs)
- [Clock runner](../../helpers/storage/VVOL-003/run-clock.sh) and [trace extractor](../../helpers/storage/VVOL-003/extract-clock.py)
- [Publication, replay and seeded ordering trace](assets/VVOL-003/clocked-replays.jsonl)
- [Negative-control assertions](assets/VVOL-003/clocked-controls.jsonl)

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination
python3 -B "$suite/helpers/storage/VVOL-003/callbacks.py"
export PYTHONPATH=$PYTHONPATH:$suite/helpers/storage/VVOL-003
python3 -B "$suite/helpers/storage/VVOL-003/job-scope.py"
```

Run the controlled-clock fixture from the repository root on Linux with Cargo's offline dependencies available. The mutation runs should exit unsuccessfully. The extractor verifies the intended assertion in each run and writes the linked traces.

```bash
driver=docs/testing/1.2.0/daemon/helpers/storage/VVOL-003
logs=$(mktemp -d)
CARGO_INCREMENTAL=0 nice -n 10 bash "$driver/run-clock.sh" > "$logs/baseline.log" 2>&1
binary=$(sed -n 's/^ *Running tests\/v3_volume_callbacks\.rs (\(.*\))$/\1/p' "$logs/baseline.log")
for control in match-volume drop-receipt; do
    if VVOL003_TEST_BINARY="$binary" VVOL003_CONTROL="$control" \
        nice -n 10 bash "$driver/run-clock.sh" > "$logs/$control.log" 2>&1; then
        exit 1
    fi
done
python3 -B "$driver/extract-clock.py" "$logs/baseline.log" \
    "$logs/match-volume.log" "$logs/drop-receipt.log"
```
