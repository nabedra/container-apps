# VLINK-003 on `merge/fixes-into-125`: PASS

| | |
| --- | --- |
| Commit | `57356e71` |
| Machine | AWS, `m7i.xlarge` spot, run `1224-002452-70311`, 2026-12-24 00:26 to 00:41 UTC |
| Command | `scripts/aws/check run VLINK-003 --ref 57356e71` (`helpers/VLINK-003/aws.sh`, unchanged) |
| Binaries (SHA-256) | product `0dcc54e1804ea1f688a86be8cd6967aab5e90548651a48b5eff51184db339f4d`; control `8f361b2413f5b12a72acf46e7a5d805724647315d19d4580aee8c6bfbe9f211c` |
| Result | the check only records; both parts ran to their end, no harness error |

| Sentence | Observed |
| --- | --- |
| Five links, one of each scope | Yes |
| (1) statuses equal to a direct key of the same scope; outside every link `403`; streams apart | 106 rows, 510 pairs, 390 compared: 0 unequal statuses or codes; none outside every link answered anything but `403` through a link; `follow` 400 through every link; all 88 router routes but the empty secret name |
| (2) revision and event cursor unchanged by every refused write | 202 of 202 (on `982a4fc9`: 201, one moved by a timer event) |
| (3) a website answer with scope `admin`; admin key, forged headers and `/v3/local/backup` in every written form: no `2xx`, no change | The scope stayed `read`; 15 requests `403` or `404`, each unchanged; `forged` does not exist |
| (4) audit: the secret set through the `admin` link, each refused route, each link added | `secret.set` by `link/`; 329 refused pairs, 0 without a line; five `link.added` |
| Control (honours `Authorization`) accepts the deploy of (3) and fails | 200, revision 1 to 2, `forged` exists |

One extra request beyond the record saw the cursor move by `machine.idle`, a timer event.

## Rerun

```sh
scripts/aws/check run VLINK-003 --ref 57356e71
```
