# VNET-001 outgoing grants on the primary port

The local candidate was `f28603f8c986beddb718dd0e1f5e03803b69aea42438a9a90533cbee97ddde1a`. The two source apps, dual-protocol destination, and ordinary job ran on m1, m2, and m3. The campaign performed 2,280 attempts across 114 checks, with 20 attempts per check. It covered the initial policy, each TCP or UDP grant, DNS use on a TCP-only grant, a replacement source replica, removal and recreation, and explicit authorization of a new source.

The receiving bridges recorded 459 authorized round trips. The sending bridge recorded both directions of the final authorized UDP echo while the receiving capture was closing. The permitted total was 220 TCP and 240 UDP echoes. The 1,160 denied TCP attempts and 660 denied UDP attempts produced no matching packets on the receiving bridge. This included reverse initiation from the destination and requests to its metrics listener.

The app and job reverse-source reads matched their outgoing declarations at each phase. A grant to a portless target returned HTTP 400, and ordinary removal of the referenced target returned HTTP 409. Explicit removal advanced the cluster revision from 453 to 454 and gave all three source declarations version 454 with empty grant lists. Their containers and the unrelated portless pod kept their identities. The recreated app received `100.64.2.47` after the original `100.64.2.46`. The original sources stayed disconnected, and an explicitly authorized new source received 20 TCP and 20 UDP echoes.

The address-reuse rerun used candidate `3afa569c0006c47ec0207fe65a8f78d97b1081666d797e6fc015a4fc6c5cc3a3` on the same four-machine Docker fixture with fresh NCA state and /29 machine blocks. Four portless replicas on m3 occupied `100.100.40.19` through `100.100.40.22` after the original destination retired. The recreated destination reclaimed `100.100.40.18`. The two original source apps and the running job remained disconnected. Reverse initiation and metrics stayed denied, and a newly authorized app received 20 TCP and 20 UDP echoes from the recreated destination.

The rerun completed all 114 checks and 2,280 attempts. The receiving bridges showed all 460 authorized round trips. No packets matched the 1,160 denied TCP attempts or 660 denied UDP attempts on their receiving bridges. Referenced removal still returned HTTP 409. Explicit removal advanced revision 7 to 8, versioned all three source declarations at 8, and preserved the running source containers and the unrelated portless pod through that change.

Earlier harness runs exposed test limits. The packet trace shows a completed TCP handshake followed by the echo server closing after 250 ms, before the throttled client sent the request. The final driver uses a framed echo and a higher CPU and memory ceiling for its concurrent client processes.

```bash
export PYTHONPATH=sdk/python/src PYTHONDONTWRITEBYTECODE=1
base=docs/testing/1.2.0/daemon
output="$base/evidence/networking/assets/VNET-001"
bash "$base/helpers/networking/prepare-image.sh"
python3 "$base/helpers/networking/VNET-001/live.py" "$output" | tee "$output/flows.jsonl"
python3 "$base/helpers/networking/VNET-001/compare.py" "$output"
```

For the address-reuse follow-up, reserve the separate Docker test subnet and run the same campaign with the address assertion enabled.

```bash
export LIVE_PREFIX=nca-v3reuse LIVE_SUBNET_PREFIX=172.31.239
bash "$base/helpers/shared/live.sh" prepare
bash "$base/helpers/networking/VNET-001/enroll-small-blocks.sh"
bash "$base/helpers/networking/prepare-image.sh"
output=$(mktemp -d)
VNET_001_EXPECT_REUSE=1 python3 "$base/helpers/networking/VNET-001/live.py" "$output" | tee "$output/flows.jsonl"
python3 "$base/helpers/networking/VNET-001/compare.py" "$output"
bash "$base/helpers/shared/live.sh" clean
```

- [Client and admin observations](assets/VNET-001/flows.jsonl)
- [Packet comparison](assets/VNET-001/packet-checks.json)
- [Bridge capture m1](assets/VNET-001/m1-bridge.txt.gz), [m2](assets/VNET-001/m2-bridge.txt.gz), and [m3](assets/VNET-001/m3-bridge.txt.gz)
- [Earlier echo timeout on the two bridges](assets/VNET-001/earlier-echo-timeout.txt)
- [Address-reuse client and admin observations](assets/VNET-001/ip-reuse/flows.jsonl)
- [Address-reuse packet comparison](assets/VNET-001/ip-reuse/packet-checks.json)
- Address-reuse bridge captures [m1](assets/VNET-001/ip-reuse/m1-bridge.txt.gz), [m2](assets/VNET-001/ip-reuse/m2-bridge.txt.gz), and [m3](assets/VNET-001/ip-reuse/m3-bridge.txt.gz)
