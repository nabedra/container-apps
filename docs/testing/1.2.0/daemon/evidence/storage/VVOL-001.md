# VVOL-001 local slot identity and scratch lifecycle

The WSL Docker fixture ran three voting controllers and one worker on executable SHA-256 `353aa9b9c14c9e7f221977aedb93f5b598e1e37ad2cafe1464a3a8c4cc418c03`. A three-replica app placed slots on three live hosts, with 128 MiB of local storage and 96 MiB of scratch per pod. Each mount held a synced, independently marked 64 MiB canary.

Scaling from three replicas to one left slot zero running. Slots one and two became detached. Each kept its physical ID, file hash, home machine and 128 MiB disk reservation. Old scratch directories disappeared within 60 seconds. Scaling back to three replicas restored the original local hashes from the same directories and initialized new scratch directories. A rolling replacement repeated the distinction for all three slots. Restarting the daemons on the three home hosts preserved local IDs and bytes.

Growing the live local volumes to 192 MiB increased each machine's charge by exactly 64 MiB with the same physical IDs. Shrink, in-place type change and oversize growth all failed without changing inventory or allocated disk. An explicit `retain=false` on an ephemeral declaration failed. App removal discarded the local `retain=false` disks and current scratch within 2.63 seconds of the removal response and returned disk allocations to their initial values.

The [loop-backed callback run](VVOL-003.md) adds one external block slot, a real unmount and reattach, a preformatted ext4 canary, and matching UUID and hash. Shared NFS writers, two-zone placement, runtime and host reboot, partition and fencing thresholds, seeded interleavings, writer intervals and mutation controls remain open. The offline WSL fixture lacks the NFS mount helper, an active NFS server and a cached server image. The Docker machines share one kernel. The remaining reboot and fencing trials need independently restartable hosts with a shared export.

- [Local slot reproducer](../../helpers/storage/VVOL-001/local-slots.py)
- [Live slot, device and allocation trace](assets/VVOL-001/local-slots.jsonl)

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination:$suite/helpers/storage/VVOL-003
python3 -B "$suite/helpers/storage/VVOL-001/local-slots.py"
```
