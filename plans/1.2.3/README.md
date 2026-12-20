# Nabedra Container Apps 1.2.3: the cluster meters, the receiver prices

**Accepted 2026-12-20: the owner ordered this plan implemented as 1.2.3.** Today the cluster holds a price sheet (`PriceSheet`, `cluster.prices`, `usage.costs`) and keeps 400 days of usage rows on every controller. This plan removes both. The cluster measures usage, posts it to one HTTPS URL on a fixed cadence with the workload's labels, and forgets it once the receiver answers `2xx`. Prices, balances and invoices live in the receiver. A label quota bounds what an account can start between two reports. Branch `release/1.2.3`, cut from `backlog/1.2.2` at `c405ce67` with `main` at `0348108f` merged. File and line references below were written against `main`: find each symbol by name. The frozen records are in [docs/testing/1.2.3](../../docs/testing/1.2.3/daemon/STATUS.md).

## What the user types

```python
from nabedra_container_apps import App, Cluster, Secret, UsageWebhook

with Cluster.from_env() as cluster:
    cluster.secrets.set("usage-signing-key", SIGNING_KEY)
    cluster.deploy(
        UsageWebhook(url="https://billing.nabedra.com/nca/usage", secret=Secret("usage-signing-key"),
                     every="60s", split_by="account"),
        App("api", image="ghcr.io/acme/api:2", scale=3, reserved_cpu=0.5, max_cpu=2,
            reserved_memory="512Mi", max_memory="1Gi", labels={"account": "acct_42", "env": "prod"}),
    )
```

"Tags" are the `labels` that `App` and `Job` already take. Every record carries all of them.

## What arrives, every 60 seconds

```http
POST /nca/usage
Content-Type: application/json
X-NCA-Signature: t=1797760861042,v1=5f2c...            (same scheme as Webhook)

{
  "id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10.1.1842",
  "cluster_id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10",
  "split": "acct_42",
  "records": [
    {
      "id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10.1.1842.0",
      "kind": "app",
      "resource_id": "api",
      "labels": {"account": "acct_42", "env": "prod"},
      "machine_labels": {"capacity_type": "spot"},
      "start": 1797760800000,
      "end": 1797760860000,
      "usage": {
        "pod_ms": 180000,
        "cpu_reserved_core_ms": 90000,
        "cpu_used_core_ms": 41250,
        "memory_reserved_mib_ms": 92160000,
        "memory_used_mib_ms": 61440000,
        "ingress_bytes": 1048576,
        "egress_bytes": 52428800
      },
      "held": {"pods": 3, "reserved_cpu": 1.5, "max_cpu": 6.0,
               "reserved_memory": 1610612736, "max_memory": 3221225472}
    }
  ]
}
```

`usage` is what was consumed between `start` and `end`; only non-zero quantities appear. `held` is what the resource holds at `end`, so the receiver can project the next window.

## The receiver (Nabedra's code, outside NCA)

```python
from decimal import Decimal
from nabedra_container_apps import webhook

HOUR = Decimal(3_600_000)
RATES = {                                                     # Nabedra's prices, per unit of the record
    "cpu_reserved_core_ms":   Decimal("0.040") / HOUR,        # $0.040 per core-hour
    "memory_reserved_mib_ms": Decimal("0.005") / HOUR / 1024, # $0.005 per GiB-hour
    "egress_bytes":           Decimal("0.09") / 2**30,        # $0.09 per GiB
}

def handler(event, context):
    batch = webhook.verify_usage(event["body"], event["headers"], secret=SIGNING_KEY)   # -> UsageBatch
    if batch.split is None:                                   # machines, and workloads with no account label
        return {"statusCode": 200}
    with db.transaction() as tx:
        if not tx.insert_new("usage_batches", id=batch.id):   # a retry of a batch already recorded
            return {"statusCode": 200}
        for r in batch.records:
            cost = sum(RATES.get(name, 0) * amount for name, amount in r.usage.items())
            tx.debit(r.labels["account"], cost, record_id=r.id, start=r.start, end=r.end)
        guard(batch.split, tx.balance(batch.split))           # see "Spikes" below
    return {"statusCode": 200}
```

---

## `UsageWebhook`

