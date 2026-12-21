#!/usr/bin/env bash
# COR-021. Usage (from the clone root):
#   LIVE_PREFIX=nca-bl-cor021 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=<clone> bash docs/testing/1.2.2-backlog/helpers/COR-021/run.sh product|control OUTDIR
#
#   product: the product binary (~/nca123/rel/nca-dc345086), 20 seeds, then the SDK check, then the SDK control on a mutated copy of the SDK.
#   control: the daemon mutant (~/nca123/bin/mutant helpers/COR-021/page-holds-limit-plus-one.patch ~/nca123/rel/mut-COR-021 dc345086,
#            built beforehand), seeds 1-3 and the SDK check.
# Removes nothing: finish with `~/nca123/bin/live clean`, delete ~/nca123/rel/mut-COR-021 and ~/nca123/live-$LIVE_PREFIX.
set -u
mode=${1:?product|control} out=$(realpath -m "${2:?out dir}")
here=$(cd "$(dirname "$0")" && pwd)
export NCA_BIN=$HOME/nca123/rel/nca-dc345086
[ "$mode" = control ] && export NCA_BIN=$HOME/nca123/rel/mut-COR-021
seeds=1-20; [ "$mode" = control ] && seeds=1-3
work=$HOME/nca123/live-$LIVE_PREFIX/run
mkdir -p "$out"
sha256sum "$NCA_BIN"; uptime
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
rm -rf "$work"; mkdir -p "$work"
python3 -I "$here/fixtures.py" --bin "$NCA_BIN" --work "$work" 2>&1 | sed 's/nca_v1\.[A-Za-z0-9_.=-]*/nca_v1.REDACTED/g' | tee "$out/fixtures.log"
uptime
python3 -I "$here/walk.py" --out "$out" --seeds "$seeds" --threads 3 2>&1 | tee "$out/walk.log"
~/nca123/bin/live client m2 python3 - < "$here/sdkcheck.py" > "$out/sdk.json"
if [ "$mode" = product ]; then
    # control on the SDK: a copy of the SDK whose paging loop stops after the first page, run in the client container
    copy=$work/sdk-mut; mkdir -p "$copy"
    cp -rL "$here/../../../../../sdk/python/src/nabedra_container_apps" "$copy/"
    sed -i 's/^            token = page.get("next_page_token")$/            token = None  # control: the loop stops after the first page/' "$copy/nabedra_container_apps/_transport.py"
    docker cp "$copy" "$LIVE_PREFIX-client:/tmp/sdk-mut"
    NCA_API_KEY=$(~/nca123/bin/live key) docker exec -i -e PYTHONPATH=/tmp/sdk-mut -e "NCA_ENDPOINT=https://$LIVE_SUBNET_PREFIX.12:7400" -e NCA_API_KEY \
        "$LIVE_PREFIX-client" python3 - < "$here/sdkcheck.py" > "$out/sdk-control-mutated-sdk.json"
    docker exec "$LIVE_PREFIX-client" rm -rf /tmp/sdk-mut
fi
gzip -9 -f -k "$out/results.json"
python3 -I "$here/stats.py" "$out" > "$out/stats.txt" 2>&1
uptime
