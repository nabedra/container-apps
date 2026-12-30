# PERF-001 on 1.3.0

**PASS with an owner-approved size exception.** On 2026-12-30 the owner
accepted 41,206,040 bytes, the size of the final product commit `18ad54a4c`.
It replaces the 41,179,968 bytes accepted on 2026-12-29 after reviewing both
size limits. See the [decision](../../../README.md#owners-130-size-decision).
The final size is 0.5545× the k3s binary and 0.3038× the Nomad binary. Installation
and the other comparisons passed on the first attempt and were not run again.
Below is the original measurement at `46e0a0fa0`.

## Original comparison

**FAIL** on 2026-12-29, attempt 1 of 2. The release executable exceeds both
40,000,000 bytes and half the pinned k3s binary. Meeting both requires removing
at least 4,027,108 bytes from this build.

[Original record](../../../../daemon/rubrics/performance.csv) ·
[GitHub run](https://github.com/nabedra/container-apps/actions/runs/52605020976) ·
[Check](../../helpers/PERF-001/run.sh) · [Raw output](assets/PERF-001/attempt-1/check.log) ·
[Bytes](assets/PERF-001/attempt-1/bytes.csv) · [Command](assets/PERF-001/attempt-1/command.sh) ·
[Times](assets/PERF-001/attempt-1/timings.txt)

The runner built `46e0a0fa09eb114663b0cc013a6116b4f677f8db` with
`cargo build --release --locked` in `daemon/`, rustc 1.94.1. The Linux x86_64
`nca 1.3.0` SHA-256 was `52dd631cf99205eae8c735ecd24c64d6e9566c03d24c631b83240d891bfc3a1d`.
One GitHub-hosted Ubuntu 24.04.5 runner had 4 Xeon Platinum 8573C CPUs,
16,759,279,616 bytes of RAM and Docker Engine 28.0.4. The same runner verified
both pinned downloads against their release checksums.

| Comparison | nca bytes | Limit or comparator bytes | Result |
| --- | ---: | ---: | --- |
| Release binary | 41,179,968 | 40,000,000 | FAIL by 1,179,968 |
| Binary vs k3s v1.33.6+k3s1 | 41,179,968 | 74,305,720 | FAIL at 0.5542×, limit 0.5× |
| Binary vs Nomad v1.10.5 | 41,179,968 | 135,620,816 | PASS at 0.3036× |
| Added disk vs k3s at node Ready | 84,205,568 | 320,729,088 | PASS at 0.2625× |

The failing replacements for `apt`, `apt-get` and `snap` each returned 97 when
probed. With those replacements in place and `wg` absent, `sudo nca setup` and
`sudo nca cluster status` exited 0 with zero package calls. Status reported one
machine and quorum. The record specifies no separate negative control.

With ingress active, `du -sxB1` counted the installed executable, its ingress
copy and state, `/etc/nca`, `/var/lib/nca` and zero image store growth, following
the [1.2.6 reading](../../../../1.2.6/READINGS.md). After `sudo nca uninstall`,
removing both nca directories and pruning images, the check measured the k3s
executable and `/var/lib/rancher` when its node reached Ready.

## First dispatch

The isolated branch at `7ab6aec8a601c20e392878900278a414b8cfb5d9` pinned
`record.yml` to `ubuntu-24.04`. The product came from the release branch.

```bash
gh workflow run record.yml --repo nabedra/container-apps --ref check/130-perf001-ubuntu24 -f record=PERF-001 -f ref=release/1.3.0 -f 'command=bash ../harness/docs/testing/1.3.0/daemon/helpers/PERF-001/run.sh "$RECORD_OUT"'
```

## Original diagnostic instructions

The following command was prepared for a size change. The owner accepted
the measurement, so this command was never run. The k3s digest is from
the verified first download.

```bash
gh workflow run record.yml --repo nabedra/container-apps --ref check/130-perf001-ubuntu24 \
  -f record=PERF-001 -f ref="${FIXED_SHA:?}" -f 'command=set -euo pipefail
bin=$(cat "$HOME/nca123/rel/CURRENT")
cd "$GITHUB_WORKSPACE/product"
git rev-parse HEAD
rustc -V
"$bin" --version
cd "$RUNNER_TEMP"
curl -fsSL --retry 3 https://github.com/k3s-io/k3s/releases/download/v1.33.6%2Bk3s1/k3s -o k3s
echo "86945269160fdd1bbd06283ea5b3bafd6c0ec0d1df3ac68ad3686656632081a5  k3s" | sha256sum -c -
chmod +x k3s
./k3s --version
sha256sum "$bin" k3s
n=$(stat -c %s "$bin")
k=$(stat -c %s k3s)
echo "nca_bytes=$n k3s_bytes=$k"
rc=0
if (( n <= 40000000 )); then echo "PASS 40 MB"; else echo "FAIL 40 MB"; rc=1; fi
if (( 2*n <= k )); then echo "PASS half k3s"; else echo "FAIL half k3s"; rc=1; fi
exit "$rc"'
```
