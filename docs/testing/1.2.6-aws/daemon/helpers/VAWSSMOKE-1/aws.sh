#!/usr/bin/env bash
# The shared fixture tries itself, without the AWS helpers: a controller, the helper's image, one
# worker started by hand with the start script, a webhook and the search for secrets. Not a record.
# minutes: 40
# ubuntu: 24.04
# role: helpers
# workers: 1 m7i.large
set -euo pipefail
python3 -u "$(dirname "$0")/run.py"
