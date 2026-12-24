# CON-006, from docs/testing/1.2.2-backlog/evidence/CON-006.md
export LIVE_PREFIX=nca-bl-con006 LIVE_SUBNET_PREFIX=172.31.233 LIVE_CLONE=t2
~/nca123/bin/live prepare && ~/nca123/bin/live enroll
bash docs/testing/1.2.2-backlog/helpers/CON-006/run.sh "$RECORD_OUT"
