# PERF-001: binary size and install footprint

**PARTIAL_PASS**, 2026-12-24, 1.2.6 at `fab6016a3`. Every size and setup sentence holds. Not observed: the sentence
that asks for the install smoke "on one GitHub-hosted ubuntu-24.04 runner".

- Commit: `check/older-b` at `fcacd4fd9`; its product is equal to `fab6016a3`.
- Binary measured: `cargo build --release --locked` on a GitHub `ubuntu-26.04` runner, rustc 1.94.1
  ([build run](https://github.com/nabedra/container-apps/actions/runs/51543112505)), 36,961,552 bytes, SHA-256
  `50cff36af79e...`.
- The program `release.yml` builds, on `ubuntu-22.04` for x86_64, has 36,842,008 bytes (given for the shipping commit,
  see PR #778; not measured by this check). It is 119,544 bytes smaller and changes no result below.
- Machine of the smoke: AWS m7i.xlarge (4 CPUs, 15 GB), Ubuntu 26.04.1, Docker 29.1.3, 08:25 to 08:31 UTC.
- Compared with k3s `v1.33.6+k3s1` and Nomad `v1.10.5`, linux amd64.

| Sentence | Result | Numbers |
|---|---|---|
| Install smoke on a GitHub-hosted ubuntu-24.04 runner, hardware class recorded | NOT OBSERVED | ran on the AWS machine above; everything on 1.2.6 is tested on AWS |
| The binary is at most 40,000,000 bytes | PASS | 36,961,552 |
| A host needs nothing besides `nca` and Docker | PASS | `nca setup` exits 0 with `wireguard-tools` removed |
| With apt and snap stubbed, `nca setup` succeeds and `nca cluster status` answers | PASS | both exit 0; no call of a stub by them |
| The k3s and Nomad binaries are recorded beside it, with versions | PASS | 74,305,720 and 135,620,816 |
| The binary is at most 0.5 times the k3s binary | PASS | 0.497; 191,308 bytes to spare |
| The binary is at most 0.5 times the Nomad binary | PASS | 0.273 |
| Disk added is at most 0.5 times what k3s adds once its node is Ready | PASS | 76,009,472 against 320,716,800: 0.237 |
| The same against k3s with its system pods up | PASS | 0.068 |

- The disk that 1.2.6 adds: the program twice (`/usr/local/bin/nca` and `/usr/local/libexec/nca/nca`, 73,928,704),
  `/var/lib/nca` 2,060,288, the ingress's state 12,288, `/etc/nca` 8,192, images 0. The second copy counts, as
  `READINGS.md` says.
- The first ratio to k3s is near its limit: a binary of more than 37,152,860 bytes fails it.
- `assets/PERF-001/run.log` says `RUNNER_ENVIRONMENT=github-hosted`. That is not where it ran: the 1.2.5 script
  expects the variable and `helpers/shared-older/env.sh` sets it. Its line `S1 ... 33554432: false` is the old 32 MiB
  limit of that script, which the row no longer has.
- The row has no negative control.
- Attempts: 1 of 2.
- Files: [byte table](assets/PERF-001/bytes.csv), [run log](assets/PERF-001/run.log),
  [verdict lines](assets/PERF-001/judge.txt).

## Run it again

```bash
scripts/aws/check run PERF-001 --ref <branch>
```
