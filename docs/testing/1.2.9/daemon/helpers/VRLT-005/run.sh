#!/usr/bin/env bash
# Offline VRLT-005 observation. No real network resources are accessed.
set -euo pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
candidate=$(cd "$here/../../../../../.." && pwd)
python=${1:?Python environment with existing handler test dependencies}
export PYTHONDONTWRITEBYTECODE=1
export AWS_EC2_METADATA_DISABLED=true
cd "$candidate"
echo "candidate $(git rev-parse HEAD)"
sha256sum aws-handler/nca_aws/{private_network,launch,machines}.py sdk/python/src/nabedra_container_apps/aws.py
"$python" "$here/check.py"