```python
UsageWebhook(
    *,
    url: str,                        # HTTPS; same target rules as Webhook
    secret: Secret,                  # signing key
    every: Duration = "60s",         # "10s" to "1h"
    split_by: str | None = None,     # a label key: a request never mixes two values of it
)

webhook.verify_usage(body: bytes, headers: Mapping[str, str], *, secret: str, max_skew: Duration = "5m") -> UsageBatch

class UsageBatch:   id: str; cluster_id: str; split: str | None; records: tuple[UsageRecord, ...]
class UsageRecord:  id: str; kind: Literal["app", "job", "volume", "machine"]; resource_id: str
                    labels: Mapping[str, str]; machine_labels: Mapping[str, str]
                    start: datetime; end: datetime; usage: Mapping[str, int]; held: Held | None
```

- One per cluster, deployed in a batch like `MachineScale`.
- Metering for delivery starts at the deploy. No record covers earlier time.
- Without one, the controllers keep no usage rows. `JobRun.usage` is unchanged.
- A new `url` or `secret` applies to undelivered batches too. A new `every` applies from the next window.
- Declaration kind `usage_webhook`. Routes: `GET | DELETE /v3/usage-webhook`, `POST /v3/usage-webhook:test`. `/v3/usage` no longer exists.

## What is measured

| Key in `usage` | Kinds | Source |
|---|---|---|
| `pod_ms` | app, job | Placement to stop, exact |
| `cpu_reserved_core_ms`, `memory_reserved_mib_ms` | app, job | Reservation × time, exact |
| `cpu_used_core_ms`, `cpu_burst_core_ms` | app, job | cgroup CPU counter; burst is use above the reservation |
| `memory_used_mib_ms`, `memory_burst_mib_ms` | app, job | Sampled every 15 s, approximate |
| `disk_mib_ms` | volume | Declared size, or measured bytes when none is declared |
| `cpu_capacity_core_ms`, `memory_capacity_mib_ms` | machine | Allocatable capacity. Idle capacity is the receiver's subtraction |
| `ingress_bytes`, `egress_bytes` (**new**) | app, job | Bytes the pods received from, and sent to, anything that is not a pod: route traffic and the internet |
| `private_bytes` (**new**) | app, job | Bytes sent to other pods, counted at the sender |

- A record is one resource under one set of labels and machine labels. An app on ten machines with the same machine labels is one record. A label change starts a new record, so relabeling never moves past usage.
- Network bytes are counted per pod address by nftables counters in their own table (`nca_meter`): re-rendering the policy table never resets them. They are measured at the pod, so TLS between a client and Caddy is not included.
- Totals are exact. Which window a second lands in is accurate to one `every`.
- GPUs are not schedulable yet. When they are: `gpu_reserved_ms`, with the model as a machine label.

## Delivery

| | |
|---|---|
| Batch | At most 100 records. With `split_by`, one label value per request (`split`; `null` for records without the label). |
| Parallel | Up to 16 requests in flight. No pagination: every request stands alone. |
| Acknowledged | Any `2xx`. |
| Retry | The same bytes and the same `id`, with backoff from 1 s to 5 min. Never dropped. |
| Deduplicate on | `batch.id`: `<cluster_id>.<series>.<seq>`, where `series` grows by one at every restore and `seq` by one per batch. |
| While a batch is undelivered | Its resources get no new record. Their usage keeps adding up and arrives as one wider record (`end - start > every`) after the acknowledgement. |
| Kept in the cluster | Undelivered batches, and one running total per resource, machine and day until delivered. Storage grows with the number of resources, never with time. |
| Order | Records of one resource arrive in order. Batches are independent of each other. |
| Leader change | The new leader resends undelivered batches byte for byte. |
| Failing for 5 minutes | Event `usage.delivery_failing`, then `usage.delivery_recovered`. |
| Node configuration, for tests | `usage_batch_records` (100), `usage_failing_after` (5 min), `usage_parallel` (16). |

```python
cluster.usage.get() -> UsageStatus      # NotFoundError when no UsageWebhook is deployed
cluster.usage.test() -> CheckResult     # one signed batch with no records
cluster.usage.remove() -> None          # discards undelivered batches

class UsageStatus:  url: str; every: str; split_by: str | None
                    undelivered: int                     # batches waiting
                    oldest_undelivered: datetime | None
                    last_error: str | None; version: int | None
```

