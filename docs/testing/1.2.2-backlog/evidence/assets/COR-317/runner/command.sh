# COR-317, from docs/testing/1.2.2-backlog/evidence/COR-317.md
export LIVE_PREFIX=nca-bl-cor317 LIVE_SUBNET_PREFIX=172.31.239 LIVE_CLONE=t11
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
NCA_FULL=1 bash docs/testing/1.2.2-backlog/helpers/COR-317/run.sh "$RECORD_OUT"
