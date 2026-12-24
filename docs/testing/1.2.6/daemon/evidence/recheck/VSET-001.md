# VSET-001: two commands build a cluster

**PASS**, 2026-12-24, 1.2.6 at `71880554a`.

- Commit: `check/older-b` at `6a637e11d`; its product is equal to `71880554a`.
- Machine: AWS m7i.2xlarge (8 CPUs, 30 GB), 07:05 to 07:10 UTC. Clean machines with systemd in containers, holding
  Docker and the `nca` binary.
- As `READINGS.md` has it: 1.2.6 does not use `wg`, so sentence (3) is observed with `nft` missing.

| Sentence | Result | Numbers |
|---|---|---|
| (1) `nca setup` with no option exits 0 within 60 s | PASS | 2.08 s |
| (1) Status shows the host name as the cluster's and the default route's address with port 7400 | PASS | `vset-first`, `172.31.161.11:7400` |
| (1) The printed admin key works from another machine | PASS | exit 0; a changed key exits 1 |
| (2) `nca join` on two machines exits 0; `scale=3` has a ready pod on each | PASS | 3 of 3 |
| (3) `nca join` with a used token exits nonzero and names the cause | PASS | "join token has no uses left" |
| (3) `nca setup` with a program missing exits nonzero and names it (`nft`) | PASS | "the program nft is missing: install the package nftables" |
| (3) Neither leaves a unit, a data directory or a container | PASS | nothing differs from before |
| (4) `nca uninstall` then `nca setup`: active within 60 s, same machine ID, same container | PASS | 0.63 s; ID `0000000000000002` |
| (5) `nca setup --restore` on a clean machine lists the app | PASS | exit 0 |
| (6) `nca install` and `nca init` are unknown, and neither name is in `nca --help` or the binary | PASS | exit 2; 0 matches in 421,897 lines of `strings` |
| Control: a build whose join does not install the daemon fails (2) | PASS | `nca join` exits 1 on both machines |

- Control build: `71880554a` with `docs/testing/1.2.5/daemon/helpers/VSET-001/final/control.patch`.
- Attempts: 1 of 2. A start at 06:37 was ended while the builds ran, before any machine existed: not an attempt.
- Files: [run log](assets/VSET-001/check.log).

## Run it again

```bash
scripts/aws/check run VSET-001 --ref <branch>
```
