# Use cases

These are goals. Add a linked rubric ID when a related check exists.

## Self-hosted operator

I run my own apps on Linux machines I control.

- I start with one machine and add more. The control plane runs on my machines. [COR-007], [COR-010]
- I can deploy an app and wait for it to be ready with `cluster.deploy(app).wait_ready()`. [PYV-005]
- I set pod limits with `Autoscale(min=1, max=10)`. My app scales with demand. [COR-301]
- My idle app can scale to zero. The first request wakes it and gets a response. [VZERO-001], [VZERO-002]
- *Proposed target.* With spare capacity and a cached image, 95% of pods start running within 200 ms of NCA accepting the deployment.
- I point my domain at the cluster once. NCA gets and renews my Let's Encrypt certificate.
- I call `cluster.certificates.add("cert.pem", "key.pem")` once per cluster. Every matching domain uses it. [VCERT-001], [VCERT-002]
- I replace my certificate once. Every ingress machine serves it within 10 seconds. [VCERT-003]
- If an update fails, the last healthy version keeps serving requests. [VNET-003]

## Platform builder

I use NCA to host apps for many customers.

- I can switch between a cluster job and a webhook without changing how machines scale. [VRUN-004]
- I set worker limits once. The cluster adds capacity when needed and releases idle machines within those limits. [VMS-001], [VMS-002]
- I decide which apps can reach each other, even when they share a machine. [VNET-001]
- I can cap CPU, memory and pod count per customer across all their apps. [VQUO-001]
- I get signed usage reports for each customer and can spot duplicates after a retry. [VUSE-001], [VUSE-002]

[COR-007]: docs/testing/daemon/rubrics/correctness.csv
[COR-010]: docs/testing/daemon/rubrics/correctness.csv
[PYV-005]: docs/testing/1.2.0/sdk/python/rubrics/correctness.csv
[COR-301]: docs/testing/daemon/rubrics/correctness.csv
[VZERO-001]: docs/testing/1.2.2/daemon/rubrics/sleep_and_wake.csv
[VZERO-002]: docs/testing/1.2.2/daemon/rubrics/sleep_and_wake.csv
[VCERT-001]: docs/testing/1.2.1/daemon/rubrics/certificates.csv
[VCERT-002]: docs/testing/1.2.1/daemon/rubrics/certificates.csv
[VCERT-003]: docs/testing/1.2.1/daemon/rubrics/certificates.csv
[VNET-003]: docs/testing/1.2.0/daemon/rubrics/networking.csv
[VRUN-004]: docs/testing/1.2.0/daemon/rubrics/jobs.csv
[VMS-001]: docs/testing/1.2.2/daemon/rubrics/machine_scale.csv
[VMS-002]: docs/testing/1.2.2/daemon/rubrics/machine_scale.csv
[VNET-001]: docs/testing/1.2.0/daemon/rubrics/networking.csv
[VQUO-001]: docs/testing/1.2.3/daemon/rubrics/quota.csv
[VUSE-001]: docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv
[VUSE-002]: docs/testing/1.2.3/daemon/rubrics/usage_webhook.csv
