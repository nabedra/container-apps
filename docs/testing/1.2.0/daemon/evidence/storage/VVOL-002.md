# VVOL-002 retained identity, adoption and disposal

The WSL Docker fixture ran three voting controllers and one worker. The [loop-backed run](VVOL-003.md) shows a detached external block disk becoming retained, a reviewed adoption binding the original ID and name to slot zero, and reattachment preserving the ext4 UUID, original incarnation and 64 MiB canary SHA-256. A later disposal kept the inventory entry in `deleting` until the provider removed the backing image and confirmed that specific request.

The first adoption-versus-disposal race batch ran on executable SHA-256 `353aa9b9c14c9e7f221977aedb93f5b598e1e37ad2cafe1464a3a8c4cc418c03`. Twenty-one schedules finished with exactly one winning claim each. Eleven adopted and ten disposed. The batch ended early after controller `m2` twice logged `sqlite: database is locked` during committed Raft apply and restarted, at term 53 and log indices 2211 and 2239. The race harness used public HTTPS requests and read local canary files. The Raft log metadata was collected after the faults. The candidate had opened a deferred Raft apply transaction while deployment previews could stage writes on a separate connection. The fix acquires the SQLite write lock at the start of Raft apply and snapshot installation.

On the rebuilt executable SHA-256 `8ce4a5cb01dd68f1e01ef64b5638ce951ac8b0c0709c5ac9dffd483094ed402e`, all 50 seeded schedules from 34001 through 34050 finished with exactly one winner. Eleven adoptions bound the original physical ID and canary bytes without authorizing disposal. Thirty-nine disposals left the app absent and removed the file and inventory entry. The three voter journals recorded zero fatal apply or service errors during the rerun.

Local storage with default retention preserved the original incarnation, app, name, slot, machine, physical ID, 64 MiB canary and 128 MiB disk charge through app removal and daemon restart. The drain refusal identified the retained physical ID. Live, mismatched, duplicate, non-admin and already claimed adoption attempts failed. The preview named the binding without reserving or advancing the revision. The reviewed commit bound the original ID and hash, and replay with the same idempotency key and a different controller returned the original receipt. A preview became invalid once the target was claimed for disposal. A healthy local `retain=false` control removed the file, row and charge in 2.702 seconds.

With the pinned daemon stopped, local disposal left the same ID in `deleting`, refused an adoption, and preserved the 128 MiB charge and canary through five observations over 20.68 seconds. After the daemon returned, the file and row disappeared and the charge returned to zero.

Successful retained shared NFS, durable usage charge reporting, absence of adoption instructions during rollback, permanent provider deletion failures, and explicit mutation controls remain open. The [fixture limits](VVOL-001.md) also apply to shared-volume reuse.

- [Local adoption and disposal reproducer](../../helpers/storage/VVOL-002/retained.py)
- [Seeded race reproducer](../../helpers/storage/VVOL-002/races.py)
- [Completed pre-fix races](assets/VVOL-002/pre-fix-races.jsonl)
- [Pre-fix controller journal](assets/VVOL-002/pre-fix-controller.txt)
- [Pre-fix Raft entry metadata](assets/VVOL-002/pre-fix-raft-entries.json)
- [All 50 post-fix races](assets/VVOL-002/post-fix-races.jsonl)
- [Post-fix voter error counts](assets/VVOL-002/post-fix-controllers.txt)
- [Local retention, review and cleanup trace](assets/VVOL-002/retained.jsonl)
- [Pinned-daemon cleanup trace](assets/VVOL-002/offline-disposal.jsonl)

```bash
export LIVE_PREFIX=nca-v3batch LIVE_SUBNET_PREFIX=172.31.237
suite=docs/testing/1.2.0/daemon
export PYTHONPATH=sdk/python/src:$suite/helpers/coordination:$suite/helpers/storage/VVOL-003:$suite/helpers/storage/VVOL-002
python3 -B "$suite/helpers/storage/VVOL-002/retained.py"
python3 -B "$suite/helpers/storage/VVOL-002/races.py"
```
