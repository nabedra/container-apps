source "$HOME/wt/bbt-adm-scripts/live_common.sh"
O=$OUT/mem; mkdir -p $O
J() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }
TK() { python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('token') or d.get('secret') or d.get('value') or d.get('join_token'))"; }
{
BTOK=$(mx m3 nca --json token create --scope join --ttl 2h --max-uses 5 | TK)
ATOK=$(nca_on m1 token create --scope join --ttl 2h --max-uses 5 | TK)
BID=$(mx m3 nca --json cluster status | J "d['id']"); AID=$(nca_on m1 cluster status | J "d['id']")
echo "cluster A=$AID B=$BID"
snap() { for m in m1 m2 m3; do echo "[$m] $(mx $m sh -c 'sha256sum /etc/nca/config.json; find /var/lib/nca/tls -maxdepth 1 -type f | sort | xargs -r sha256sum' | sha256sum)"; done
 echo "A cluster: $(nca_on m1 cluster status | J "(d['id'],d['revision'],d['voters'])") machines: $(nca_on m1 machines list | J "[i['id'] for i in d['items']]")"
 echo "B cluster: $(mx m3 nca --json cluster status | J "(d['id'],d['revision'],d['voters'])")"
 echo "A tokens: $(nca_on m1 token list | J "sorted((t['id'],t.get('uses_left')) for t in d['items'])")"
 echo "B tokens: $(mx m3 nca --json token list | J "sorted((t['id'],t.get('uses_left')) for t in d['items'])")"
 echo "containers: $(for m in m1 m2; do mx $m docker ps -q | sort | tr '\n' ,; echo; done)"; }
snap > $O/before3.txt; cat $O/before3.txt
echo "--- init on m1 (A voter)"; mx m1 nca --json init --name other2 --advertise 172.31.243.11:7400 2>&1; echo "exit=$?"
echo "--- init on m2 (A member)"; mx m2 nca --json init --name other3 --advertise 172.31.243.12:7400 --pod-cidr 100.80.0.0/12 2>&1; echo "exit=$?"
echo "--- join m2 with fresh A token"; printf '%s' "$ATOK" | mx m2 nca --json join --token-stdin --peer 172.31.243.11:7400 --advertise 172.31.243.12:7400 2>&1; echo "exit=$?"
echo "--- join m2 with B token"; printf '%s' "$BTOK" | mx m2 nca --json join --token-stdin --peer 172.31.243.13:7400 --advertise 172.31.243.12:7400 2>&1; echo "exit=$?"
echo "--- join m1 with B token + --ingress"; printf '%s' "$BTOK" | mx m1 nca --json join --token-stdin --peer 172.31.243.13:7400 --advertise 172.31.243.11:7400 --ingress 2>&1; echo "exit=$?"
echo "--- join m3 (B) with A token"; printf '%s' "$ATOK" | mx m3 nca --json join --token-stdin --peer 172.31.243.11:7400 --advertise 172.31.243.13:7400 2>&1; echo "exit=$?"
echo "--- init on m3 (B)"; mx m3 nca --json init --name again --advertise 172.31.243.13:7400 2>&1; echo "exit=$?"
snap > $O/after3.txt; diff $O/before3.txt $O/after3.txt && echo "STATE IDENTICAL before/after"
} > $O/mem3.out 2>&1
