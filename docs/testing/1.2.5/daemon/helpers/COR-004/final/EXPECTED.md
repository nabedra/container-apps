# COR-004 on the commit that ships: expectations, fixed before the first dispatch

The final round's run of the committed check. Its expectations hold unchanged: [../EXPECTED.md](../EXPECTED.md)
(virtual machines and fixture) and [../runner/EXPECTED.md](../runner/EXPECTED.md) (runners). This file says only
what differs. Product under test: `release/1.2.5` at `982a4fc9` (F), built by `record.yml` on each runner from a
checkout that differs from F in `docs/` only (checked in every run). The shipping binary's SHA-256 is
`93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`; each run says whether its build is the same.

## Jobs

One dispatch per job, at most 8: `final/run.sh docker_stopped`, `docker_api`, `wireguard`, `br_netfilter`,
`nf_tables`, `control`, `control_vm`. One run of each. No rerun except for a fault of this harness.

## Two texts, and the reading checked

| Texts | Reading checked |
|---|---|
| Specification: "`nca setup` and `nca join` check the host ... and refuse ... when any of these is absent" (five items). Pass criteria: "Run `nca setup`. Join is checked on a fourth live-cluster VM with its Docker Engine stopped, then proxied" | Both. The runner check did the pass criteria's jobs only; the first check added `nca join` with the three kernel items missing, on virtual machines on the laptop. All of it is run here, on runners |
| "GitHub-hosted Ubuntu runners" and "a fourth live-cluster VM" | `nca setup` on the runner itself. The Docker items of `nca join` on a fourth (and, in the control, fifth) machine container on the runner. The kernel items of `nca join` on KVM virtual machines inside the runner (Ubuntu 24.04 guests, their own kernel), because containers share the runner's kernel |
| "VXLAN overlay support"; 1.2 uses no VXLAN | The kernel's WireGuard support, as before |

## What changed against the committed scripts

| Change | Why |
|---|---|
| `PRODUCT` is `982a4fc9` | The commit under test |
| Each run also says whether the built binary is the shipping one | Asked for in this round |
| The `wireguard`, `br_netfilter` and `nf_tables` jobs run, after the runner's `setup` part, `../run.sh golden` and `../run.sh product` with `PARTS=vmjoin JOIN_ITEMS=<item>`. Job `control_vm` runs `../run.sh control` with `PARTS=vmjoin` and all three | The first check's `vmjoin` part, as committed, moved onto the runner |
| For that part: QEMU and `cloud-image-utils` installed on the runner, and a `$HOME/nca127/bin/quiet` that does nothing | `../run.sh` waits on the laptop's hold |
| `guest.sh` `restore docker_stopped` runs `systemctl reset-failed` for Docker first | Harness fault of the earlier runner run 2: the check's own stops and starts used up systemd's start limit, and the last `join` of the left-machine addition was not observed |

The control patch is the committed one; it applies to F with an offset. No criterion, bound or count changed.

## What counts for the added part

As in [../EXPECTED.md](../EXPECTED.md), "What counts", for `nca join` on the virtual machine: exit 1, stderr
names the item, the machine list unchanged, no unit and no cluster on the joining machine, its snapshot
unchanged; with the item restored the same command exits 0 and the machine is `active` within 60 s. In the
control, check 1 or 2 is false for every item.

If a runner has no `/dev/kvm`, the added part's sentences are not observed in that run.

## Added after the control run (the eighth dispatch; no criterion changed)

In the `control` job the `nf_tables` item of `nca setup` was never taken away: it came last, after the fixture's
cluster and four other items on the same runner, and the module was still in use (`rmmod`: in use by `nft_ct`,
`nft_compat`, `nft_reject_inet`, ...). Its premise is false, so that item of that run shows nothing. It is run
once more, alone on a fresh runner (`run.sh control_nf`), with the same control build and the same checks.
After it, to diagnose and not counted: `nca setup` (the control build, which differs from the product only in the
host check) and `nca uninstall --purge` once more on the same host,
then `nf_tables` is taken away again, and the modules and every network namespace's tables are written down.
