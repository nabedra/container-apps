# VCERT-001..004, COR-079..084, FT-026..028 on 1.2.6: how each sentence is observed

Each record's `aws.sh` runs the existing check where it is, on a cluster enrolled with `nca setup`
(`common.sh`, `live`), then the control its row names. Exit 0 only if every line is PASS.
Run: `scripts/aws/check run <ID> --ref <branch with the 1.2.6 product>`.

| Record | Sentences of the pass criteria | Line of aws.sh, from |
| --- | --- | --- |
| VCERT-001 | five forms give one id and fields; every row of the checks table refused, set unchanged, valid upload after | fixed tests `accepts_every_format`, `rejects_bad_input`; SDK tests |
| | live add, list, get, remove equal across Python, `nca cert`, HTTP; three errors equal | rows `VCERT-001` of `vcert_more.py` |
| VCERT-002 | stored leaf per name by SNI, moves on adds, no restart, `routes` as observed; control wrong fingerprint | rows `VCERT-002` of `vcert.py`; `selection_and_render` |
| VCERT-003 | new leaf within 10 s on each ingress; failures not above the control's; `replaced`, repeat add, 409, force, second remove | rows `VCERT-003` of `vcert.py`; `renewal_and_removal` (timed machine) |
| VCERT-004 | key and password found nowhere but the key file, modes; access table; peer route; planted copy found | rows `VCERT-004` of `vcert_more.py`; `authorization_and_secrecy` |
| COR-079 | 200 of 200 to the expected app, path unchanged; third machine nothing on 80; control fails 100 | `run.py`; control `ingress-init-only.patch` |
| COR-080 | 6 of 6 checks; `b.test` to internal serves TLS within 30 s, pod ids unchanged; control fails the chain | `run.py` with the outbound rule; control `internal-as-true.patch` |
| COR-081 | no response from a not-ready pod outside 5 s; each ready pod answers within 5 s; 4,000 requests; control | `run.py`, `analyze.py`; control `every-allocated.patch` (timed) |
| COR-082 | 0 failed of 6,000 in each of 3 runs; v1 and v2 seen; last 25 s v2; control 1 failed | `run.py`; control `sigkill-at-once.patch` (timed) |
| COR-083 | last `X-Forwarded-For` entry and `X-Forwarded-Proto` in 400 of 400; control fails 200 forged | `run.py`; control `forward-client-xff.patch`. "appended after any value the client sent" is NOT OBSERVED: the value is replaced |
| COR-084 | 4 combinations: 1,000 messages, one more after 5 idle minutes, 60 events within 1 s; control first event after 50 s | `run.sh`, `analyze.py`; control `control.patch` (timed) |
| FT-026 | 100 % 2xx in both phases, same fingerprint, same configuration after the restart; control fails | `run.py`, `analyse.py` (R1..); control `empty-config-without-voter.patch`, ported here |
| FT-027 | 100 % 2xx through machine 2, no TLS error, its configuration unchanged, for kill and proxy stop | `run.py`, `analyse.py` (whole-run and window lines); the row names no control |
| FT-028 | every failure within 10 s of the stop, then 100 % 2xx, 5 repetitions; control fails later than 10 s | `run.py`, `analyse.py`; control `no-upstream-failure-handling.patch`, ported here (timed) |

## Places that look inside Caddy or CoreDNS

"1.2.6" is read from plans/1.2.6, not from code. The orchestrator fixes each reading before the counted run.

