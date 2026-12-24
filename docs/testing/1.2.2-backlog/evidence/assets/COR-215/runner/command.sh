# COR-215, from docs/testing/1.2.2-backlog/evidence/COR-215.md
export LIVE_PREFIX=nca-bl-cor215 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/COR-215/run.sh "$RECORD_OUT" 215215
