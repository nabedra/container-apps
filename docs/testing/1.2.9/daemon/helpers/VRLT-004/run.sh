#!/usr/bin/env bash
# VRLT-004 offline evidence. No AWS credentials or resources.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
candidate=$(cd "$here/../../../../../.." && pwd)
baseline=$(realpath "${1:?1.2.8 baseline checkout}")
python=${2:?Python with boto3 and moto}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export PYTHONDONTWRITEBYTECODE=1
export AWS_EC2_METADATA_DISABLED=true
echo "candidate $(git -C "$candidate" rev-parse HEAD)"
echo "baseline $(git -C "$baseline" rev-parse HEAD)"
(cd "$baseline" && "$python" "$here/check.py" legacy --out "$work/legacy.json")
(cd "$candidate" && "$python" "$here/check.py" legacy --compare "$work/legacy.json")
(cd "$candidate" && "$python" "$here/check.py" full)