# WireGuard without the `wg` program

**Accepted by the owner on 2026-12-22.** NCA's network between machines does not come up on Ubuntu 26.04. Step 1 fixes that with a small change. Step 2 replaces the `wg` program with our own code, so machines no longer need the package `wireguard-tools`. Written against `release/1.2.5`.

It serves the use case "I run my own apps on Linux machines I control."

## What is wrong

WireGuard has two halves:

| Half | What it does | Works on 26.04 |
|---|---|---|
| The Linux kernel | Encrypts and carries the traffic | Yes |
| `wg`, a command-line program | Hands the kernel its keys and peers | Only with keys in `/etc/wireguard` |

Ubuntu 26.04 ships an AppArmor profile for `wg`: a list of the files that program may open. Our key is in `/var/lib/nca/overlay.key`, which is not on it. The profile also applies inside our machine containers.

Seen on a GitHub runner on 2026-12-22 (Ubuntu 26.04.1, `record.yml` run 51066172964, diagnostic command):

| Attempt | Profile loaded | Profile removed |
|---|---|---|
| Key read from `/var/lib/nca` (what NCA does) | `fopen: Permission denied` | works |
| Key read from `/etc/wireguard` | works | works |
| Key passed through stdin | works | works |
| Prototype of step 2, no `wg` at all | works, 3 of 3 pings through the tunnel | not run |

The kernel log names it: `apparmor="DENIED" profile="wg" name="/var/lib/nca/overlay.key"`.

Two things kept it hidden:

- `nca setup` passes. The host check only asks for `wg --version`, which works. The failure is then a repeated warning in the daemon's log, without the reason (`overlay.rs` drops the error of `wg set`).
- The laptop's kernel has AppArmor off, and `ci.yml` runs on Ubuntu 24.04.

## Not our own WireGuard

The kernel keeps doing the encryption. Replacing it would cost more than it gives:

- The tunnel lives in the kernel, so apps keep their network while the daemon restarts. Self-update depends on that.
- A tunnel in our own process copies every packet out of the kernel and back.
- We would own cryptography that others already maintain and audit.

## Step 1: pass the key through stdin

`wg set DEV listen-port P private-key /dev/stdin`, with the key we already read and checked in `read_key`. `run` already takes stdin.

In the same change:

- Keep the reason in the error message. Never print the key.
- The host check sets a throwaway key on its probe device `nca-wgprobe`. A machine that refuses it fails `nca setup` with the reason, instead of joining with a broken network.

It goes into `release/1.2.4` and from there into `release/1.2.5`. Neither is published without it.

For GitHub: `scripts/run/host.sh` removes the profile (`apparmor_parser -R /etc/apparmor.d/wg`) only when the product under test is older than this fix. Newer products run with the profile loaded, as a user's machine would.

## Step 2: talk to the kernel directly

The kernel takes WireGuard settings over netlink, a socket for configuring Linux networking. It is a stable public interface and the one `wg` uses itself. A new module `daemon/src/net/wireguard.rs` replaces all 11 calls of `wg`, which are all in `overlay.rs`:

| Today | After |
|---|---|
| `wg genkey` | 32 random bytes from `ring`, clamped as WireGuard asks |
| `wg pubkey` | The kernel computes it when the key is set. We read it back |
| `wg show`, 2 calls for the device and 4 for its peers | One read that returns everything |
| `wg set` key and port | One message, with the key taken from memory |
| `wg set` peers | One message for each batch of 128 peers, as today |

The whole interface:

```rust
pub struct Device { pub public_key: Key, pub port: u16, pub peers: Vec<Peer> }
pub struct Peer { pub key: Key, pub endpoint: Option<SocketAddr>, pub allowed: Vec<Ipv4Net>,
                  pub keepalive: u16, pub handshake: u64 }
pub enum Change { Remove(Key), Set { key: Key, endpoint: Option<SocketAddr>,
                  allowed: Option<Ipv4Net>, keepalive: Option<u16> } }

pub fn read(dev: &str) -> Result<Device>;
pub fn set_identity(dev: &str, private: &Secret, port: u16) -> Result<()>;
pub fn change_peers(dev: &str, changes: &[Change]) -> Result<()>;
```

It needs no new crate: `libc` gives the socket. Expect about 300 lines of Rust (estimate; the Python prototype is 51). The rules in `overlay.rs` about when to change a peer stay as they are. `ip` and `nft` stay too: Ubuntu 26.04's `apparmor` package has no profile for them.

### What must hold

- An existing key file is read as it is, and a device that is already right is not written. An update to this version drops no connection.
- The device is created before the public key is needed, because the kernel now computes it.
- The kernel returns the private key in a read. The module compares it with the file's key, wipes it and never puts it in a log, an error or a `Debug` output.
- A read can arrive in several messages, with one peer split across two: join them by key. A read the kernel marks as interrupted is repeated.
- IPv4 and IPv6 endpoints both work.
- An error carries the kernel's reason and the name of the operation.

### What else changes

`wg` leaves the host check, `README.md` and `docs/api/v3.md`. The test machine image keeps `wireguard-tools`, so that a check can compare our reading with that of the official program.

## How we know it works

One new record, VNET-004, written before the code. Proposed pass criteria:

1. On Ubuntu 26.04 with the `wg` profile loaded, `nca setup` and `nca join` form a cluster of three machines, and a pod reaches pods on the other two.
2. The same holds on machines without the `wg` program (step 2 only).
3. `wg show`, run beside the daemon, lists the same peers, endpoints and blocks as the cluster.
4. Updating from the release before keeps a connection between two machines open, and every latest handshake stays or moves forward.
5. No log, error or event holds a private key.

Negative control: the build before step 1 fails sentence 1 on the same machine.

It has no bound in time and needs three machines, so it runs on GitHub.

## Order

| Work | Who | Where |
|---|---|---|
| 1. VNET-004 frozen | orchestrator, with the owner | |
| 2. Step 1 | implementer | `release/1.2.4`, then `release/1.2.5` |
| 3. VNET-004 without sentence 2 | tester | GitHub |
| 4. Step 2 | implementer | the release after 1.2.5 |
| 5. VNET-004 in full, then the overlay records again | tester | GitHub; timed ones on the laptop |

## What the owner decided on 2026-12-22

1. NCA does not get its own WireGuard. The kernel keeps the encryption.
2. Step 1 is part of 1.2.4 and of 1.2.5 before they are published.
3. The frozen records may change where this plan needs it. VSET-001 and VLINK-001 each use a machine without the `wg` program as a case that `nca setup` refuses. After step 2 that machine is fine, so both name `nft` instead, in the same PR as step 2.

Step 2 goes into the release after 1.2.5, as proposed: 1.2.5 is being checked now, and step 1 already removes the failure.
