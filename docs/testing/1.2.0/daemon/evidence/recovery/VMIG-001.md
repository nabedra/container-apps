# VMIG-001 · Offline 1.1 to 1.2 conversion

**PASS** on 2026-12-12. The rehearsal ran the 1.1 daemon from `9b8f5b27d9ca80310ed6fdea6bd239395b627466` and the corrected 1.2 candidate with SHA-256 `03b46798b211928bca16ec0e69415615ceefe785ab89a4ad32544f710a597ce1`. Three controllers, one worker, a client, and a fixture registry shared a Docker internal bridge in WSL. The provider test used isolated API replies with synthetic external IDs.

- Read-only preflight rejected two unfinished provider operations, missing physical bindings, overlapping handler triggers, unresolved handler authority and an unbounded cron. A separate copy with the original local directory withheld was rejected. All four source fingerprints matched before and after the checks. [Blocked report](assets/VMIG-001/blocked-preflight.json) · [Controls](assets/VMIG-001/controls.json)
- Explicit review split the overlapping subscriptions into two disjoint authorized jobs, assigned the historical handler runs, confirmed the original local bind, and set a timeout and grant for the legacy cron. After the provider creates settled, a staged conversion was killed after the first controller snapshot. No destination was published and all source fingerprints matched. The original 1.1 nodes restarted at the same cluster ID and three-voter quorum. [Controls](assets/VMIG-001/controls.json) · [Restart logs](assets/VMIG-001/restarts.txt)
- The final stage had zero blockers. Independent checks on each controller matched the recorded Raft boundary, app and job identities, immutable table inventories, pins, the retained secret version and its version floor, usage totals, both directions of the named grant, cron cursor and suspension flags, old run IDs, and the original local and external disk identities. Each SQLite snapshot matched its associated state database byte for byte. The three logical inventories matched. [Mapping](assets/VMIG-001/mapping.json) · [Inventory](assets/VMIG-001/inventory.json)
- Activation retained the four machine IDs, original key, stopped apps, and unlimited app run duration. Exactly one old app pod mounted the local disk on its original machine. Its mounted sentinel matched the original and staged files, its secret had the expected version, and `local.internal` resolved to the original ready pod. The original candidate reported the reserved CPU and memory as the pod's limits. On the corrected candidate, v3 and Docker agreed on the original 0.04 CPU and 24 MiB limits with 0.02 CPU and 16 MiB reserved. [Live volume, limits and DNS](assets/VMIG-001/live-volume-and-dns.txt)
- No run matched a replayed legacy trigger. The old event log ended at 49. The new leader committed one isolated `volume.detach` event at 50. The fixture handler logged the dispatch and the provider action stayed fenced. A new canary became ready and a new manual job succeeded in one attempt with its expected log message. [Canary and run results](assets/VMIG-001/canary.jsonl)

The private bridge blocked a Docker Hub lookup by the ingress resolver after restart. DNS was verified from the migrated workload against the cluster's internal name. External IDs and retention were verified through committed storage records and the fixture provider. The rehearsal did not mount a real provider disk.

## Reproduce

Run from the repository root in WSL with the cached local images, Docker, Python 3, and local `sudo` for ownership-preserving state copies. The [fixture helper](../../helpers/recovery/VMIG-001/topology.sh) uses `nca-v3upgrade` and `172.31.236.0/24`. Build the legacy binary independently with no network.

```bash
archive=/tmp/nca-v3upgrade-build
legacy=/tmp/nca-v3upgrade-target/debug/nca
mkdir -m 700 "$archive"
git -c safe.directory="$PWD" archive 9b8f5b2 | tar -xf - -C "$archive"
(cd "$archive/daemon" && CARGO_TARGET_DIR=/tmp/nca-v3upgrade-target CARGO_PROFILE_DEV_DEBUG=0 cargo build --offline --locked --bin nca -j 4)

h=docs/testing/1.2.0/daemon/helpers/recovery/VMIG-001
w=/tmp/nca-v3upgrade
nca="$HOME/.cache/nca120-cargo/debug/nca"
bash "$h/topology.sh" prepare
NCA_BIN="$legacy" bash "$h/topology.sh" enroll
bash "$h/topology.sh" populate create
bash "$h/topology.sh" snapshot pending

upgrade() {
    local label=$1 m
    local sources=()
    shift
    for m in m1 m2 m3 m4; do sources+=(--source "$w/$label/$m"); done
    sudo -n python3 scripts/upgrade_1_2.py --nca "$nca" "${sources[@]}" "$@"
}

# This preflight must exit nonzero and report the pending provider operations.
upgrade pending > "$w/pending/preflight.json"
bash "$h/topology.sh" start
bash "$h/topology.sh" populate settle
```

Allow the stock 1.1 metering interval to commit usage and check there is no unfinished provider operation before the final source copy. A second nonzero preflight supplies the proposed mappings for review. In this disposable fixture, `verify.py resolutions` selects the two authorized test jobs, their disjoint events and the reviewed cron and disk settings from that report.

```bash
bash "$h/topology.sh" snapshot settled
upgrade settled > "$w/settled/preflight.json"
python3 "$h/verify.py" resolutions "$w/settled/preflight.json" > "$w/settled/review.json"
sudo -n python3 "$h/interrupt.py" scripts/upgrade_1_2.py "$nca" "$w/settled" "$w/settled/review.json" "$w/interrupted"
bash "$h/topology.sh" start
bash "$h/topology.sh" cli m1 cluster status
bash "$h/topology.sh" snapshot final
upgrade final --resolutions "$w/settled/review.json" --fenced --output "$w/v3" > "$w/mapping.json"
for m in m1 m2 m4; do
    id=$(printf '%016d' "${m#m}")
    sudo -n python3 "$h/verify.py" compare "$w/final/$m" "$w/v3/$id" "$w/mapping.json" > "$w/$m.inventory.json"
done
bash "$h/topology.sh" activate v3 "$nca"
bash "$h/topology.sh" verify-live "$w/mapping.json"
ids=$(python3 -c 'import json,sys; print(",".join(json.load(open(sys.argv[1]))["legacy_run_ids"]))' "$w/m1.inventory.json")
head=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["legacy_event_head"])' "$w/m1.inventory.json")
bash "$h/topology.sh" client m2 env VMIG_LEGACY_IDS="$ids" VMIG_EVENT_HEAD="$head" python3 - < "$h/canary.py"
bash "$h/topology.sh" clean
```
