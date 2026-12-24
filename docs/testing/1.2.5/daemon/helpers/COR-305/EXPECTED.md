# COR-305: what is expected, fixed before the first run

Record: `docs/testing/daemon/rubrics/correctness.csv`, row COR-305. Product under test: F, `release/1.2.5`
at `982a4fc9`, the shipping binary `nca-125-6b8e39dc`
(SHA-256 `93c5ef2e28543f324de314194933c678853b10e3c57278f42f8e64d8096cedbd`).

No check of this record was found in the repository, on any branch, or in the earlier work directories
(`STATUS.md` lists it as PENDING with no evidence). This check is new. The method of the fake service in a
network namespace of its own is SEC-303's.

## Readings

| The record says | The product or another text | What is checked |
|---|---|---|
| "fake metadata services reachable at the metadata address of each machine" | F asks `169.254.169.254` on its own only when the firmware names a cloud. These Docker machines name none (`docs/testing/1.2.5/READINGS.md`, "Decided along the way") | Each machine has its own fake at `169.254.169.254:80`, and its daemon is told to ask it with `metadata_url` = `http://169.254.169.254` in `/etc/nca/config.json`, written before `nca setup` / `nca join`. That a daemon asks the address unprompted because of its firmware is **not observed** |
| "one machine with no service" | | m5 has the same `metadata_url` and nothing answers there: its packets leave by the default route and the fixture's firewall drops them. Silent, not refused |
| "the AWS fake records zero requests without a token" | A token is obtained by a `PUT /latest/api/token`, which cannot carry one | Every request the daemon sends except that `PUT` carries the token the fake issued; the fake received requests |
| "each machine reports exactly the fixture's ... instance_type" (Hetzner) | Hetzner's metadata names no server type (`facts.rs`) | The Hetzner fixture has no instance type: `null` expected |
| zone of Azure | Azure gives a location and a zone number | The fixture's zone is `location-number` |
| "the same fields in machine events" | `docs/api/v2.md` §12.2: `machine.joined` carries all four; `machine.idle` carries `instance_id`, `instance_type`, `zone` and no `cloud`; other machine events carry `machine_id` | Every one of the four fields that an event's documented payload has is compared. `machine.idle` without `cloud` is as documented, and said in the report |
| "its join completes within 15 s" | | Wall time of the `nca join` command on m5, taken inside the machine, at most 15.000 s, exit 0, and the machine `active` afterwards. 1-minute load below 8 before it |

One setting beside `metadata_url`: `idle_after` 30 s (default 5 min), so that `machine.idle` is seen.

## Fixture

Five bare machines of the 1.2.5 fixture (`helpers/shared/cluster.sh machines 5`), image
`nca-live-machine:1` plus `python3`. m1 runs `nca setup` (only controller). m2 and m3 join with one
`machines.invite(labels={"capacity_type": "spot"}, max_uses=2)`; m4 and m5 with plain invites.

| Machine | Fake | cloud | zone | instance_id | instance_type |
|---|---|---|---|---|---|
| m1 | Hetzner | `hetzner` | `fsn1-dc14` | `30500001` | null |
| m2 | AWS, IMDSv2 only | `aws` | `eu-north-1b` | `i-0305aaaa000000002` | `m5.large` |
| m3 | GCP | `gcp` | `europe-west4-a` | `3050000000000000003` | `e2-standard-4` |
| m4 | Azure | `azure` | `westeurope-1` | `c0305000-0000-4000-8000-000000000004` | `Standard_D2s_v5` |
| m5 | none | null | null | null | null |

## Expected, sentence by sentence

| ID | Expected |
|---|---|
| fixture | No machine has `/sys/class/dmi/id` naming a cloud; each daemon's journal says it reads the configured `metadata_url`; each fake received requests with user agent `nca/...`; m5 sent packets to the address |
| C1 | m1 to m4: `GET /v3/machines` and `machines.list()` report exactly the row above |
| C2 | m5: all four null / None, in both |
| C3 | m5's join: exit 0, at most 15.000 s, then `active` |
| C4 | AWS fake: zero requests without a valid token, the token `PUT` aside; at least one `PUT` and three `GET`s |
| C5 | After the joins: m2 and m3 have exactly `{"capacity_type": "spot"}`, m4 and m5 `{}` |
| C6 | `machines.label(m2, {"tier": "a", "capacity_type": None})`: m2 then has exactly `{"tier": "a"}`; m3 unchanged |
| C7 | `machines.list(labels=...)` returns exactly: before C6, `capacity_type=spot` {m2, m3}, `capacity_type=ondemand` none, `tier=a` none. After C6, `capacity_type=spot` {m3}, `tier=a` {m2}. After a second call `label(m3, {"tier": "a"})`: `tier=a` {m2, m3}, `tier=a` and `capacity_type=spot` {m3}, no filter all five |
| E1 | `machine.joined` of every machine carries the row above (all four) and the labels of its token |
| E2 | `machine.idle` of m2 to m5 carries the row's `instance_id`, `instance_type`, `zone` |
| P | Placement table of an app with 5 pods before and after the label calls: recorded, not judged (COR-014's) |

## Negative control

`control.patch` on F: the AWS read sends no token (IMDSv1 only). Same run, same fakes. Expected: m2
reports null for all four (record's sentence), its events too, the AWS fake shows the tokenless `GET`
answered `401`, so C1 (m2), E1 (m2), E2 (m2) and C4 are false and everything else holds as above. Beside
it: the fake is then switched to accept a tokenless request and m2's daemon restarted; the control build
then reports the AWS row, which shows that its v1 read works and that the null came from the rejection.

## Not covered by this check

A cloud host's firmware and the unprompted read of the address; real clouds; a service that accepts a
connection and never answers; the role keys read for ECR (`aws_iam`).
