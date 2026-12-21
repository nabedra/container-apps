#!/usr/bin/env bash
# usage: cor321-up.sh BINARY   (prepare + enroll + nfs, with the given nca binary)
export LIVE_PREFIX=nca-bl-cor321 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t9
export NCA_BIN=${1:?binary}
cd ~/nca123/t9 || exit 1
uptime
sha256sum "$NCA_BIN"
~/nca123/bin/live prepare >.run/live-prepare.log 2>&1; echo "prepare $?"
~/nca123/bin/live enroll >.run/live-enroll.log 2>&1; echo "enroll $?"
tail -3 .run/live-enroll.log
bash docs/testing/1.2.2-backlog/helpers/COR-089/nfs-up.sh >.run/nfs-up.log 2>&1; echo "nfs-up $?"
tail -3 .run/nfs-up.log
~/nca123/bin/live cli m1 cluster status | head -c 600
uptime
