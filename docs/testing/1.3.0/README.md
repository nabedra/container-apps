# 1.3.0 sandbox guarantees

Frozen on 2026-12-29 against the [sandbox plan](../../../plans/1.3.0/sandboxes.md)
and [build plan](../../../plans/1.3.0/sandboxes-build.md). The engine proof has a separate freeze.
These are product checks. An engine measurement alone cannot pass one.

## Results through 2026-12-30

**All 27 new records pass.** VBOX-024 does so with the owner's size decision below.
Each note names the build it covers. The final product commit is `18ad54a4c`. The [compatibility
suites](SUITES.md) passed all 29 tests on it. Four of the six earlier guarantees
below passed on earlier builds and two remain partial.

| Outcome | New records | What remains |
| --- | ---: | --- |
| PASS | 27 | |

In the night to 2026-12-30 the owner asked for the open records to be worked on
again, with at most three attempts each. The [log](ATTEMPTS.md) lists the
attempts, the defects they found and the repairs. Most checks ran on EC2
machines with nested KVM, which the [shared runner](daemon/helpers/shared-ec2/README.md) starts and removes.

### Known limits of this build

- **Waking from the disk is slower.** Within half a second holds while the host still
  has the saved memory in its page cache. Read from the disk, a wake took 1.1 to 1.7 s.
- **A guest can hang while it wakes.** 13 of 10,575 wakes with 1 CPU did. The sandbox
  starts again from its disk after about 31 s, without its programs, and reports `restarted_at`.
- **A resized sandbox writes more slowly after its first sleep.** Random writes fell from
  about 39,000 to between 14,000 and 19,000 a second, reads from 61,000 to 39,000.
- **A sandbox that returns from the store needs the store at that moment.** If the bucket
  can't be reached, the sandbox becomes `failed` and stays so. Its copy stays intact.
- **Saved memory that the engine always refuses is not dropped.** Every wake of that
  sandbox then fails, without a start from its disk.
- **Recovery was checked with a controlled store.** [VBOX-008](daemon/evidence/sandboxes/VBOX-008.md) used it and a
  custom responder. Live S3 and the return of a machine by the built-in AWS handler were not part of it.
- **Copies were measured with 2 GiB.** The default of 4 GiB was timed only while the
  change was made.
- **Two rollout faults are shared with 1.2.12.** A new version that never answers can
  take over when the old one had one slow answer or one refused connection in the
  minute before. A new version that breaks every request can take over in an app with
  few visitors. [VROLL-005](../1.3.0-rollouts/daemon/evidence/rollouts/VROLL-005.md)
  saw each of them in every deploy that asked for it. The
  [rollout note](../1.2.12-rollouts/daemon/evidence/VROLL-002-1.3.0.md) describes how
  the first one was found.

## Agent builder

Numbers in this table refer to [VBOX records](daemon/rubrics/sandboxes.csv).
The [Python](sdk/python/rubrics/sandboxes.csv) and [TypeScript](sdk/typescript/rubrics/sandboxes.csv)
records cover the corresponding client calls across these journeys.

| What I want | Records |
| --- | --- |
| My agent gets its own Linux machine with one call and runs commands, code and a browser there | 001, 002, 009, 011, 012, 013, 017, 020, 023, 024, 025, PYBOX-001, TSBOX-001 |
| What runs there can't reach my apps, my network or my keys unless I allow it | 005, 006, 021 |
| I open a terminal, VS Code or the screen of any sandbox and take over | 009, 010, 019 |
| A sandbox sleeps when nobody uses it and goes on where it was | 003, 016 |
| I copy a running sandbox, so several agents try different ideas from the same point | 004, PYBOX-001 |
| I give each team a key and a limit, and they make their own | 007, 018, 020, VQUO-001, VUSE-001 |
| I use one as I would an EC2 machine, changing its size while it runs and keeping it as long as I want | 001, 015, 016, 022, VUPD-001 |
| I save a sandbox for later and can recover its disk on another machine if its host fails | 008, 014, 025 |

## Earlier guarantees

Run each of these once on the candidate with its original counts and control.
Keep the original IDs and distinguish the two VNET records by version.
The manual same-code update check and the automatic move from the latest 1.2 release
in VBOX-022 cover different transitions.

