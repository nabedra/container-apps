#!/usr/bin/env bash
# minutes: 20
# role: helpers
# workers: 1 t3.small
# judged: no
set -euo pipefail
here=$(dirname "$0")
if ! python3 -c 'import botocore.session' >/dev/null 2>&1; then
    sudo -n apt-get install -y -q python3-botocore >/dev/null 2>&1 || { echo 'botocore installation unavailable'; exit 1; }
fi
export PYTHONDONTWRITEBYTECODE=1
export AWS_REGION=us-east-1
python3 "$here/preflight.py" | tee "$RECORD_OUT/round2-preflight.jsonl"
sha256sum aws-handler/nca_aws/private_network.py > "$RECORD_OUT/round2-source.sha256"
