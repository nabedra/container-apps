# Shared settings of the unexercised-changes checks (source it).
export LIVE_PREFIX=nca-bl-chk LIVE_SUBNET_PREFIX=172.31.247 LIVE_CLONE=t5
export NCA_BIN=$HOME/nca123/rel/nca-9aa443fe
UC_REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../../.." && pwd)
UC_OUT=$UC_REPO/docs/testing/1.2.2-backlog/evidence/assets/unexercised-changes-2026-12-20
UC_WORK=$HOME/nca123/live-$LIVE_PREFIX
UC_HOSTNAME=nca-bl-chk-m2.test
mkdir -p "$UC_OUT"
