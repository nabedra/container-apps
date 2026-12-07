export LIVE_PREFIX=bbt-jobs LIVE_SUBNET_PREFIX=172.31.242
P=bbt-jobs; SUB=172.31.242
R=$HOME/wt/bbt-jobs
OUT=$HOME/bbt-out
TOK=$(docker exec $P-m1 nca --json token create --scope admin --ttl 2h < /dev/null | python3 -c 'import sys,json; d=json.load(sys.stdin); print(d.get("token"))' 2>/dev/null)
case "$TOK" in *{*) docker exec $P-m1 nca --json token create --scope admin --ttl 2h < /dev/null | head -c 300; exit 1;; esac
docker exec $P-m1 sqlite3 -readonly /var/lib/nca/local.db "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" > $OUT/ca.pem < /dev/null
grep -q "BEGIN CERT" $OUT/ca.pem || { echo no CA; exit 1; }
export NCA_ENDPOINTS=https://$SUB.11:7400,https://$SUB.12:7400,https://$SUB.13:7400 NCA_TOKEN=$TOK NCA_CA=$OUT/ca.pem NCA_REVIEW_PREFIX=$P
export PYTHONPATH=$R/sdk/python/src
cd $R/docs/testing/sdk/python/helpers/laptop
for c in job-id-wire jobs cron-history; do
  echo "=== $c"
  timeout 600 python3 conformance.py $R/sdk/python $c < /dev/null 2>&1 | tail -n 20
done
