# VBOX-018 · FAIL

The guest downloaded 10,485,760 bytes once. The signed ingress count grew
by 12,050,062 bytes, 515,726 above the 11 MiB limit. The granted app upload
also stopped before completion. All 17 reservation intervals matched exactly.

[Run and SHA-256 hashes](assets/VBOX-018/run.txt) ·
[Fixture and commands](../../helpers/VBOX-018/README.md)

One run on 2026-12-29 used `ee860a6f6f5085a0a24c206192ee33042ed865b3`.
One WSL Linux 6.18.58.1 x86_64 controller hosted the KVM guest on sparse
80 GiB XFS, with systemd 259 and Docker 29.1.3. Load was 0.92. The app
runtime and ingress used integration doubles. A Docker container listened
at the assigned app address. The external listener ran in an isolated
routed namespace. The running driver with the fixture trust root had SHA-256
`04d31a64d9c7d2897312a5626c0fd8c26079365e01cbd5205711c5c549ef8e34`.
The engine and tools disk came from the restored runtime at `b27530db2`.

The 10 s webhook delivered 18 distinct batches. The SDK verified all 18
and rejected one copy with one byte changed in the ID. No price fields
appeared. The outbox drained. The second request stayed pending for
30,032 ms with no machine, disk holding, quota usage or webhook records.

| Reservation events | Duration in ms | Reserved / maximum cores | RAM in MiB | Pods | Disk in MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Placement to resize request | 32,622 | 1 / 4 | 4,096 | 1 | 20,480 |
| Resize request to asleep | 54,274 | 2 / 8 | 8,192 | 1 | 40,960 |
| Asleep to next placement | 30,036 | 0 / 0 | 0 | 0 | 40,960 |
| Next placement to removal | 32,482 | 2 / 8 | 8,192 | 1 | 40,960 |

The quota readings and signed holdings matched at each step, including
zero after removal. The 17 windows were contiguous. Each measured duration
agreed with its event overlap to 0 ms against a 25 ms allowance. Expected
and measured sums both came to 206,134 reserved core-ms, 844,324,864
reserved MiB-ms, 119,378 pod-ms and 5,451,898,880 disk MiB-ms.

| Transfer | Required counter growth in bytes | Observed growth in bytes |
| --- | ---: | ---: |
| External upload | 10,485,760–11,534,336 | 10,884,858 |
| Granted db app upload | 10,485,760–11,534,336 | 2,076,300 |
| External download | 10,485,760–11,534,336 | 9,656,374 + 2,393,688 = 12,050,062 |

The app command exited 1. Its listener logged readiness only. A complete
10 MiB private transfer and its accounting remain unverified. The external
listener and guest confirmed both full payloads. The kernel counters in
`daemon/src/net/meter.rs` count packet bytes, including headers and any
retransmissions. The saved output has no packet trace or guest error text
to attribute either network result to a specific cause.

The helper also rejected the first machine label set because it expected
only `pool=west`. The first machine legitimately adds `ingress=true` in
`daemon/src/cluster/mod.rs`. The printed sample has both, resource
`sb_000000000001` and labels `team=red`, `work=meter`. Only the first
identity tuple was retained, so the other 16 cannot be audited individually.

No rerun. A future check should use the machine's full labels, retain each
identity tuple and collect transfer errors and packet counts to distinguish
network overhead from reporting errors.
