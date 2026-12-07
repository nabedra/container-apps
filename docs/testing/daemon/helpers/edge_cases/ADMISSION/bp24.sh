source ~/wt/bbt-adm-scripts/live_common.sh
O=$OUT/edge024
cat > /tmp/v50.json <<'J'
{"apps":[{"name":"vpod","volumes":[{"name":"disk","type":"persistent","scope":"pod","size":"50Mi"}],"pods":[{"name":"v","image":"busybox:stable","replicas":0,"mounts":[{"volume":"disk","path":"/data"}]}]}]}
J
mx m1 sh -c 'cat > /tmp/v50.json' < /tmp/v50.json
{ for v in plan apply; do out=$(nca_on m1 blueprint $v /tmp/v50.json 2>&1); echo "blueprint $v exit=$?"; done
  grep -a "does not fit" $OUT/lib.log | tail -2 | cut -c1-250
  echo "size after: $(nca_on m1 volumes get vpod/disk | head -c 400 | tr '\n' ' ')"; } > $O/blueprint-path.txt 2>&1
cat $O/blueprint-path.txt
uptime
