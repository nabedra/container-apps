source "$HOME/wt/bbt-adm-scripts/live_common.sh"
O=$OUT/misc; mkdir -p $O
{
echo "=== EDGE-016 live CLI"
printf 'topsecret-value' | nca_on m1 secret set livesec
cat > /tmp/sec.json <<'J'
{"apps":[{"name":"sec","secrets":{"LIVE_SECRET":"livesec"},"pods":[{"name":"p","image":"busybox:stable","replicas":1,"command":["sh","-c","trap 'exit 0' TERM; while true; do sleep 1; done"]}]}]}
J
mx m1 sh -c 'cat > /tmp/sec.json' < /tmp/sec.json
nca_on m1 blueprint apply /tmp/sec.json >/dev/null 2>&1
wait_until 120 "sec/p" pod_count_is sec p 1
read -r SM SC < <(find_ctr sec p 0)
echo "container before: $SC value: $(mx $SM docker exec $SC printenv LIVE_SECRET)"
nca_on m1 secret delete livesec; echo "secret delete exit=$?"
nca_on m1 pod restart sec/p >/dev/null 2>&1; sleep 15
read -r SM SC2 < <(find_ctr sec p 0)
echo "container after restart: $SC2 value: $(mx $SM docker exec $SC2 printenv LIVE_SECRET)"
nca_on m1 secret list | head -c 300; echo
echo "=== CLI refusals (plan and apply exit codes + message)"
w() { mx m1 sh -c "cat > /tmp/$1.json"; }
echo '{"apps":[{"name":"a","pods":[{"name":"p","image":"busybox:stable","replicas":0,"bogus":1}]}]}' | w c1
echo '{"apps":[{"name":"a","crons":[{"name":"c","schedule":"0 0 30 2 *","job":"j"}],"jobs":[{"name":"j","image":"busybox:stable","timeout":"-5s"}]}]}' | w c2
echo '{"apps":[{"name":"a","pods":[{"name":"p","image":"busybox:stable","replicas":0,"depends_on":["p"]}]}]}' | w c3
echo '{"apps":[{"name":"a","pods":[{"name":"p","image":"busybox:stable","replicas":0,"ports":[80,80]}]}]}' | w c4
for c in c1 c2 c3 c4; do
  for v in plan apply; do
    out=$(nca_on m1 blueprint $v /tmp/$c.json 2>&1); echo "$c $v exit=$? :: $(echo $out | head -c 230)"
  done
done
echo "=== non-finite cpu over the socket"
for raw in '1e999' 'NaN' '-1e999'; do
  echo "cpu=$raw: $(sock POST /v1/blueprint/plan "{\"apps\":[{\"name\":\"a\",\"pods\":[{\"name\":\"p\",\"image\":\"x\",\"replicas\":0,\"resources\":{\"cpu\":$raw}}]}]}" | tr '\n' ' ' | head -c 250)"
done
} > $O/misc.out 2>&1
