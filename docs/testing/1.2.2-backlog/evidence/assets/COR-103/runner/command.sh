# COR-103, from docs/testing/1.2.2-backlog/evidence/COR-103.md
export LIVE_PREFIX=nca-bl-cor103 LIVE_SUBNET_PREFIX=172.31.238 LIVE_CLONE=t4
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/COR-103/run.sh "$RECORD_OUT"
