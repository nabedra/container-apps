# Limits that count what is reserved

A company gives each environment a limit. Until 1.3.0 a quota counted the most each pod may take, so 4 CPUs and 8 GiB held two pods that reserve 128 MiB and may take 2 CPUs and 1 GiB. With 1.3.1 they hold 64.

## What changes

- **Two more limits in a quota:** `reserved_cpu_milli` and `reserved_memory_bytes`. They count what the pods of the group reserve. `cpu_milli`, `memory_bytes` and `pods` stay as they are: they bound what an account can spend.
- **A least for each pod:** it counts with at least 0.05 CPU and 64 MiB, whatever it reserves. In the two new limits, on its machine, and when the cluster decides whether it needs another machine. A pod that reserves nothing still takes something, and without a least any number of them would fit.
- **No maximum.** What a pod may take at most counts for nothing here, and nothing limits how large a pod may be.
- The least is for counting only. What an app declares, what its pods show, what the container gets and the usage records stay as declared. An app that is stopped or asleep has no pods and counts as nothing.
- A pod that waits says why: `env=production reserves 3.95 of its quota of 4 cores and this pod needs 0.1`.

## Design

One function, `at_least` in `daemon/src/state/least.rs`, says what a pod counts for. The scheduler, the job pass, the check in `Allocate`, the shortage pass, the machine's `allocated` and the quotas use it. Sandboxes and the pool for handler runs count as before.

**Older versions in the cluster.** Every controller has to judge a command alike, and 1.3.0 counts what is reserved. So the least starts with one entry of the log: the one after which every machine runs 1.3.1. It leaves a row in the new table `pod_least`, and everybody who applies a later entry reads it. Until then the API refuses the two new limits, so a 1.3.0 controller never gets a command with them. They are in a table of their own, `quota_reserved`, because a 1.3.0 controller copies the tables it knows from a snapshot column by column.

**After the update** nothing that runs is stopped or moved. A machine that is over because its pods now count more gets no new pods until it has room. An app with a disk that somebody restarts there runs on until its new pod has room ([failed updates](failed-updates.md)). An app with a local disk that sleeps, and small cron runs, can also wait until other pods have left that machine. This only concerns clusters with pods that reserve less than 0.05 CPU or 64 MiB: elsewhere pods count as before.
