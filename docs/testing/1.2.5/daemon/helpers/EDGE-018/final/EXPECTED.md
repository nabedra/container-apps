# EDGE-018 on the commit that ships: what is expected, fixed before the first run

Record: `docs/testing/daemon/rubrics/edge_cases.csv`, EDGE-018 "Zero pods and back". Product under test:
`release/1.2.5` at `982a4fc9` (F), built on a GitHub runner by the `record` workflow
(`cargo build --release --locked`). Nothing here is changed after the first run.

## What is run

The committed check, **unchanged**: `docs/testing/1.2.2-backlog/helpers/EDGE-018/` (`run.sh`, `collect.py`,
`analyze.py`, with `helpers/shared/live.py`) and its evidence `docs/testing/1.2.2-backlog/evidence/EDGE-018.md`.
It runs once, then its control once on a fresh cluster (`EDGE018_CONTROL=scale1`), then its offline control
(`analyze.py --swap-markers`) on the product run's data.

## What differs from the earlier run, all of it in `runner.sh`

1. **Cluster.** The earlier fixture uses `nca install` and `nca init`, which 1.2.5 does not have. The cluster
   is brought up by the 1.2.5 fixture (`docs/testing/1.2.5/daemon/helpers/shared/`) with `nca setup` and
   `nca join`, in the same shape and order: m1 (setup, controller, ingress), m2 (controller, ingress, joined
   to m1), m3 (worker, joined to m2), m4 (controller, joined to m2). Machine containers keep 2 CPUs and 3 GiB.
2. **Place.** A GitHub runner (one virtual machine; the SDK runs on the runner host against m2) instead of
   the laptop. The machines have no upstream resolver and reach nothing but each other and the fixture.
3. **`FORWARD` policy `DROP`** on every machine once the cluster has formed, as on a host where Docker sets
   it (F builds the pod network itself). The earlier run had `ACCEPT`.
4. **Added, beside the committed check** (it judges none of them): `record_reading.py` (below), a lookup from
   a machine's own network and the time of the `503` (`probe`), and the pods' CPU cap and throttling.

## Readings

1. **"`nca connections` still lists the connection"**: no such command. The calling app's declaration and
   `apps.sources` of the target, as in the earlier run.
2. **"3 VMs"**: 4 machine containers, as in the earlier run.
3. **"DNS returns no address record"**, the record, against **`rc != 0`**, the committed check's condition
   "zero: DNS from the calling pod returns no address for db, 0.db and 1.db, A and AAAA". On F the resolver
   answers `<app>.internal` of a connected app that has no pod with `NOERROR` and no address
   (`daemon/src/net/dns.rs:348-354`; `docs/api/v3.md`: "with no address while there is none"); the earlier
   run saw `NXDOMAIN`. `0.db.internal` and `1.db.internal` of a slot that is gone are still `NXDOMAIN`.
   **Reading checked: the record's.** `analyze.py` runs unchanged and its result is reported as it comes;
   `record_reading.py` judges the same data by the record's words: no address, and the resolver did answer
   (`NXDOMAIN`, or `NOERROR` without an address; a timeout, `SERVFAIL` or a refusal does not count). The
   orchestrator decides which holds.
4. **The fresh app's name.** `cl` has no connection to `fz`. On F such a name is not answered by NCA for that
   pod: it goes to the machine's resolver, which in this fixture has no upstream. The committed condition "no
   address" therefore cannot fail there. So the name is also asked from a machine's own network, where NCA's
   resolver answers from its whole table. `db.internal` asked the same way is the probe's own control.
5. **"its routes answer HTTP 503 from the ingress proxy"**: on F the `503` of an app with `scale=0` comes
   after up to 0.5 s (`docs/api/v3.md` "Sleep and wake"). Still a `503` through the proxy. The time is
   recorded and not judged: the record names none.
6. **"the local run log"**: the runner's log of the run.
7. **"holds no reservation"**: CPU and memory of the pods, as in the earlier verdict; the two volumes' disk
   stays allocated.

## Expected

- Product: all 30 checks of `analyze.py` pass, with one exception foreseen: the DNS check of reading 3, if
  busybox `nslookup` exits 0 on a `NOERROR` answer without an address. Then 29 of 30.
- `record_reading.py`: all 6 lookups of the "zero" stage hold no address and were answered.
- Probe: `db.internal` answers the two pods' addresses, `fz.internal` no address; the route of `fz` answers
  `503` on m1 and m2.
- Control `scale1`: fails at least the checks on the containers being gone, the pod count, the released
  reservation, the DNS samples, the route's `503` and the fresh app; `record_reading.py` fails; the probe's
  `fz.internal` answers an address.
- Control `--swap-markers`: 4 checks fail, as before.
