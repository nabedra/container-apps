# 1.3.0: how sandboxes are built

For the agents that build it. What it does is in [sandboxes.md](sandboxes.md), which wins where the two differ. Written against `release/1.2.12` at `9717a5c2d`; find each symbol by name. The owner's decisions are in section 8 there. No product code before WP0 has passed.

## The parts

```text
 laptop, agent                 controller                    machine with /dev/kvm
 ┌──────────────┐  HTTPS :7400  ┌──────────┐   peer API   ┌──────────────────────────────────────┐
 │ nca box, SDK │──────────────►│ nca      │─────────────►│ nca ──► nca-sandbox@ID.service       │
 │ nca mcp      │               └──────────┘              │         cloud-hypervisor             │
 └──────────────┘                                         │         ┌──────────────────────────┐ │
                    visitors ──► nca ingress ─────────────┼────────►│ nca-guest: run, files,   │ │
                                                          │  vsock ─┤ sshd, screen, browser    │ │
                                                          │         └──────────────────────────┘ │
                                                          └──────────────────────────────────────┘
```

| Part | What | Why |
|---|---|---|
| Engine | [Cloud Hypervisor](https://github.com/cloud-hypervisor/cloud-hypervisor), a pinned release | Adds CPU and memory to a running VM, loads saved memory on demand, reads snapshots of the two major versions before it. I found no CPU hotplug in Firecracker's docs, and they call it "not well tested" on nested virtualization, which is what EC2 gives us |
| `nca-guest` | Our own static binary in the VM. Runs commands, terminals and files over vsock. PID 1 when the image has no systemd | Works with any image and opens no port |
| Tools disk | Read-only, mounted at `/.nca`: `nca-guest`, a static OpenSSH `sshd` and `sftp-server` | SSH works in images that have none |
| Kernel | Ours, with vsock, virtio-mem, VMGenID, overlayfs, nftables | Docker and systemd inside |

The engine, kernel and tools disk are one signed file per release, `nca-sandbox-x86_64.tar.zst`, checked with the release keys of 1.2.4. A machine fetches it when it can run sandboxes. The `nca` binary stays under the 40 MB of PERF-001.

## Which machines

`machine/facts.rs` adds `sandboxes: "ready" | <reason>`: x86_64, `/dev/kvm` opens, host kernel 6.8 or newer (the engine's minimum), `mkfs.xfs` and `mkfs.ext4` present. Ubuntu 24.04, the default of `aws.Machines`, has 6.8. Debian 12 doesn't.

On AWS, [nested virtualization](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/amazon-ec2-nested-virtualization.html) exists on C7i, M7i, R7i, C8i, M8i, R8i, their variants, X8i and I7i, at no extra cost. AMD and Graviton types are not on the list. It is set when the machine starts. In `aws-handler/nca_aws/launch.py`, `_request` adds this for a type whose `ProcessorInfo.SupportedFeatures` has `nested-virtualization`:

```python
request["CpuOptions"] = {"NestedVirtualization": "enabled"}     # confirmed for the CLI, not yet for boto3: WP0
```

`capacity.needed` gains `sandbox: true` when a sandbox waits, and the helper then considers only such types.

## State

```sql
CREATE TABLE sandbox (
  id TEXT PRIMARY KEY,              -- sb_ and 12 hex, never used again
  name TEXT NOT NULL UNIQUE,        -- a DNS label, at most 40 characters
  spec TEXT NOT NULL,               -- as in the API, secrets by name
  state TEXT NOT NULL,              -- pending | starting | running | asleep | failed
  reason TEXT,
  machine INTEGER, ip TEXT,         -- ip only while running
  incarnation INTEGER NOT NULL,     -- grows at each start and wake. An older one is fenced
  copied_at INTEGER,                -- the last copy in the store
  created_at INTEGER NOT NULL, used_at INTEGER NOT NULL, version INTEGER NOT NULL);
CREATE TABLE sandbox_snapshot (
  name TEXT PRIMARY KEY, labels TEXT NOT NULL, size INTEGER NOT NULL,
  machines TEXT NOT NULL,           -- who has the disk
  stored INTEGER NOT NULL, created_at INTEGER NOT NULL);
```

Commands and their output live in the sandbox, not in Raft. `used_at` is written at most once a minute. `Sandboxes(...)` is a new declaration kind, `sandboxes`, one per cluster.

Placement goes through `scheduler/mod.rs` as a pod of `sandbox/<name>`. Memory is reserved in full. Of the CPU a quarter is reserved, and the rest is used while the machine has it free. Quotas count `cpu` and `memory` in full while it runs and nothing while it sleeps. Usage gets the kind `sandbox` with the keys of an app plus `disk_mib_ms`.

## API

| Call | Path | Scope |
|---|---|---|
| Create, list, read, remove | `POST`, `GET /v3/sandboxes`, `GET`, `DELETE /v3/sandboxes/{name}` | sandbox |
| Resize, sleep, fork, save | `POST /v3/sandboxes/{name}:resize`, `:sleep`, `:fork`, `:save` | sandbox |
| Run | `POST /v3/sandboxes/{name}/commands` | sandbox |
| A command later | `GET .../commands`, `GET .../commands/{id}/output?from=N`, `POST .../commands/{id}/input`, `DELETE .../commands/{id}` | sandbox |
| Files | `GET`, `PUT /v3/sandboxes/{name}/files?path=` (one file, or a folder as tar) | sandbox |
| Any port, SSH included | `GET /v3/sandboxes/{name}/connect?port=22` with `Upgrade: tcp` | sandbox |
| Address | `POST /v3/sandboxes/{name}/urls` `{"port": 3000, "public": false}` | sandbox |
| Snapshots | `GET /v3/sandbox-snapshots`, `DELETE /v3/sandbox-snapshots/{name}` | sandbox |

```http
POST /v3/sandboxes/fix-123/commands
{"command": "npm test", "cwd": "/app", "timeout": 600000}

{"id": "cmd_01", "stream": "stdout", "text": "2 failed\n", "at": 1798560000000}
{"id": "cmd_01", "exit_code": 1}
```

- **Every call wakes the sandbox and waits**, up to 60 s. `GET` of the resource itself and lists don't.
- A command outlives its caller. A client that lost the connection reads on from the byte it has. The sandbox keeps 16 MiB of output for each command.
- `ADMIN_BODY_LIMIT` is 4 MiB and `api/relay.rs` buffers bodies. Files, output and `connect` need a streaming relay from controller to machine.
- An open connection ends within 5 s of the key's end, as streams do today.
- Scope `sandbox` carries `labels`, `secrets` and `connects_to`. Labels are added to what it creates and filter what it sees, answering `not_found` for the rest. A secret or app outside its list is `403`.
- Over a cluster link the calls without a stream work. `connect` and followed output are refused there like `follow`.

## Life of a sandbox

| Step | How |
|---|---|
| Image | Docker pulls it, private ones too. Its files become one ext4 disk, kept per image digest |
| New disk | A reflink copy of it (blocks are shared until one side writes), grown to `disk` |
| `setup` | Its result is saved under the hash of image digest and script, and reused by whoever may use the same image and secrets |
| Sleep | Pause, save memory, stop the VM, release CPU and memory |
| Wake | Restore with `memory_restore_mode=ondemand` |
| Fork | Pause, save memory, reflink the disk, go on. Copies restore with `copyonwrite` |
| Save | Freeze the file system, reflink the disk. No memory |
| Update of NCA | The VM is its own systemd unit, so it runs on while the daemon restarts. It moves to a newer engine at its next wake |

Disks live in `/var/lib/nca/sandboxes`, on XFS. Where the file system can't reflink, such as Ubuntu's ext4, that is a sparse XFS file mounted there.

**Saved memory is a shortcut, the disk is what counts.** Memory restores only on the same CPU model and an engine that can read it. Otherwise the sandbox starts from its disk, as after a power cut, and `box.restarted_at` says so. Before a pause the guest syncs its disk.

**Copies must not share random numbers.** The kernel reseeds through VMGenID. `nca-guest` also renews the host keys, `machine-id`, host name and address in a fork, before it answers anything.

**Idle** is: no command running, no connection open, and under 5% of one core for all of `sleep_after`. A background server that waits for requests doesn't count as work.

**The store.** The controller signs short-lived S3 addresses with its role (`ecr.rs` has the signature code), and the machine uploads the changed 4 MiB blocks itself, encrypted with a key from the vault: every 5 minutes, at sleep and at save. The next machine takes over with a new `incarnation`. As with a disk today, it waits until the old machine is confirmed unreachable or fenced.

## Network

- A sandbox has an address on the pod bridge. The guard (`net/ports.rs`) and the rules (`net/policy.rs`) apply to it as to a pod, the closed `169.254.0.0/16` included.
- **New:** private ranges are closed to sandboxes unless `internet` or `connects_to` names them. Apps keep what they have.
- **`internet` as a list** goes through `net/egress.rs`, new, on each machine. It reads the name from TLS or the `Host` header, checks the list, resolves the name itself and connects there. The address the sandbox chose is not used, so a shared address opens nothing else. Other ports need `host:port`.
- **`Secret(only_for=...)`** uses the same proxy. For those names only, it opens the TLS connection with a certificate of a root that exists for this one sandbox and is trusted in it, and replaces the stand-in in request headers, Basic login included. Never in a body. In an `App` or `Job`, `only_for` is refused.

## Addresses

`<name>-<port>.<domain>`, one label deep, so one wildcard covers all. The link carries a key that becomes a cookie. `public` drops the key.

Let's Encrypt gives a wildcard only against a DNS record, and allows 50 certificates a week for a domain, so one per sandbox doesn't scale. The owner makes two records once:

```text
*.box.example.com                 A    <ingress>
_acme-challenge.box.example.com   NS   <ingress>
```

The ingress machines answer that one name on port 53, and `acme/` orders and renews the wildcard. `net/dns.rs` already reads and writes DNS messages. Until this works, or where port 53 can't be opened, `nca cert add` with an own wildcard does it.

## Locked down

The engine runs per sandbox as its own user without root, with its seccomp filter on, a cgroup with the CPU and memory of the sandbox, its own network namespace, and access to `/dev/kvm` and its own files only. The guest is hostile: every message from `nca-guest` is bounded and parsed as input from a stranger.

## The command line on a laptop

`nca` ships for Linux only. `nca box`, `mcp`, `context`, `token` and `quota` need builds for macOS and Windows with the client part alone. `ssh-config` writes:

```text
Host *.box
  User root
  ProxyCommand nca box connect %n
```

`nca box connect` opens `connect?port=22` and hands `sshd -i` a key made for that one session. The host key comes through the same checked connection.

---

## Work packages

Branch `release/1.3.0`, cut from `release/1.2.12` once that is finished. One PR each.

| WP | What | Needs |
|---|---|---|
| 0 | **Prove it first**, throwaway code. On an `m8i.large` and in WSL (it has `/dev/kvm`): start, wake, fork and sleep with 1 and 4 GiB in use, disk speed on XFS in a file, Docker and systemd in the guest, `CpuOptions` in boto3, the engine's license | |
| 1 | Engine, kernel, `nca-guest`, disks, on one machine | 0 |
| 2 | State, API, placement, quotas, usage, events, scope `sandbox` | 1 |
| 3 | Run, shell, Python, files, the streaming relay, Python SDK | 2 |
| 4 | `connect`, SSH, forward, the CLI on macOS and Windows | 3 |
| 5 | Sleep, wake, fork, save, `setup`, resize | 2 |
| 6 | `net/egress.rs`: lists, private ranges, `only_for` | 2 |
| 7 | The default image, screen, browser, addresses, the wildcard | 4 |
| 8 | `nca mcp` | 3, 7 |
| 9 | `aws.Machines` for sandboxes, `aws.Bucket` with its policy in `aws-handler/policies/`, moving to another machine | 5 |
| 10 | TypeScript, `@nabedra/sandbox`: the sandbox calls of the Python SDK and no others | 3, 5, 7 |
| 11 | `v3.md`, architecture, journeys, README | all |

**WP0 is a gate.** The goals, at p95 with the image on the machine: first command in a new sandbox within 1 s, wake within 1 s, and a fork that holds the original still for at most 1 s with 1 GiB in use. AWS recommends bare metal where latency is critical, so these can fail on nested virtualization. If they do, work stops and the owner decides with the numbers.

## How we know it works

To freeze as rubrics before the work starts.

| Record | Passes when | Negative control |
|---|---|---|
| VBOX-001 First command | 100 sandboxes one after another and 20 at once meet the goal. Docker and systemd work inside | An image the machine doesn't have |
| VBOX-002 Nothing is lost | A command survives the client, the controller and an NCA update. Its output has no gap and nothing twice | A client that doesn't resume |
| VBOX-003 Sleep and wake | Programs go on after sleep. Command, SSH, port and request each wake it once, also 50 at a time | `sleep_after=None` |
| VBOX-004 Copies | Five forks have the files and programs of the original, and differ in random numbers, host keys and address | A fork without the reseed |
| VBOX-005 Locked in | From inside as root: no app, sandbox, machine, private address or AWS key can be reached. A listed name works, and another name on the same address doesn't | An app without those rules |
| VBOX-006 The secret stays out | The value is in no file, variable, memory or answer in the sandbox. The request to a listed name has it, one to another name doesn't | `Secret` without `only_for` |
| VBOX-007 One team | A team's key can't see, wake, copy or guess another team's sandboxes, secrets or snapshots, and stops at its quota | An admin key |
| VBOX-008 A machine fails or goes | With a store a sandbox comes back elsewhere, at most 5 min old, and never runs twice. A machine with only sleeping ones goes back to AWS, and they wake on another | Without a store |
| VBOX-009 A real screen | Playwright and the click calls drive the browser. A person takes over live | |
| VBOX-010 My tools | `ssh`, `scp`, `rsync` and VS Code from Linux, macOS and Windows | A revoked key |
| VBOX-011 An agent | Through `nca mcp` alone, an agent clones a repository, repairs a failing test and shows the page | |
| PYBOX-001 Python | Every snippet of [sandboxes.md](sandboxes.md) runs as written | A key of another team |
| TSBOX-001 TypeScript | The same calls give the same results as in Python | A key of another team |

VUPD-001, VNET-001, VQUO-001, VUSE-001 and PERF-001 run again, because the code under them moves.

## Risks

| Risk | What we do |
|---|---|
| A sandbox breaks out of its VM | Section "Locked down". The engine is one more program whose security notices we follow: 52.0 and 54.2 each closed a hole. Those go out as an NCA update, and a running sandbox gets it at its next start, so a serious one needs a planned restart |
| Memory takes long to write on a default EBS disk | WP0 measures it. If a fork holds the original too long, its memory goes to RAM first |
| One machine full of sleeping disks | A machine counts them in its accounted disk, as it does `local` volumes. With a store the oldest leave the machine |
| A name in the default image changes what agents rely on | The image is pinned to the release, like `nca-aws` |

## Not in 1.3.0

GPU, Windows, ARM, a public address for each sandbox, UDP from outside, an SSH gateway without `nca`, volumes of `aws.Volumes` in a sandbox, apps that call into a sandbox, and streams over a cluster link.
