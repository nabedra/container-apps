# 1.2.0 candidate inputs

The local branch is `release/1.2.0` based on `9b8f5b27d9ca80310ed6fdea6bd239395b627466`.
The hashes identify working-tree source inputs independently of the Git index. They
exclude test fixtures and generated outputs. The responder also installs the SDK,
and conversion uses the daemon. Compare both component hashes in those cases.

| Component | Files | SHA-256 of source manifest |
|---|---:|---|
| Daemon and CLI | 152 | `2a52c95e64447a62032cffc9a72c999ad73ecfd264857fa4654dcb6cc87ed5a1` |
| Python distribution | 28 | `6a1ebe1c04c60193b05909af28aa6d2ff37f449ecbfc729626850e713cd8ff26` |
| AWS responder | 3 | `b5b4e00a862c6eb97d89ac367dbef4126907f6eb688c3a321615f585dfa0cf66` |
| Offline conversion driver | 1 | `491ead95909d57473ad6dbd8fa720b01a8a71f0c58f6baaaaaeb883f417494ec` |

The [daemon ledger](daemon/STATUS.md) and [SDK ledger](sdk/python/STATUS.md) track
individual runs on multiple builds. Each evidence note identifies the build it
actually exercised. This snapshot includes the responder reservation correction,
the disk zone recheck, cleanup after an interrupted attach, the cached-image
deploy optimization and local DNS and ingress withdrawal on cached deadlines.
It also withdraws temporary routes during graceful shutdown of the ingress daemon.
A paused container leaves the ready set until it resumes and passes health checks.
A follower now waits on the same Raft index it checks at a read barrier.
Cluster status reads settings and counts in a single transaction. It uses the
rollout pending-slot calculation without evaluating health for every app.
Ingress uses cached Caddy and CoreDNS images when present. Resolver startup
failures return to the network loop so new service records can still propagate.
The Python client masks the parts of issued credentials and secret values that a
peer echoes in nested JSON in its errors.

A pass on an earlier build still needs confirmation on the final release artifacts
before publication. The [frozen review](LAUNCH.md) remains in force.

## Local release artifacts

| Artifact | SHA-256 |
|---|---|
| Linux x86-64 release binary | `1170c46df4c6724979154f4522f9a6384de7c53dc5f516784ac677060cb84153` |
| [Python wheel](sdk/python/evidence/compatibility/PYV-001.md) | `235df2132f4bb7656bbfe0f059f8bcd294de028d3f59fe09822fc93f6f855539` |
| [Python source distribution](sdk/python/evidence/compatibility/PYV-001.md) | `4d78816458c8593adf85a4042ad595a8015a5fa6b280836649fce497db48ab21` |
| [AWS responder local image ID](daemon/evidence/storage/VVOL-004.md) | `c80ae466998e5ff8a0379009b9500352799b85598cd1859905906146cd554a7f` |

These are local build identities. Publication remains blocked. The Linux executable,
wheel, source archive and `SHA256SUMS` are staged locally in `target/1.2.0/`.
The wheel and source archive were rebuilt on 2026-12-13 from `032a2918` after the two
masking fixes for PYV-003. PYV-001 to PYV-005 were exercised on them, and PYV-006
without its three-hour real-time case. The earlier wheel `982ab3fe…` is the one the
older SDK observations name.
The [latency report](daemon/evidence/performance/VPERF-001.md) identifies the
executable held fixed for each set of pairs. The
[supplemental deploy measurements](daemon/evidence/coordination/VDEP-002.md)
exercise the preceding `7c75af8` build separately. The manual `review-v3` CI suite runs the three-voter placement, activation, metering, volume callback and job failover fixtures and verifies both freezes.

## Release decision

**Hold the public beta.** The ledgers record 33 passes across 37 frozen checks. One performance check failed, two checks have partial evidence and the live AWS rehearsal is blocked. VDEP-001, VDEP-005, VDEP-006, VPOD-003, VRUN-004, PYV-002 and PYV-003 passed on 2026-12-13 on the release binary and the rebuilt wheel listed above. Run `python docs/testing/1.2.0/check.py --release` to list the outstanding IDs. The binary release workflow runs the same check for `v1.2.0`.

| Unresolved checks | Evidence still needed |
|---|---|
| [VPERF-001](daemon/evidence/performance/VPERF-001.md) | All five pairs completed. Leader app reads exceeded the 10% limit at 3.886 ms against 3.448 ms. The other eleven operations met the limit. |
| [VVOL-001](daemon/evidence/storage/VVOL-001.md), [VVOL-002](daemon/evidence/storage/VVOL-002.md) | Shared NFS, independent host failure and writer fencing, retained-data accounting, disposal failure and control cases. |
| [VVOL-004](daemon/evidence/storage/VVOL-004.md) | The provider rehearsal remains local by request. Live EC2, EBS and EFS evidence is required before publication. |

The old v2 client and daemon suites target a retired public interface. The local verification used the v3 scenarios linked in the ledgers. The Rust all-target check compiles the older integration tests without running them. No hosted CI or publishing job was started.

## Reproduce from the repository root

Use Python 3.11 or newer. The sorted file list uses repository-relative paths and
normalizes CRLF to LF before hashing.

```python
from pathlib import Path
from hashlib import sha256
root = Path(".")
inputs = {
    "daemon": ["rust-toolchain.toml", "daemon/Cargo.toml", "daemon/Cargo.lock",
               "daemon/src/**/*.rs"],
    "sdk": ["sdk/python/README.md", "sdk/python/pyproject.toml",
            "sdk/python/src/nabedra_container_apps/*.py",
            "sdk/python/src/nabedra_container_apps/py.typed"],
    "responder": ["aws-handler/Dockerfile", "aws-handler/Dockerfile.dockerignore",
                  "aws-handler/aws_handler.py"],
    "conversion": ["scripts/upgrade_1_2.py"],
}
for component, patterns in inputs.items():
    paths = sorted(p.as_posix() for pattern in patterns for p in root.glob(pattern))
    assert paths
    h = sha256()
    for path in paths:
        data = (root / path).read_bytes().replace(b"\r\n", b"\n")
        h.update(f"{sha256(data).hexdigest()}  {path}\n".encode("utf-8"))
    print(component, len(paths), h.hexdigest())
```
