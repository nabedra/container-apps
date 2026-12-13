# Reviewing a 1.1 cluster for the 1.2 beta

This conversion targets 1.2.0. [1.2.2](release-1.2.2.md) reads no state written by an earlier version: start a new cluster.

Run `scripts/upgrade_1_2.py` against an isolated copy of every enrolled machine. Supply one `--source` directory per machine and point `--nca` at the matching 1.2 binary. Omit `--output` for preflight. The script runs conversion in private copies and prints a JSON report. Any entry in `blockers` prevents conversion. Store the report privately because it identifies machines, images and disks.

Check `mappings`, `ignored`, `local_disks`, `external_volumes`, `legacy_runs` and the extra reservation required on **each** controller. The `preserved` section gives row counts and SHA-256 digests of the tables that conversion must leave unchanged. The digests cover typed SQLite values in primary-key order. They do not verify volume contents. Verify independent backups, file ownership, disk checksums and the host mapping separately.

Pass decisions in a JSON file using `--resolutions review.json`. Omit sections with no decisions. Replace every example identifier and value with evidence from this cluster. Unknown fields and unused mappings block the upgrade.

```json
{
  "crons": {
    "nightly": {"timeout_ms": 1800000, "connects_to": ["db", "dns/udp"]}
  },
  "handlers": {
    "operations/volume.*": {
      "id": "storage",
      "incarnation": 4,
      "revision": 28,
      "infrastructure": true,
      "paused": false,
      "connects_to": []
    }
  },
  "webhooks": {"monitor": false},
  "local_disks": {
    "db/data/0": {"machine": "0000000000000003", "incarnation": 2}
  },
  "history": {
    "hr-2222222222222222": {"id": "storage", "incarnation": 28, "revision": 28}
  },
  "discard_ignored": ["cron/nightly/port", "volume/web/cache/retain"]
}
```

## What each decision means

* **Crons** keep their ID, image pin, schedule, timezone, retries, labels, pause flag and original cursor. Scheduled jobs use `overlap="allow"`. Supply a positive integer `timeout_ms` only for an unbounded attempt. Supply `connects_to` only when the old cron used an app's network context. List each destination explicitly, using `[]` for no access. Each named connection becomes an outgoing grant on its source. A bidirectional connection produces two grants. A missing destination or one without a primary listener needs correction in 1.1.
* **Handlers** use the exact key `app/event-pattern`. Confirm the source app incarnation and revision, the new job ID and its outgoing grants. Match `paused` to the app's original stopped flag. The job inherits the app labels and handler timeout, resources and image pin. After conversion, starting, stopping or deleting the app has no effect on that job. Multiple handlers may share a job ID when their execution settings, authority, grants, revision and suspension match. An optional `on` array narrows a wildcard to disjoint event patterns, for example `["volume.attach", "volume.detach"]`. Review the loss of any omitted subscriptions. Overlapping triggers within the old app require explicit resolution.
* **Authority** requires an explicit `infrastructure` decision for each handler. Use `true` only for an authorized controller responder with no outgoing grants. Webhooks subscribed to capacity, machine or volume events also require a boolean decision by ID. Use `false` for observers. A responder needs actionable events only. Each action can have one owner. External storage requires active coverage of all five volume actions. Check that the pinned images and external responders understand the new API and credentials before releasing the fence.
* **Local disks** use `app/volume/slot`. Confirm the exact original machine and app incarnation from deployment and disk records. A reused name alone cannot establish ownership. Conversion requires a matching live app or a recorded deployment for that incarnation. An unverifiable disk stays blocked. Local persistent volumes keep the original ID, home and data path. External IDs, zones, sharing and retained records remain unchanged.
* **History** requires an explicit job ID, incarnation and revision for each old handler run. Consult the old deployment and handler delivery records. The new job incarnation is initialized to the source revision shown in its mapping. For an older owner use its independently verified historical identity. The original run ID and engine key still identify the logs. Legacy handler metering stays in its original app totals because 1.1 aggregated these contributions with app usage. Per-attempt timestamps or exit codes absent in 1.1 cannot be recovered.
* **Ignored fields** use the exact paths reported in `ignored`. Serialized defaults for job port 8080, absent health and metrics ports, and ephemeral retention set to true are discarded automatically. A non-default value requires an explicit entry in `discard_ignored`.

## Recheck before cutover

Resolve outstanding work in 1.1, including pending deliveries, active attempts, provider requests and unsettled usage. No review entry bypasses these checks. Repeat preflight on the final fenced input. The original app incarnations, suspension and runtime settings are preserved with no app time limit. A separate timestamp prevents dispatch of scheduled ticks at or before conversion. Event jobs admit newly committed events only. Original 1.1 revision records remain in the database. Direct rollback to them is blocked because they do not carry the independent grants and backing decisions needed for safe replay. Review and deploy a converted specification instead.
