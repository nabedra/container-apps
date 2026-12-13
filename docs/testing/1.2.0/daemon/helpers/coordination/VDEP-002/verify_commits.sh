#!/usr/bin/env bash
# Count durable batch deployments by receipt revision from a completed batch.py run.
set -euo pipefail

TEST_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
source "$TEST_DIR/../../shared/live.sh"
TRACE=${1:?pass the batch.py JSONL output}

for machine in m1 m2 m4; do
    mx "$machine" sqlite3 -readonly -json /var/lib/nca/state.db \
        'SELECT seq, revision, resource_id FROM deployment WHERE kind = "batch" ORDER BY seq' |
        python3 -c '
import json
import sys

rows = json.load(sys.stdin)
with open(sys.argv[1]) as stream:
    events = list(map(json.loads, stream))
orders = [event for event in events if event["check"] == "order"]
assert len(orders) == 24
atomic = [event for event in events if event["check"] == "atomic read"]
assert len(atomic) == 20
assert len([event for event in events if event["check"] == "split control"]) == 1
receipts = {event["deployment"]: event["after"] for event in orders}
for event in events:
    receipts.update(event.get("deployments", {}))
assert len(receipts) == 46
for deployment_id, revision in receipts.items():
    matched = [row for row in rows if row["revision"] == revision]
    assert len(matched) == 1, (deployment_id, revision, matched)
    assert f"d-{matched[0]['"'"'seq'"'"']}" == deployment_id, (deployment_id, revision, matched)
print(f"{sys.argv[2]}: exactly one matching deployment row for each of {len(receipts)} revisions")
' "$TRACE" "$machine"
done
