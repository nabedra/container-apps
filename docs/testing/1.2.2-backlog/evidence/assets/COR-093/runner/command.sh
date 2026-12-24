# COR-093, from docs/testing/1.2.2-backlog/evidence/COR-093.md
export LIVE_PREFIX=nca-bl-cor093 LIVE_SUBNET_PREFIX=172.31.252 LIVE_CLONE=t3
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/COR-093/run.sh "$RECORD_OUT"
