#!/usr/bin/env bash
# token_workloads.py once with the SDK of this clone and once with the SDK of the first parent of the merge of
# fix/log-follow-speed (#387), exported with git archive into a temporary directory (never checked out).
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$HERE/env.sh"
S=$LIVE_SUBNET_PREFIX
OUT=$UC_OUT/token-workloads
mkdir -p "$OUT"
cd "$UC_REPO"
MERGE=$(git log --first-parent origin/backlog/1.2.2 --format='%h %s' | grep 'fix/log-follow-speed' | cut -d' ' -f1)
PARENT=$(git rev-parse "$MERGE^1")
TMP=$(mktemp -d /tmp/nca-bl-chk-old.XXXXXX)
git archive "$PARENT" sdk/python | tar -x -C "$TMP"
export NCA_ENDPOINT=https://$S.12:7400 NCA_API_KEY=$(cat "$UC_WORK/api_key") NCA_FIXTURE_IMAGE=$S.29:5000/live/busybox:stable PYTHONDONTWRITEBYTECODE=1
{
    echo "merge of #387: $MERGE; first parent $PARENT; SDK tree $(git rev-parse "$PARENT:sdk/python/src" | cut -c1-12), merged SDK tree $(git rev-parse HEAD:sdk/python/src | cut -c1-12)"
    echo "== SDK of this clone"
    PYTHONPATH="$UC_REPO/sdk/python/src" python3 -B "$HERE/token_workloads.py" 2>&1
    echo "== SDK before #387"
    PYTHONPATH="$TMP/sdk/python/src" python3 -B "$HERE/token_workloads.py" 2>&1
} | python3 "$UC_REPO/docs/testing/1.2.2-backlog/helpers/PYCMP-005/redact.py" | sed "s#$TMP#<tmp>#; s#$UC_REPO#<clone>#" | tee "$OUT/run.log"
rm -rf "$TMP"
