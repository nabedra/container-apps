# VLINK-004 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `57356e71` |
| Machine | AWS reference machine, `m7i.2xlarge`, run `1224-002452-70311`, 2026-12-24 00:27 to 00:44 UTC |
| Command | `scripts/aws/check run VLINK-004 --ref 57356e71` (`helpers/VLINK-004/aws.sh`, unchanged) |
| Binaries (SHA-256) | product `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`; control `afa6af5e54237ae2c6128e56a03cdd6e3101f21c305b39de7da925e66974eb35` |
| Result | the check only records; no expectation of the product run was observed false |

| Sentence | Observed |
| --- | --- |
| 3 controllers and 2 workers behind the firewall, a link of scope `admin` | The committed fixture; every scenario started below a load of 8 |
| (1) no call after T + 5 s, no change by the link committed | 0 calls, 0 connection attempts, 0 receipts after T |
| (1) app B answers every request, same pod IDs | 706 of 706; same two pods |
| (2) removal returns within 5 s; the website never hears again | 0.01 s; 0 calls; B 1,007 of 1,007 |
| (3) from 5 s after the removal nothing changes and no answer other than an error | No such answer, no receipt, revision unchanged, no secret, no stop, no scale |
| (3) 5 s after the controller is back it makes no call | 0 calls, 0 connection attempts, also while still cut off |
| (4) restored cluster: `nca link list` empty, no call | Empty, no link row, 0 calls |
| Control (links kept in memory) goes on calling and fails (1) | 32,739 calls after T + 5 s, up to 122 s; committed nothing |

As on `982a4fc9` (PASS).

## Rerun

```sh
scripts/aws/check run VLINK-004 --ref 57356e71
```
