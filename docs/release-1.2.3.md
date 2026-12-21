# 1.2.3: the cluster meters, the receiver prices

1.2.3 builds on [1.2.2](release-1.2.2.md) and keeps admin API v3, with incompatible changes: prices, costs and usage queries are gone from the cluster. The cluster posts usage to a webhook you run, bounds accounts with label quotas, and meters network bytes per pod. It reads no state written by an earlier version: [start a new cluster](#what-an-operator-does).

```python
from nabedra_container_apps import App, Cluster, Secret, UsageWebhook

with Cluster.from_env() as cluster:
    cluster.secrets.set("usage-signing-key", signing_key)
    cluster.deploy(
        UsageWebhook(url="https://billing.example.com/nca/usage", secret=Secret("usage-signing-key"),
                     every="60s", split_by="account"),
        App("api", image="ghcr.io/acme/api:2", scale=3, reserved_cpu=0.5, max_cpu=2,
            reserved_memory="512Mi", max_memory="1Gi", labels={"account": "acct_42", "env": "prod"}),
    )
    cluster.quotas.set({"account": "acct_42"}, cpu=8, memory="32Gi", pods=50)
```

Every 60 seconds the receiver at `billing.example.com` gets signed batches of usage records, at most one account per batch. It multiplies them by its own prices. The scheduler places no pod that would take `acct_42` over 8 cores, 32 GiB or 50 pods.

## What is new

### `UsageWebhook`

One per cluster, deployed in a batch like `MachineScale`.

- **What arrives.** Every `every` (`"10s"` to `"1h"`, default `"60s"`) a `POST` to `url` with a JSON batch: an `id`, the `cluster_id`, the `split` value and at most 100 records. A record is one app, job, volume or machine under one set of labels and machine labels, with `start`, `end`, the non-zero quantities used in between and what it `held` at `end`. Every record carries all the workload's `labels`.
- **Signature.** `X-NCA-Signature: t=<unix ms>,v1=<hex HMAC-SHA256>`, the scheme a `Webhook` delivery uses. `webhook.verify_usage(body, headers, secret=...)` checks it and returns a `UsageBatch`.
- **Retries.** Any `2xx` acknowledges a batch. Anything else is retried with the same bytes and the same `id`, from 1 second up to every 5 minutes, without end. A new leader sends the undelivered batches again. The receiver deduplicates on the batch `id`.
- **Nothing kept.** A batch is forgotten once acknowledged. While one is undelivered, the usage of its resources adds up and arrives as one wider record afterwards. The cluster holds the undelivered batches and one running total per resource, never a history.
- **`split_by`.** With a label key, no batch mixes two values of that label, and `split` names the value.
- **Status.** `cluster.usage.get()` and `nca usage status` return the declaration, `undelivered`, `oldest_undelivered` and `last_error`. `cluster.usage.test()` and `nca usage test` send one signed batch with no records. `cluster.usage.remove()` removes the declaration and discards what was not delivered.
- **Events.** `usage.delivery_failing` when no batch has been acknowledged for 5 minutes while attempts fail, and `usage.delivery_recovered` at the next acknowledgement.
- Metering for delivery starts at the deploy. Without a `UsageWebhook` the cluster keeps no usage rows. The `usage` of a job run is unchanged.

A complete receiver, an AWS Lambda function that verifies, deduplicates and prices, is in the [README](../README.md#usage-prices-and-quotas). See [admin API v3](api/v3.md#usage-webhook) for the body, every field and the retry rules.

### Network bytes per pod

Records of apps and jobs gain three keys:

| Key | What it counts |
|---|---|
| `ingress_bytes` | Bytes the pods received from anything that is not a pod: route traffic, the internet, DNS answers, health checks. |
| `egress_bytes` | Bytes the pods sent to anything that is not a pod. |
| `private_bytes` | Bytes the pods sent to other pods, counted at the sender only. |

They are counted by nftables counters per pod address, in the table `inet nca_meter`, at the pod's machine. Route traffic is counted between the ingress proxy and the pod. Dropped packets are not counted. A daemon restart does not reset the counters.

### Label quotas

```python
cluster.quotas.set({"account": "*"}, cpu=2, memory="4Gi", pods=4)        # every account without its own
cluster.quotas.set({"account": "acct_42"}, cpu=8, memory="32Gi", pods=50)
```

```sh
nca quota set account=acct_42 --cpu 8 --memory 32Gi --pods 50
nca quota get account=acct_42
nca quotas
```

- A quota names one label pair. The value `*` applies to every value of the key without a quota of its own.
- It counts every placed pod of the apps and jobs whose labels hold the pair, at its `max_cpu` and `max_memory`.
- The scheduler checks it before every placement, the extra pod of a rollout included. A pod over the quota stays pending, and its reason names the pair and the word `quota`.
- Lowering a quota does not stop a running pod. Workloads without the label key are not limited.
- Between two reports, the most an account can run up is the cost per second of its full quota × (`every` + the time the receiver takes to act).

### Token scope `billing`

`cluster.tokens.create(scope="billing")` and `nca token create --scope billing` issue a key for the receiver. It may call the quota routes, `GET /v3/usage-webhook`, list apps, and stop and start them. Every other route answers `403`.

## Removed

These are gone. Nothing replaces them inside the cluster.

| Removed | Use instead |
|---|---|
| `PriceSheet`, `Price`, `cluster.prices`, the `prices` declaration kind, `/v3/prices`, `nca prices` | The receiver's own prices |
| `usage.costs`, `CostRow`, `/v3/usage:costs`, `nca costs` | The receiver multiplies usage by its prices |
| `usage.query`, `/v3/usage`, the row listing of `nca usage`, `usage_retention_days`, the 400 days of usage rows on every controller | The receiver keeps what it wants to keep |
| Usage history in `nca cluster backup` | A restored cluster discards the usage it held and meters again from the restore |

## Limits

- This page says what the network byte keys count, not how closely they match other counters of the same traffic.
- Quotas cover CPU, memory and pods. There is no quota on disk or network bytes, and no event when a quota is reached.
- The cluster pushes; there is no way to pull usage, and no second receiver. A second consumer reads from the first.
- Which window a moment of use lands in is accurate to one `every`. A receiver that is down for a while gets wider records afterwards, not one per window.
- The [release review](testing/1.2.3/daemon/STATUS.md) tracks the six release checks and their results.

## What an operator does

1.2.3 reads no state written by an earlier version, and there is no upgrade path.

1. Remove the old cluster: `sudo nca uninstall --purge` on every machine.
2. Install 1.2.3 on every machine, and the 1.2.3 CLI and Python package on your computers.
3. Create a new cluster with `nca init`, join the machines, set the secrets again and deploy your declarations. Leave out any price sheet: the kind `prices` is refused.
4. To report usage, set the signing secret and deploy a `UsageWebhook`. Check the receiver with `nca usage test`.
5. Set quotas for the labels that identify your accounts, and give the receiver a key with `nca token create --scope billing`.