| Record | Shared behavior |
| --- | --- |
| [VUPD-001](../1.2.4/daemon/rubrics/self_update.csv) | Apps keep serving and deploys succeed during rolling updates. [PASS on five machines](daemon/evidence/self_update/VUPD-001.md) |
| [VNET-001 of 1.2.0](../1.2.0/daemon/rubrics/networking.csv) | App network grants keep their existing meaning. [PASS including IP reuse](daemon/evidence/networking/VNET-001.md) |
| [VNET-001 of 1.2.3](../1.2.3/daemon/rubrics/network_metering.csv) | Network counters still classify app traffic. [PASS for all seven steps and the control](daemon/evidence/network_metering/VNET-001.md) |
| [VQUO-001](../1.2.3/daemon/rubrics/quota.csv) | App and job placement obeys team limits. [PARTIAL_PASS on three Docker machines, in-process setup blocked](daemon/evidence/quota/VQUO-001.md) |
| [VUSE-001](../1.2.3/daemon/rubrics/usage_webhook.csv) | Signed usage for existing resources stays accurate. [PARTIAL_PASS for live reporting, in-process setup blocked](daemon/evidence/usage_webhook/VUSE-001.md) |
| [PERF-001](../daemon/rubrics/performance.csv) | Installation and footprint. [PASS with the owner's 1.3.0 size decision](daemon/evidence/performance/PERF-001.md) for the final build |

### Owner's 1.3.0 size decision

On 2026-12-30 the owner raised the limit for 1.3.0 to 41,206,040 bytes. That is
the size of `nca-linux-amd64` at the final product commit `18ad54a4c`, built on
GitHub with the release's own steps. It replaces the 41,179,968 bytes accepted on
2026-12-29, after seeing both the 40 MB limit and the stricter 37,152,860-byte
limit from the k3s comparison. The final program is 26,072 bytes larger than that.

This sets the 1.3.0 reading of PERF-001 and VBOX-024 for this one size. It
authorizes neither a further increase nor a change to any other release. The
[original results](daemon/evidence/performance/PERF-001.md) remain visible. No
test ran again and no attempt was restored.

1.3.0 was never published. The owner accepted about 41.9 MB for 1.3.1 on
2026-12-31, so the [release workflow](../../../.github/workflows/release.yml) now
allows 41,900,000 bytes only for `v1.3.1`'s `nca-linux-amd64`. Every other Linux
asset keeps the 40,000,000-byte limit. The arm64 build is 34,121,080 bytes. The limit
has no room to spare: a change to the product, the toolchain or the build machine
before the tag can exceed it, so measure again after one.

## How to read the checks

- The product plan takes precedence. “With its programs still open” applies on compatible
  hardware. The build plan says “Memory restores only on the same CPU model and an engine
  that can read it.” In that case VBOX-003 checks continuity. VBOX-022 checks the documented
  disk fallback and restart signal on incompatibility.
- “Without a running command” and “A background server that waits for requests doesn't count
  as work” mean a waiting listener alone permits sleep. An active command or connection prevents it.
  “Every call wakes the sandbox” excludes the stated reads and lists and does not require
  starting a guest to remove it or leave it asleep.
- The examples use third-party services. Supply controlled fixtures for repositories,
  registries, agent services, metadata, certificates and external HTTP endpoints. Preserve
  the client calls and expected effects. Never record actual secrets or session URLs.
  A provider simulation shows request behavior only. Report live AWS return and recovery
  separately in VBOX-008. A simulated return alone cannot pass it.
- Timed checks run alone on the laptop below load 8. Use a monotonic clock and the nearest
  rank for p95, the observation at rank ceil(0.95 × count) in ascending order. Record
  failures and all samples. Use the specified client OS for VBOX-010. Use the scheduled
  update mechanism in VBOX-022, with a shortened check interval as in VUPD-002 if needed.
- VBOX-022 specifies “the latest released 1.2.x, recording its tag and digest”. The owner
  also wants compatibility with “the latest version of the 1.2 series” while that work
  continues. When the rubric was frozen, GitHub had no 1.2 tag. By the time of the
  [upgrade check](daemon/evidence/sandboxes/VBOX-022.md), the tag `v1.2.12` existed
  but its release workflow had failed. The rehearsal used a signed build from that
  exact tag. The [published release](https://github.com/nabedra/container-apps/releases/tag/v1.2.12)
  became available at 22:03 UTC, after the rehearsal. Its Linux amd64 executable
  is 37,240,856 bytes with SHA-256
  `fec462439cefbecd107591e11b11a56039a3313d72897bb99ce52731a4d67928`.
  The run of 2026-12-30 started from that binary, with only the release key replaced.
- VBOX-022 asks for "every deploy accepted within 10 s with ready pods". The 10 s bound the
  acceptance. A replaced version is ready only after its 10-second trial, so those deploys took
  11.5 to 12.6 s to be ready.
- VBOX-016 says "Use a controlled clock". The idle clock is monotonic by design, so a shifted
  wall clock can't move it. The controlled clock covers the deadlines in days and one real hour
  covers `sleep_after=1h`.
- VBOX-021 asks for "limits matching allocation". A sandbox has a soft limit, its RAM plus the
  engine's share, and a hard limit 256 MiB above it for file pages. Both have to equal what the
  allocation gives, and "the configured bound" is the hard one.
- The plans exclude GPU, ARM and Windows guests, public IPs, inbound UDP, SSH without
  the client, app-initiated guest connections, AWS volumes inside guests and streams
  over cluster links. Windows client support is included.
- In the release documentation reconcile the v3 reference, architecture, journeys and
  README with observed examples and limits. Keep product marks tied to the newest evidence.

Run `python3 check.py` here to check the freeze and verdict tables. `--release` also
requires all 27 new records to pass. It does not evaluate earlier records or the engine proof.
See [daemon](daemon/STATUS.md), [Python](sdk/python/STATUS.md) and [TypeScript](sdk/typescript/STATUS.md).
