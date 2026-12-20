#!/usr/bin/env bash
# COR-321 completion: shared part with 3 GiB of incompressible data
export NCA_BIN=$HOME/nca123/rel/nca-468cc045
export LIVE_PREFIX=nca-bl-cor321 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t9
cd ~/nca123/t9 || exit 1
df -h /mnt/c | tail -1
bash docs/testing/1.2.2-backlog/helpers/COR-321/live-up.sh "$NCA_BIN"
echo "--- binary on machines"
for m in m1 m3; do docker exec $LIVE_PREFIX-$m sha256sum /usr/local/bin/nca; done
export COR321_SETTLE_MS=30000 COR321_SHARED_MIB=3072 COR321_SHARED_SRC=/dev/urandom
echo "--- run start"; date -u
bash docs/testing/1.2.2-backlog/helpers/COR-321/run-live.sh complete-3gib --shared
echo "--- run end"; date -u
df -h /mnt/c | tail -1