```sh
nca usage status
nca usage test
```

---

## Spikes: `cluster.quotas`

A shorter `every` shrinks the lag and raises the load in the same proportion. It does not bound the loss: an account can still start a thousand pods one second after a report. No provider solves this by reporting faster (table below). The bound has to be inside the cluster, and it has to be in resources, since the cluster knows no prices.

```python
cluster.quotas.set(
    selector: Mapping[str, str],     # exactly one label pair; value "*" = every value without its own quota
    *,
    cpu: float | None = None,        # cores; None = unlimited
    memory: Size | None = None,
    pods: int | None = None,
) -> Quota
cluster.quotas.get(selector) -> Quota            # the limits in force for that value, and what it holds now
cluster.quotas.list() -> list[Quota]
cluster.quotas.remove(selector) -> None

class Quota:  selector: Mapping[str, str]; cpu: float | None; memory: int | None; pods: int | None; held: Held
```

```python
cluster.quotas.set({"account": "*"}, cpu=2, memory="4Gi", pods=4)          # an account nobody has sized yet
cluster.quotas.set({"account": "acct_42"}, cpu=8, memory="32Gi", pods=50)
```

- Counts every placed pod of the apps and jobs whose labels contain the pair, at its `max_cpu` and `max_memory` (which default to the reservation): the quota is the most the account can consume.
- The scheduler checks it before every placement: scale-ups, the extra pod of a rollout, job runs, wake from zero.
- A pod over the quota stays pending: `account=acct_42 holds 7.5 of its quota of 8 cores; this pod needs 1`.
- Lowering a quota never stops a running pod. Workloads without the label key are not limited.
- A rollout's extra pod counts like any other: an app that holds its whole quota cannot roll out until the quota has room for one more pod.
- A workload with several quota'd labels must fit every one of them.
- Routes: `GET /v3/quotas`, `PUT | GET | DELETE /v3/quotas/{key}/{value}`. `PUT` body: `{"cpu_milli": 8000, "memory_bytes": 34359738368, "pods": 50}`, each optional or `null`. `GET` adds `held`.

```text
most an account can overspend = (cost per second of its full quota, at your prices) × (every + the time your receiver takes to act)

8 cores at $0.04 per core-hour, every 60 s, 5 s to act:    8 × 0.04 / 3600 × 65  = $0.006
no quota, 100 GPUs at $2 per GPU-hour:                   100 × 2    / 3600 × 65  = $3.61, and nothing stops 10,000
```

```python
CORE_HOUR = Decimal("0.040")

def guard(account: str, balance: Decimal) -> None:                # Nabedra's code: after every debit and top-up
    if balance <= 0:
        cluster.quotas.set({"account": account}, pods=0)              # nothing new starts
        for app in cluster.apps.list(labels={"account": account}):    # what runs, stops
            cluster.apps.stop(app.id)
        return
    cores = float(balance / CORE_HOUR)                                # the balance covers one hour at full quota
    cluster.quotas.set({"account": account}, cpu=cores, memory=f"{int(cores * 4)}Gi")
```

```sh
nca quota set account=acct_42 --cpu 8 --memory 32Gi --pods 50
nca quotas
```

The receiver calls back with a key from `tokens.create(scope="billing")`: quotas, `usage.get`, and `apps.list`, `apps.stop`, `apps.start`. Nothing else.

### How others handle it

