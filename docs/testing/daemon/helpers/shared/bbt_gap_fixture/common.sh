source "$HOME/wt/bbt-gap-live/.agent/env.sh"
HERE=$REPO/scripts/live; ROOT=$REPO; WORK=$REPO/.agent/live-work; mkdir -p $WORK; LOG=${LOG:-$WORK/live.log}
source $HERE/lib.sh
set +e +u
SUB=$LIVE_SUBNET_PREFIX
J() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }
TK() { python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('token') or d.get('secret') or d.get('value') or d.get('join_token'))"; }
sock() { local method=$1 path=$2 body=${3:-}
  if [ -n "$body" ]; then mx "${M:-m1}" curl -sS --unix-socket /run/nca/nca.sock -X "$method" -H 'content-type: application/json' -d "$body" -w '\nHTTP %{http_code}\n' "http://localhost$path"
  else mx "${M:-m1}" curl -sS --unix-socket /run/nca/nca.sock -X "$method" -w '\nHTTP %{http_code}\n' "http://localhost$path"; fi; }
now() { date +%s.%N; }
# creds for host-side SDK against cluster of machine $1 (default m1)
creds() { local m=${1:-m1}; local mm=${2:-m1}
  export NCA_TOKEN=$(mx $m nca --json token create --scope admin --ttl 3h </dev/null | TK)
  mx $m sqlite3 -readonly /var/lib/nca/local.db "SELECT CAST(value AS TEXT) FROM identity WHERE key = 'ca.pem'" > $OUT/ca-$m.pem </dev/null
  export NCA_CA=$OUT/ca-$m.pem; }
