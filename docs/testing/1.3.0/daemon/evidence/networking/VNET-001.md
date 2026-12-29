# VNET-001 of 1.2.0 on 1.3.0

**PASS** on 2026-12-29 in [one GitHub run](https://github.com/nabedra/container-apps/actions/runs/52617897523).
The [primary-port grants record](../../../../1.2.0/daemon/rubrics/networking.csv)
used the original [traffic driver](../../../../1.2.0/daemon/helpers/networking/VNET-001/live.py)
and [packet comparison](../../../../1.2.0/daemon/helpers/networking/VNET-001/compare.py).

The runner built `b27530db2a0130605189015a0d8b33f5cb67a6ba` with
`cargo build --release --locked` in `daemon/`. All three machines ran `nca 1.3.0`
with SHA-256 `bf9b9f17b2ec0df02f074552884437f683a5622d3229eace0debc94ae8348aea`.
The [wrapper](../../helpers/VNET-001-1.2.0/run.sh) used `setup` and `join` to enroll
three Debian Docker machines as controllers, each with 2 CPUs and 3 GiB on
[Ubuntu 24.04.5](assets/VNET-001/environment.txt). App A ran on m1, B and
the ordinary job on m2, and the destination on m3.

The [client and admin log](assets/VNET-001/flows.jsonl.gz) contains 114 groups of
20 attempts each. The [packet comparison](assets/VNET-001/packet-checks.json)
matched all 460 authorized echoes on the receiving bridges. The 1,820 denied
attempts produced no matching packets there.

| Protocol | Round trips | Denials |
| --- | ---: | ---: |
| TCP | 220 | 1,160 |
| UDP | 240 | 660 |

Reverse lookup matched the grants before any access, after each of five grants,
after A changed from `100.100.40.2` to `100.100.40.4`, after recreation and
after the control. Reverse initiation and metrics port 9090 stayed blocked.
With only TCP granted, DNS gave A 20 TCP echoes on port 8080 and zero UDP echoes.

A portless target returned HTTP 400. Removing the referenced destination returned
HTTP 409. Explicit disconnect advanced revision 7 to 8, cleared all three grant
lists and changed source versions 7, 4 and 6 to 8. The source containers and
unrelated portless pod kept their identities. The old sources lost access after
removal and stayed blocked when four filler pods forced reuse of `100.100.40.18`.
The explicitly authorized new source received 20 TCP and 20 UDP echoes from that
same address.

Bridge captures are available for [m1](assets/VNET-001/m1-bridge.txt.gz),
[m2](assets/VNET-001/m2-bridge.txt.gz) and [m3](assets/VNET-001/m3-bridge.txt.gz).
The [timings](assets/VNET-001/timings.txt) include enrollment and cleanup.

## Dispatch

The Ubuntu 24.04 workflow came from `7ab6aec8a601c20e392878900278a414b8cfb5d9`.
From the repository root in PowerShell, the following sends the saved wrapper as the command.

```powershell
$command = (Get-Content -Raw docs/testing/1.3.0/daemon/helpers/VNET-001-1.2.0/run.sh).Replace("`r","")
gh workflow run record.yml --repo nabedra/container-apps --ref check/130-perf001-ubuntu24 -f record=VNET-001 -f ref=b27530db2a0130605189015a0d8b33f5cb67a6ba -f "command=$command"
```
