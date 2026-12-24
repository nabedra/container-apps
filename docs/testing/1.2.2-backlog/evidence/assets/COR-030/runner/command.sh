# COR-030, from docs/testing/1.2.2-backlog/evidence/COR-030.md
export LIVE_PREFIX=nca-bl-cor030 LIVE_SUBNET_PREFIX=172.31.236 LIVE_CLONE=t2
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/COR-030/run.sh "$RECORD_OUT"
