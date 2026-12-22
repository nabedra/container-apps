#!/usr/bin/env bash
# EDGE-003 on 1.2.5: builds the machines, runs check.py, removes everything.
# Usage: run.sh BINARY OUTDIR      (from the clone; needs the fixture's images and Docker)
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
export FIX_PREFIX=${FIX_PREFIX:-nca-o4} FIX_SUBNET=${FIX_SUBNET:-172.31.165}
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
S=$HERE/../shared
BIN=$(realpath "$1")
mkdir -p "$2"
OUT=$(realpath "$2")
C="bash $S/cluster.sh"

# At most 9 clusters at once on the laptop: wait up to 30 minutes.
for i in $(seq 30); do
    n=$("$HOME/nca127/bin/clusters")
    [ "$n" -ge 9 ] || break
    echo "$n clusters up, waiting"
    sleep 60
done
"$HOME/nca127/bin/quiet" wait
echo "clusters up before mine: $("$HOME/nca127/bin/clusters")"
uptime
trap '$C down || true' EXIT

$C up --binary "$BIN" --controllers 3 --workers 1 -- --name edge003-a
eval "$($C env)"
$C add
$C add
echo "nca setup on m5 (the second cluster)"
$C setup m5 -- --name edge003-b
python3 -I -B "$HERE/deploy_app.py"
$C mx m5 nca cluster backup --out /srv/b.db </dev/null
$C mx m5 nca cluster restore-authority --out /srv/auth </dev/null
tmp=$(mktemp -d)
for f in b.db auth; do docker cp "$FIX_PREFIX-m5:/srv/$f" "$tmp/$f"; done
for m in m1 m6; do for f in b.db auth; do docker cp "$tmp/$f" "$FIX_PREFIX-$m:/srv/$f"; done; done
sha=$(sha256sum "$tmp/auth" | cut -d' ' -f1)
rm -rf "$tmp"
echo "nca setup --restore on m6"
$C setup m6 -- --restore /srv/b.db --restore-authority /srv/auth --restore-authority-sha256 "$sha"
# The restored cluster's app comes up from the restored state.
for i in $(seq 60); do
    n=$($C mx m6 docker ps --format '{{.Names}}' </dev/null | grep -c edge003 || true)
    [ "$n" = 1 ] && break
    sleep 3
done
echo "app containers on m6: $n"
sleep 15

echo "clusters up with mine: $("$HOME/nca127/bin/clusters")"
rc=0
python3 -I -B "$HERE/check.py" "$OUT" || rc=$?
echo "check.py exit $rc"
exit "$rc"
