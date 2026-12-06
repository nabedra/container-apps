# COR-110 acceptance and cached-route control

Run the integration cases on Linux from the `daemon` directory at the evidence revision.

```bash
cargo test --offline --locked --test webhook_protocol cor110_ -- --nocapture --test-threads=1
```

The 20-seed case uses three loopback Raft voters, two HTTP receivers and a TCP proxy that pauses a request before it reaches its receiver. The signed-edit case holds each HTTP response independently. It checks which signing key authenticates each copy of the same event, compares each held request to its committed claim, and requires old-revision claims and completions to conflict without moving the cursor.

The paired cached-route run uses the baseline source and fixture from `d28b8f0871a6d697f6d5a76d6342ab680e98b75c`. The patch affects only a scratch copy. Each attempt still obtains a new committed grant. The worker sends to the URL saved from its first grant for the subscription, so a successful receipt can advance the active cursor while bypassing the destination requested by the edit.

```bash
root=$(git rev-parse --show-toplevel)
patch="$root/docs/testing/daemon/helpers/correctness/COR-110/cached-worker-url.patch"
scratch=$(mktemp -d)
git archive d28b8f0871a6d697f6d5a76d6342ab680e98b75c | tar -xf - -C "$scratch"
cd "$scratch/daemon"
cargo test --offline --locked --test webhook_protocol cor110_active_route_filter_and_stale_ack -- --exact --nocapture
cd "$scratch"
sed -i 's/\r$//' daemon/src/webhooks/cluster.rs
git apply --unidiff-zero "$patch"
cd daemon
cargo test --offline --locked --test webhook_protocol cor110_active_route_filter_and_stale_ack -- --exact --nocapture
```

The control exits successfully. The mutated run exits with a failed test when R2 receives zero of the 50 expected post-edit events.
