# COR-203, from docs/testing/1.2.2-backlog/evidence/COR-203.md
export LIVE_PREFIX=nca-bl-cor203 LIVE_SUBNET_PREFIX=172.31.241 LIVE_CLONE=t8
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/COR-203/run.sh "$RECORD_OUT"
