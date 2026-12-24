# VCERT-001..004, COR-079..084, FT-026..028 on 1.2.6: how each sentence is observed

Each record's `aws.sh` runs the existing check on a cluster of 1.2.6, then the control its row names.
`common.sh` lays the 1.2.6 copies (`over/`, `over-live/`) over a work copy of the older scripts, so nothing of an
older release is edited. Exit 0 only if every line is PASS. The readings are those of `docs/testing/1.2.6/READINGS.md`,
"Older records".
Run: `scripts/aws/check run <ID> --ref <branch with the 1.2.6 product>`.

| Record | Sentences of the pass criteria | Line of aws.sh, from |
| --- | --- | --- |
| VCERT-001 | five forms give one id and fields; every row of the checks table refused, set unchanged, valid upload after | fixed tests `accepts_every_format`, `rejects_bad_input`; SDK tests |
| | live add, list, get, remove equal across Python, `nca cert`, HTTP; three errors equal | rows `VCERT-001` of `vcert_more.py` |
| VCERT-002 | stored leaf per name by SNI, moves on adds, no restart, `routes` as observed; control wrong fingerprint | rows `VCERT-002` of `vcert.py`; `selection_and_render` |
| VCERT-003 | new leaf within 10 s on each ingress; failures not above the control's; `replaced`, repeat add, 409, force, second remove | rows `VCERT-003` of `vcert.py`; `renewal_and_removal` (timed machine) |
| VCERT-004 | key and password found nowhere but the key file, modes; access table; peer route; planted copy found | rows `VCERT-004` of `vcert_more.py`; `authorization_and_secrecy` |
| COR-079 | 200 of 200 to the expected app, path unchanged; third machine nothing on 80; control fails 100 | `run.py`; control `ingress-init-only.patch` (1.2.6) |
| COR-080 | 6 of 6 checks; `b.test` to internal serves TLS within 30 s, pod ids unchanged; control fails the chain | `run.py` with the outbound rule; control `internal-as-true.patch` |
| COR-081 | no response from a not-ready pod outside 5 s; each ready pod answers within 5 s; 4,000 requests; control | `run.py`, `analyze.py`; control `every-allocated.patch` (timed) |
| COR-082 | 0 failed of 6,000 in each of 3 runs; v1 and v2 seen; last 25 s v2; control 1 failed | `run.py`; control `sigkill-at-once.patch` (timed) |
| COR-083 | last `X-Forwarded-For` entry and `X-Forwarded-Proto` in 400 of 400; control fails 200 forged | `run.py`; control `forward-client-xff.patch`. "appended after any value the client sent" is NOT MET: the value is dropped, so PARTIAL_PASS at best |
| COR-084 | 4 combinations: 1,000 messages, one more after 5 idle minutes, 60 events within 1 s; control first event after 50 s | `run.sh`, `analyze.py`; control `control.patch` (timed) |
| FT-026 | 100 % 2xx in both phases, same fingerprint, same configuration after the restart; control fails | `run.py`, `analyse.py` (R1..); control `empty-config-without-voter.patch` (1.2.6) |
| FT-027 | 100 % 2xx through machine 2, no TLS error, its configuration unchanged, for kill and proxy stop | `run.py`, `analyse.py` (whole-run and window lines); the row names no control |
| FT-028 | every failure within 10 s of the stop, then 100 % 2xx, 5 repetitions; control fails later than 10 s | `run.py`, `analyse.py`; control `no-upstream-failure-handling.patch` (1.2.6, timed) |

## What observes the same on 1.2.6

| Where | 1.2.5 | 1.2.6, in the copy |
| --- | --- | --- |
| `egress.sh` (COR-080, FT-026, FT-027) | restart, `resolv.conf` and `wget` in `nca-caddy`; logs of `nca-caddy`, `nca-caddy-dns` | `systemctl restart nca-ingress`; `curl` in the namespaces of the `nca-ingress@N` process; journal of `nca-ingress*` and `nca` |
| COR-080 `run.py` | root and storage under `/var/lib/nca/caddy` | the one internal root from `GET /v3/certificates/{id}`; storage `/var/lib/nca-ingress/` |
| COR-084 `run.sh`, FT-026 `run.py` | root and leaf files of Caddy | the root from the API; the leaf from `certificates/*.json` (FT-026) |
| COR-083 `run.py` | `ss` names `caddy` | `ss` names `nca`; the machines' probes on port 80 left out |
| COR-082 `run.py` | proxy container logs | also the journal of `nca-ingress*`; load 40 s after the update |
| FT-026 `cfgsample.sh`, `analyse.py` | `:2019/config/`, hosts file; `Caddy config loaded`, `POST /load` | `table.json` without its number, and its pods; R5 and R6 read the tables in use |
| FT-027 `run.py`, `analyse.py` | `:2019/config/`; kill, stop, inspect, events of `nca-caddy` | `table.json`; the two sockets, the switch and the processes stopped and kept stopped; units and PIDs |
| `vcert.py` | `cert_list` has the uploaded ones | the items of kind `uploaded` |
| `vcert_more.py` | `:2019/config`, `autosave.json`, `certs/<id>/key.pem` | the whole state directory (JSON strings decoded), the units' journal, the control socket; `certificates/<sha256(id)>.json`, 0600 in 0700 |
| Controls | patches of the Caddy configuration and `machine/mod.rs` | `COR-*/`, `FT-*/` patches here (`ingress/proxy.rs`, `ingress/body.rs`, `ingress/table.rs`, `state/automatic.rs`, `machine/mod.rs`); COR-081 and COR-082 keep the 1.2.2 patches |

The fixtures install `nca` with mode 0755. Up to `f55a7054b` the ingress, a user of its own, could not execute the
0700 binary of the older fixtures; since then it runs a copy that every user may read.

## Not observed or weaker on 1.2.6

- VCERT-002: the fixed test `selection_and_render` renders the Caddy configuration, which 1.2.6 keeps only for the
  move. It passes and says nothing about the table 1.2.6 sends; the live rows of `vcert.py` do.
- COR-083: "appended after any value the client sent" (above).
- COR-082: the row says "plus 30 s"; the load goes on for 40 s (READINGS).
