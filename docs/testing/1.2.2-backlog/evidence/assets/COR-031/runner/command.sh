# COR-031, from docs/testing/1.2.2-backlog/evidence/COR-031.md
export LIVE_PREFIX=nca-bl-cor031 LIVE_SUBNET_PREFIX=172.31.233 LIVE_CLONE=t2
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/COR-031/run.sh "$RECORD_OUT"