| Who | What bounds a spike |
|---|---|
| [AWS](https://docs.aws.amazon.com/ec2/latest/instancetypes/ec2-instance-quotas.html) | Quotas: GPU instance families start at 0 vCPUs and grow with usage. [Billing data](https://docs.aws.amazon.com/cost-management/latest/userguide/cdd-field-timing.html) takes up to 24 hours. |
| [RunPod](https://docs.runpod.io/accounts-billing/usage-tiers) | GPU concurrency capped by usage tier. A deploy needs [one hour of credits](https://docs.runpod.io/pods/pricing); pods stop at $0. |
| [Vercel](https://vercel.com/docs/spend-management) | Checks spend every few minutes and says to set the budget below the real maximum. |
| [OpenAI](https://help.openai.com/en/articles/8264778) | "Do not rely on the prepaid balance as an instantaneous spending cutoff": the balance may go negative and is settled later. |
| [Vast.ai](https://docs.vast.ai/instances/billing) | Stops instances at zero; a grace period lets the balance go negative. |
| [Telecom (RFC 8506)](https://www.rfc-editor.org/rfc/rfc8506.html) | The charging server grants a slice of quota, the network consumes it and asks for more. `quotas.set` is that grant, pushed instead of asked for. |

| Who | How usage is reported |
|---|---|
| [Stripe meter events](https://docs.stripe.com/api/billing/meter-event/create) | Sender-chosen `identifier`, unique for at least 24 hours; timestamp at most 35 days old. |
| [AWS Marketplace `BatchMeterUsage`](https://docs.aws.amazon.com/marketplace/latest/APIReference/API_marketplace-metering_BatchMeterUsage.html) | At most 25 records per call; an identical retry is safe; quantities split by tags. |
| [Lago](https://getlago.com/docs/api-reference/events/batch), [OpenMeter](https://openmeter.io/docs/concepts/usage-events) | 100 events per batch; dedup on `transaction_id`, or on `source` + `id`. |

All of them take raw quantities with a sender-chosen id in small batches and price on the receiving side.

---

## Removed

| Removed | Use instead |
|---|---|
| `PriceSheet`, `Price`, `cluster.prices`, `/v3/prices`, `nca prices` | The receiver's own rates |
| `usage.costs`, `CostRow`, `/v3/usage:costs`, `nca costs` | The receiver multiplies |
| `usage.query`, `/v3/usage`, `nca usage` (rows), `usage_retention_days`, the 400 days of rows | The receiver stores what it wants to keep |
| Usage history in `nca cluster backup` | A backup holds only what was not delivered yet |

No state conversion. Start a new cluster.

## Inside the daemon

```sql
-- usage_days stays the accumulator and stops being history. Key and the eight columns unchanged, plus:
ALTER TABLE usage_days ADD ingress_bytes INTEGER NOT NULL DEFAULT 0;   -- written as CREATE TABLE: no migration
ALTER TABLE usage_days ADD egress_bytes  INTEGER NOT NULL DEFAULT 0;
ALTER TABLE usage_days ADD private_bytes INTEGER NOT NULL DEFAULT 0;
ALTER TABLE usage_days ADD sealed TEXT NOT NULL DEFAULT '{}';          -- the part of each column already in a batch

CREATE TABLE usage_webhook (id INTEGER PRIMARY KEY CHECK (id = 1), url TEXT NOT NULL, secret TEXT NOT NULL,
                            every_ms INTEGER NOT NULL, split_by TEXT, since INTEGER NOT NULL);
CREATE TABLE usage_key    (kind TEXT, resource_id TEXT, labels TEXT, machine_labels TEXT,
                           through INTEGER NOT NULL,   -- end of this resource's last record = start of its next
                           busy_seq INTEGER,           -- the undelivered batch that holds it, else NULL
                           PRIMARY KEY (kind, resource_id, labels, machine_labels));
CREATE TABLE usage_outbox (seq INTEGER PRIMARY KEY, split TEXT, body BLOB NOT NULL, sealed_at INTEGER NOT NULL);
CREATE TABLE quota        (label_key TEXT, label_value TEXT, cpu_milli INTEGER, memory_bytes INTEGER, pods INTEGER,
                           PRIMARY KEY (label_key, label_value));
```

```rust
Command::RecordUsage { reports }                  // unchanged path; rows carry the three network columns
Command::SealUsage                                // leader, every `every`, right after RecordUsage
Command::AckUsage { seqs: Vec<u64> }              // deletes the batches, clears busy_seq of their keys
Command::SetQuota { key, value, cpu_milli, memory_bytes, pods }      // and RemoveQuota { key, value }
```

| Step | Rule |
|---|---|
| Machines | Settle and report every `every` (it reaches them in the `usage` section of their view), and on pod stop as today. Cumulative rows with a sequence number, as today. |
| `SealUsage` apply | For every key with `busy_seq IS NULL`: `delta = Σ over its rows (column − sealed)`. All zero: skip. Else one record `{start: through, end: entry time, usage: delta, held: from allocations}`; set `sealed = column`, `through = entry time`, `busy_seq`. Sort by (`split_by` value, kind, resource_id), cut every 100 records and at every new `split_by` value, insert each into `usage_outbox` with the next `seq`. Only the entry's leader-stamped time is used, so every controller builds the same bytes. |
| Delivery | Leader task over `usage_outbox`, 16 workers, reusing `webhooks::sign`, the target policy of `webhooks/target.rs` and the TLS client of `webhooks/mod.rs`. Acknowledged `seq`s go in one `AckUsage` per second. |
| Trim | A `usage_days` row is deleted when everything in it is sealed and acknowledged, and its machine has committed a settle after that day ended or was removed. Not before: a machine that returns re-reports cumulative rows. |
| Restore | A restored cluster discards the usage rows and undelivered batches of the backup and starts a new id series. The cluster that made the backup may have delivered them since, and an id must never be reused for other bytes. |
| Quota | `scheduler/mod.rs`, beside the machine-maximum reason at line 814. `held` comes from allocations, so no usage row is read on the placement path. |

| | Files |
|---|---|
| New | `state/decl_usage_webhook.rs` (as `decl_machine_scale.rs`), `usage/seal.rs`, `usage/deliver.rs`, `state/quota.rs`, `api/v2/quotas.rs`, `machine/netmeter.rs`; SDK `_quotas.py`, `UsageWebhook`, `webhook.verify_usage` |
| Changed | `machine/usage.rs`, `usage/mod.rs` (`UsageTask`), `state/usage.rs` (`record_one`, `trim`), `scheduler/mod.rs`, `auth/mod.rs` (`Role::Billing`), `net/` (the `nca_meter` table), `sdk/.../_usage.py`, `docs/api/v3.md`, `README.md` |
| Deleted | `api/v2/prices.rs`, `state/decl_prices.rs`, `v2/validate/prices.rs`, `v2/decimal.rs`; `GroupKey`, `UsageQuery`, `Prices`, `PriceRule`, `Grouped` in `usage/mod.rs`; `query`, `price`, `group_value`, `price_sheet` in `state/usage.rs`; SDK `_prices.py`, `PriceSheet`, `Price`, `CostRow` |

## Release checks

Six frozen records in [docs/testing/1.2.3](../../docs/testing/1.2.3/daemon/STATUS.md): VUSE-001 (records), VUSE-002 (delivery), VUSE-003 (backlog), VNET-001 (network bytes), VQUO-001 (quotas), VDEL-002 (removed surfaces). [What 1.2.3 does to earlier records](../../docs/testing/1.2.3/README.md) lists the 1.1 and 1.2 records it retires or replaces.

## Decisions taken in this plan

| Question | Decision |
|---|---|
| One big paginated request, or parallel requests? | Parallel requests of at most 100 records. A page depends on the pages before it; a batch does not. |
| One request per account? | Opt-in with `split_by`. Off by default: 100,000 accounts would mean 100,000 requests per window. |
| Deltas or running totals on the wire? | Deltas with an id. The receiver only adds; it keeps no state per resource. |
| What happens when the receiver is down? | Windows widen. Nothing is dropped and nothing piles up per window. |
| Keep `usage.query` as a short history? | No. One way to get usage. |
| One `UsageWebhook` or several? | One. A second consumer reads from the first receiver. |
| Does a quota count reservations or limits? | Limits (`max_cpu`, `max_memory`): it bounds spend, not placement. |
| Does lowering a quota stop pods? | No. Stopping is `apps.stop`, an explicit call. |
| A new token scope? | `billing`, so the receiver does not hold an admin key. |
| Does a rollout's extra pod count against the quota? | Yes. An exemption would let an account hold one pod above its quota for as long as it keeps rolling out. |
| Version | 1.2.3: the last release is 1.2.2. |

## Scope beyond this plan

| Next capability | Decision required before shipping |
|---|---|
| Pull instead of push (`usage.pull()` / `usage.ack()` over the same outbox) | Who acknowledges when both a puller and the webhook exist. |
| Quotas on disk and on GPUs | Disk needs a check at volume provisioning; GPUs need GPU scheduling. |
| Asking the receiver before a deploy (synchronous admission) | Whether a deploy may depend on an outside service being up. |
| A `quota.reached` event | Whether the customer-facing notice belongs to the cluster or to the receiver. |
