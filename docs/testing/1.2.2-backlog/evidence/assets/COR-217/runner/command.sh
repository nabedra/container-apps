# COR-217, from docs/testing/1.2.2-backlog/evidence/COR-217.md
export LIVE_PREFIX=nca-bl-cor217 LIVE_SUBNET_PREFIX=172.31.243 LIVE_CLONE=t9
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/COR-217/run.sh "$RECORD_OUT" 217001
