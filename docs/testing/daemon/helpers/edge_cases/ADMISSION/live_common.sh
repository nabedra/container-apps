#!/usr/bin/env bash
# Common helpers for the bbt-adm live checks. Source after setting nothing else.
export LIVE_PREFIX=bbt-adm LIVE_SUBNET_PREFIX=172.31.243
REPO=$HOME/wt/bbt-admission
OUT=${OUT:-$HOME/wt/bbt-adm-out}
mkdir -p "$OUT"
LOG=$OUT/lib.log
cd "$REPO/scripts/live" || exit 1
# shellcheck disable=SC1091
source ./lib.sh
set +e
set +u

# sock METHOD PATH [BODY]: API call over the local socket of machine ${M:-m1}; prints body then
# a final line "HTTP <code>".
sock() {
	local method=$1 path=$2 body=${3:-}
	if [ -n "$body" ]; then
		mx "${M:-m1}" curl -sS --unix-socket /run/nca/nca.sock -X "$method" \
			-H 'content-type: application/json' -d "$body" \
			-w '\nHTTP %{http_code}\n' "http://localhost$path"
	else
		mx "${M:-m1}" curl -sS --unix-socket /run/nca/nca.sock -X "$method" \
			-w '\nHTTP %{http_code}\n' "http://localhost$path"
	fi
}

# code_of: last "HTTP n" of sock output
code_of() { tail -n 1 | awk '{print $2}'; }

now() { date +%s.%N; }

# load_py: put python:3.11-alpine into the inner Docker of every running machine
load_py() {
	local m
	for m in "$@"; do
		docker save python:3.11-alpine | docker exec -i "$(ctr "$m")" docker load >/dev/null 2>&1
	done
}

# find_ctr APP POD ORD -> "machine container_id"
find_ctr() { pod_containers "$1" "$2" | awk -v i="$1/$2/$3" '$3 == i { print $1, $2; exit }'; }
