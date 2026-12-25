# 1.2.8 shared IPv4 internet access on EC2

My private workers can reach the internet through a shared pool of EC2 machines that grows with traffic, without an AWS NAT Gateway.

Frozen before implementation. Each of PYNAT-001, VNAT-001 and VNAT-002 starts with two attempts left.
Run `python3 docs/testing/1.2.8/check.py` to validate the freeze and verdicts.

| Record | Guarantee | Results |
| --- | --- | --- |
| [PYNAT-001](sdk/python/rubrics/nat.csv) | Opt in from a deploy | [SDK](sdk/python/STATUS.md) |
| [VNAT-001](daemon/rubrics/nat.csv) | Controller runs and private worker launches | [Daemon](daemon/STATUS.md) |
| [VNAT-002](daemon/rubrics/nat.csv) | NAT pool lifecycle and forwarding | [Daemon](daemon/STATUS.md) |

## Scope and readings

- [VAWS-001 through VAWS-005](../1.2.6-aws/daemon/STATUS.md) cover ordinary workers, disks, role delivery, responders and updates. These new records cover the opt-in path and a no-NAT comparison. Existing declarations, permissions and evidence stand. NAT machines are infrastructure outside MachineScale.
- The proposal says both “new instances are added on demand” and “start with a single self-managed NAT instance”. Start at one and grow for sustained traffic when another subnet can use the capacity. One AWS subnet has only one route table. Moving a busy default route would lose connection state. Keep occupied subnets pinned during ordinary scaling. After machine failure existing connections can break. Only a new connection can be recovered.
- The testing skill says “S3 is the only cloud service a check may call.” Exercise the EC2 API against a local simulator and Linux networking in isolation. Record what was simulated. A live EC2 deployment, IAM enforcement, throughput on specific types and cost are outside these verdicts.

## Results

All three records passed on their first attempt. The commits below are successive checkpoints on the same branch. The only later change to the tested Rust source wrapped a function signature for rustfmt.

- [PYNAT-001](sdk/python/evidence/nat/PYNAT-001.md) passed 14 cases with the packaged SDK from `3f1526a63`. The ordinary AWS worker and disk declarations matched the prior SDK.
- [VNAT-001](daemon/evidence/nat/VNAT-001.md) used the daemon from `f458e27ae`. Two controller runs finished in 125.51 seconds without overlapping. A second owner was rejected. The simulated private worker had no public IPv4.
- [VNAT-002](daemon/evidence/nat/VNAT-002.md) used the handler from `0e176ff7f`. The simulator checked 647 EC2 request shapes. The first occupied route stayed put when the pool grew. In Linux, the external listener saw the translated source, the reply reached the worker and unsolicited inbound traffic was dropped.

The local AWS image built from `0e176ff7f` has digest `sha256:3918b6ebbbdcbea78323ad6f06da590e1d050dec049c2f53e000041553b15f04`. The existing SDK suite reported 363 tests with five skips and no failures. A background watch thread logged a client shutdown error as in 1.2.7.