| Where | 1.2.5 | What observes the same on 1.2.6 |
| --- | --- | --- |
| egress.sh (COR-080, FT-026, FT-027) | `docker restart nca-caddy`; resolv.conf and `wget` inside `nca-caddy` | restart `nca-ingress@*`; the machine's resolv.conf; `wget` on the machine. ACME is now the leader daemon's: its journal |
| egress.sh, analyse.py | `docker logs nca-caddy`, `nca-caddy-dns` (ACME tries, dial errors) | `journalctl -u 'nca-ingress*' -u nca`; no resolver log |
| COR-080 run.py | `/var/lib/nca/caddy` root.crt and certificate search; skips container `nca-caddy` | cluster root from `GET /v3/certificates/{id}` `root`; search `/var/lib/nca-ingress`, `local.db`, `GET /v3/certificates` |
| COR-084 run.sh, FT-026 run.py | root and leaf files under `caddy/data/...` on each machine | the one cluster root from the API; the leaf from the handshake |
| COR-083 run.py | `ss` shows the held connection with process `caddy` | process `nca` (`nca ingress`) |
| COR-082 run.py | proxy container logs | `journalctl -u 'nca-ingress@*'` |
| FT-026 cfgsample.sh, FT-027 run.py | `GET 127.0.0.1:2019/config/` | `/var/lib/nca-ingress/table.json` and the table number of `Hello` on `/run/nca-ingress/<n>.sock` |
| FT-026 cfgsample.sh | hosts file `caddy/upstreams/hosts` | the pods in `table.json` |
| FT-026 analyse.py | daemon line `Caddy config loaded routes=N`; Caddy `POST /load`, `config is unchanged` | the line `proxy/ours.rs` logs when it sends a table, or finds it equal |
| FT-027 run.py | kill, `docker stop`, `docker inspect`, `docker events` of `nca-caddy` | stop `nca-ingress-80.socket`, `-443.socket` and `nca-ingress@*.service`; a kill alone is restarted by systemd |
| vcert_more.py | `:2019/config`, `autosave.json`; key only in `caddy/certs/<id>/key.pem`, 0600 in 0700 | no admin API or autosave: `table.json`, control socket; key in `/var/lib/nca-ingress/certificates/<id>.json`; its tree and the units' journal must be searched |
| vcert_more.py | "proxy container on m2 across the restart" (info) | the pids of `nca-ingress@*` |
| `selection_and_render` | renders the Caddy configuration (`load_files`) | the table the daemon sends, if the fixed test is rewritten |
| lib.sh, images.sh | pre-pull of the two images | not needed |
| Controls (all but COR-082) | patches of `proxy/mod.rs`, `machine/mod.rs`, `net/mod.rs` | new patches against `daemon/src/ingress/` and `proxy/ours.rs`; COR-079, COR-081 and FT-026 may only need re-applying |

## Wording that does not hold on 1.2.6 (not reworded here)

| Record | The row says | 1.2.6 |
| --- | --- | --- |
| VCERT-004 | "written in the clear only to `certs/<id>/key.pem`"; "Caddy config, autosave file"; "`GET :2019/config`, the Caddy autosave file" | the key is in `certificates/<id>.json`; there is no `:2019` and no autosave |
| VCERT-003 | "through one proxy load of the same class as adding a route" | one table sent to the ingress |
| COR-080 | "the proxy's local root read from that machine"; "issued by the ingress proxy's local CA" | one root for the cluster, issued by the leader |
| FT-026 | "the proxy's loaded configuration identical"; "posts the same route configuration" | the table in use; "posts" is sending a table |
| FT-027 | "ingress proxy container stopped"; "proxy configuration unchanged" | ingress units stopped; table unchanged |
| COR-083 control | "passes the client's header through unchanged" | holds; needs a new patch |
| COR-084 control | "response buffering on" | holds only if a buffering build can be written against our proxy |

## Readings the check had to take on 1.2.5 (for the orchestrator to confirm)

- COR-082. The row says "during an update from `v1` to `v2` plus 30 s" and "at least 6,000 per run". With a rollout
  of about 11 s the first gives about 5,600 requests (run of 2026-12-24: 5,667, 5,592, 5,592, none failed). The
  check keeps the load for 40 s after the rollout, which contains the 30 s the row names and reaches 6,000.
- COR-083. `run.py` also required every SYN to port 80 or 443 on an ingress machine to come from a client. Since
  the machine probes of 1.2.2 (port 80, once a second, between machines) that cannot hold; those are left out.
  The row does not ask for it.
