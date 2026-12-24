#!/usr/bin/env bash
# VTLS-004, driven from the laptop (WSL), which alone holds the Cloudflare token.
#
#   run.sh issue none|staging|production REF OUT   day one: machine, client, DNS records, one deploy
#   run.sh renew OUT                               three to five days later: start the machine, see the renewal
#   run.sh cleanup OUT                             remove the DNS records and the kept machine; safe to repeat
#
# CF_ENV_FILE   the .env file with CLOUDFLARE_API_TOKEN (dns.py reads it; nothing else does)
# CHECK         scripts/aws/check of a tree that may start this record (default: this tree's)
# production needs VTLS004_PRODUCTION=yes: at most 5 certificates, so it runs once. KEEP=yes keeps the
# machine and the record after a rehearsal too.
set -uo pipefail
here=$(cd "$(dirname "$0")" && pwd)
check=${CHECK:-$here/../../../../../../scripts/aws/check}
repo=nabedra/container-apps
export AWS_PROFILE=nca-test AWS_REGION=us-east-1 AWS_PAGER=

die() { echo "run.sh: $*" >&2; exit 1; }
say() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$OUT/laptop.txt"; }
dns() { python3 -I "$here/dns.py" --ids "$OUT/dns.ids" "$@" 2>&1 | tee -a "$OUT/dns.txt"; return "${PIPESTATUS[0]}"; }

client() { # REF, arguments of client.sh: starts it on a runner and sets $run_id
  local ref=$1 since
  shift
  since=$(date -u +%FT%TZ)
  gh workflow run record.yml -R $repo -f record=VTLS-004 -f ref="$ref" \
    -f command="bash docs/testing/1.2.6/daemon/helpers/VTLS-004/client.sh $*" >/dev/null || die "no client run"
  run_id=''
  for ((i = 0; i < 30 && ${#run_id} == 0; i++)); do
    sleep 4
    run_id=$(gh run list -R $repo --workflow record.yml -L 30 --json databaseId,displayTitle,createdAt \
      -q "[.[] | select(.displayTitle == \"record VTLS-004 on $ref\" and .createdAt >= \"$since\")][0].databaseId // empty")
  done
  [ -n "$run_id" ] || die "the client run did not appear"
  say "client: https://github.com/$repo/actions/runs/$run_id"
}
client_polls() { # until the runner runs client.sh
  for ((i = 0; i < 240; i++)); do
    state=$(gh run view "$run_id" -R $repo --json status,jobs \
      -q '.status + " " + ([.jobs[].steps[]? | select(.name == "Run the check") | .status][0] // "")')
    case $state in *" in_progress") return 0 ;; completed*) return 1 ;; esac
    sleep 10
  done
  return 1
}
client_result() {
  for ((i = 0; i < 360; i++)); do
    [ "$(gh run view "$run_id" -R $repo --json status -q .status)" = completed ] && break
    sleep 10
  done
  rm -rf "$OUT/client-$run_id"
  gh run download "$run_id" -R $repo -n record-VTLS-004 -D "$OUT/client-$run_id" >/dev/null 2>&1 || say "no client files"
  find "$OUT/client-$run_id" -name client.txt -exec cat {} + 2>/dev/null >"$OUT/client.txt"
  grep -h . "$OUT/client.txt" | tee -a "$OUT/laptop.txt" >/dev/null
}
field() { sed -n "s/.*$1.* epoch=\([0-9.]*\).*/\1/p" "$2" 2>/dev/null | head -n 1; }

names() { sed -n 's/^\(name\|negative\|reserved\)=//p' "$OUT/state.env" | grep .; }
cleanup() {
  [ -s "$OUT/dns.ids" ] && dns cleanup
  "$check" end VTLS-004 >>"$OUT/check.log" 2>&1 || true # a harness without `end` has kept nothing
  if [ -s "$OUT/dns.ids" ]; then say "FAIL (4) records are left: $(wc -l <"$OUT/dns.ids")"; return 1; fi
  sleep 75 # the records' TTL is 60 s
  local left=0 n
  for n in $(names); do
    dns resolve "$n" | grep -q 'status 3 (no such name)' || left=$((left + 1))
  done
  if [ "$left" = 0 ]; then
    say "PASS (4) every DNS record the check made is removed: $(names | wc -l) names, none resolves"
  else
    say "FAIL (4) $left names still resolve"
  fi
}
row() { jq -r --arg n "$2" ".[] | select(.domain == \$n) | $3" "$1" 2>/dev/null; } # FILE NAME FIELD
when() { date -u -d "@$1" +%FT%TZ; }
# What was ordered at the authority so far: certificates, and orders whose check failed (the table's ledger
# holds the checks of the last hour, and drops the one that succeeded) or that were refused without one.
ordered() {
  local state="$OUT/certificates-state.json" journal="$OUT/aws/VTLS-004/files/out/journal-certificates.log"
  local issued failed refused
  issued=$(jq '[.[] | select(.not_after != null)] | length' "$state" 2>/dev/null)
  failed=$(jq '[.[].checks | length] | add // 0' "$state" 2>/dev/null)
  refused=$(grep -c 'refused an order' "$journal" 2>/dev/null)
  say "ORDERED at $server so far: ${issued:-?} certificates issued, ${failed:-?} checks that failed, ${refused:-?} orders refused (journal)"
  jq -r '.[] | "ORDERED \(.domain): certificate \(.not_after != null), failed checks \(.checks | length), tries \(.tries), state \(.state)"' "$state" 2>/dev/null |
    while read -r line; do say "$line"; done
}

case ${1:-} in
issue)
  [ $# = 4 ] || die "issue none|staging|production REF OUT"
  server=$2 ref=$3
  case $server in none | staging) ;; production) [ "${VTLS004_PRODUCTION:-}" = yes ] || die "production needs VTLS004_PRODUCTION=yes" ;; *) die "which authority?" ;; esac
  : "${CF_ENV_FILE:?}"
  mkdir -p "$4" && OUT=$(cd "$4" && pwd)
  [ ! -e "$OUT/state.env" ] || die "$OUT holds a run already"
  stamp=$(date -u +%m%d%H%M%S)
  name=t4-$stamp.testing.nabedra.com negative=t4n-$stamp.testing.nabedra.com reserved=''
  [ "$server" != staging ] || reserved=t4r-$stamp.testing.nabedra.com # for information, rehearsal only
  printf 'server=%s\nref=%s\nname=%s\nnegative=%s\nreserved=%s\n' "$server" "$ref" "$name" "$negative" "$reserved" >"$OUT/state.env"
  keep=no
  trap '[ "$keep" = yes ] || cleanup' EXIT

  # The client first: its runner builds for a while, and the machine should not be the one that waits.
  client "$ref" "$server" "$name"
  client_polls || die "the client is not polling"
  "$check" run VTLS-004 --ref "$ref" --out "$OUT/aws" >"$OUT/check.log" 2>&1 &
  checking=$!
  bucket=$(aws cloudformation describe-stacks --stack-name nca-test --query "Stacks[0].Outputs[?OutputKey=='Bucket'].OutputValue" --output text)
  run=None
  until [ "$run" != None ] && [ -n "$run" ]; do # the first build of a commit takes a while
    kill -0 $checking 2>/dev/null || { cat "$OUT/check.log"; die "no machine"; }
    sleep 15
    run=$(aws ec2 describe-instances --filters Name=tag:record,Values=VTLS-004 Name=instance-state-name,Values=pending,running \
      --query 'Reservations[].Instances[].Tags[?Key==`run`].Value | [] | [0]' --output text)
  done
  at=s3://$bucket/runs/$run/VTLS-004
  echo "at=$at" >>"$OUT/state.env"
  keep_until=$(aws ec2 describe-instances --filters Name=tag:run,Values="$run" \
    --query 'Reservations[].Instances[].Tags[?Key==`keep-until`].Value | [] | [0]' --output text)
  [[ $keep_until =~ ^[0-9]+$ ]] || keep_until=0
  echo "keep_until=$keep_until" >>"$OUT/state.env"
  say "machine of run $run"
  until address=$(aws s3 cp --quiet "$at/ready" - 2>/dev/null); do
    kill -0 $checking 2>/dev/null || die "the machine ended before it was ready"
    sleep 10
  done
  [ "$(gh run view "$run_id" -R $repo --json status -q .status)" = in_progress ] || die "the client is not polling any more"
  say "machine ready and client polling"
  dns create "$name" "$address" || die "no DNS record"
  dns create "$negative" 8.8.8.8 || die "no DNS record"
  [ -z "$reserved" ] || dns create "$reserved" 192.0.2.1 || die "no DNS record"
  dns wait "$name" "$address" || die "the record is not served"
  dns wait "$negative" 8.8.8.8 || die "the record is not served"
  printf 'SERVER=%s\nNAME=%s\nNEGATIVE=%s\nRESERVED=%s\n' "$server" "$name" "$negative" "$reserved" | aws s3 cp --quiet - "$at/go"
  say "go"
  wait $checking
  machine=$?
  client_result
  files=$OUT/aws/VTLS-004/files/out
  cp "$files/machine.txt" "$OUT/machine.txt" 2>/dev/null || say "no machine result: see check.log"
  cp "$files/certificates-state.json" "$OUT/certificates-state.json" 2>/dev/null
  grep -hE ' (PASS|FAIL|NOT OBSERVED) |for information' "$OUT/machine.txt" | tee -a "$OUT/laptop.txt"

  deployed=$(field 'deploy answered' "$OUT/machine.txt")
  answered=$(sed -n 's/.* 200 tries=[0-9]* at=\([0-9.]*\) .*/\1/p' "$OUT/client.txt" | head -n 1)
  verified=$(grep -c ' 200 tries=.* verify=0 ' "$OUT/client.txt")
  if [ "$server" = none ]; then
    say "NOT OBSERVED (1) dry run: the client got $(grep -c ' 200 tries=' "$OUT/client.txt") answers"
  elif [ -n "$deployed" ] && [ -n "$answered" ] && [ "$verified" -ge 1 ]; then
    after=$(python3 -c "print(round($answered - $deployed, 1))")
    verdict=$(python3 -c "print('PASS' if $after <= 60 else 'FAIL')")
    [ "$server" = production ] || verdict="NOT OBSERVED ($verdict against staging's roots)"
    say "$verdict (1) 200 over HTTPS $after s after the deploy's answer"
  else
    say "FAIL (1) no verified 200 seen by the client, or no deploy: deployed='$deployed' answered='$answered' verify0=$verified"
  fi
  [ "$server" = none ] || ordered
  say "NOT OBSERVED (2) the renewal: run.sh renew $OUT"
  say "machine part exit $machine"
  if [ "$machine" = 0 ] && { [ "$server" = production ] || [ "${KEEP:-}" = yes ]; } && [ "$server" != none ]; then
    keep=yes
    dns delete "$negative"
    [ -z "$reserved" ] || dns delete "$reserved"
    dns update "$name" 192.0.2.1 # the address goes back to AWS with the stop; nobody else must get our name with it
    say "machine kept (stopped) and $name parked on 192.0.2.1"
    renew_at=$(row "$OUT/certificates-state.json" "$name" .renew_at)
    not_after=$(row "$OUT/certificates-state.json" "$name" .not_after)
    if [[ $renew_at =~ ^[0-9]+$ && $not_after =~ ^[0-9]+$ ]] && ((keep_until > 0)); then
      earliest=$((renew_at / 1000 + 600))
      latest=$((not_after / 1000 < keep_until ? not_after / 1000 : keep_until))
      latest=$((latest - 3 * 3600))
      printf 'renew_at=%s\nearliest=%s\nlatest=%s\n' "$((renew_at / 1000))" "$earliest" "$latest" >>"$OUT/state.env"
      say "the product renews at $(when $((renew_at / 1000))), the certificate ends $(when $((not_after / 1000))), the machine is kept until $(when "$keep_until")"
      say "run renew between $(when $earliest) and $(when $latest)"
    else
      say "FAIL no time to renew in the machine's table"
    fi
  fi
  ;;
renew)
  OUT=$(cd "$2" && pwd) && . "$OUT/state.env"
  if [ "$server" = production ]; then
    (($(date +%s) >= ${renew_at:?})) || die "too early: the product renews at $(when "$renew_at")"
    (($(date +%s) <= ${latest:?})) || say "later than planned ($(when "$latest")): going on"
  fi
  old=$(cat "$OUT/aws/VTLS-004/files/out/serial") || die "no first serial"
  client "$ref" "$server" "$name" "$old" # first, so that it can see the change happen
  client_polls || die "the client is not polling"
  woken=$(date -u +%FT%TZ)
  address=$("$check" wake VTLS-004 | tee -a "$OUT/check.log" | tail -n 1)
  [[ $address =~ ^[0-9.]+$ ]] || die "the machine did not start: $address"
  # Whatever happens, the name does not stay on an address that AWS takes back.
  trap 'dns update "$name" 192.0.2.1' EXIT
  say "machine started $woken"
  dns update "$name" "$address" || die "no DNS update"
  dns wait "$name" "$address" || die "the new address is not served"
  client_result
  for ((i = 0; i < 90; i++)); do aws s3 cp --quiet "$at/after-events" "$OUT/after-events.json" 2>/dev/null && break; sleep 20; done
  sleep 10
  aws s3 cp --quiet "$at/after" "$OUT/after.txt" 2>/dev/null || say "no log of the machine after its restart"
  aws s3 cp --quiet "$at/after-state" "$OUT/after-state.json" 2>/dev/null || say "no table of the machine after its restart"
  grep -h ' 200 ' "$OUT/client.txt" | tee -a "$OUT/laptop.txt"
  # The first certificate has this event too: only the one that says `renewed` counts.
  renewed=$(jq --arg n "$name" '[.. | objects | select(.type? == "certificate.issued" and .data.domain == $n and .data.renewed == true)] | length' \
    "$OUT/after-events.json" 2>/dev/null)
  if grep -q ' 200 tries=.* verify=0 ' "$OUT/client.txt" && [ "${renewed:-0}" -ge 1 ]; then
    verdict=PASS
    [ "$server" = production ] || verdict="NOT OBSERVED (PASS against staging, the certificate made due by the rehearsal)"
    say "$verdict (2) serial $old was replaced with no command: $(grep -h ' 200 tries=' "$OUT/client.txt" | head -n 1)"
  else
    say "FAIL (2) first serial $old; events with renewed=true: ${renewed:-none read}; see client.txt and after.txt"
    say "the machine is left: it stops by itself; run.sh renew again, or run.sh cleanup"
    exit 1
  fi
  if [ "$server" = production ]; then # certificates in the public logs, which nobody can leave out
    : >"$OUT/certificates.txt"
    for n in $(names); do
      count=unknown
      for i in 1 2 3 4 5; do
        count=$(curl -fsS -m 90 "https://crt.sh/?q=$n&output=json" | jq '[.[].serial_number] | unique | length') && break
        count=unknown
        sleep 60
      done
      echo "$n $count" >>"$OUT/certificates.txt"
    done
    total=$(awk '{ s += $2 } /unknown/ { u = 1 } END { print u ? "unknown" : s }' "$OUT/certificates.txt")
    failed=$(jq '[.[].checks | length] | add // 0' "$OUT/certificates-state.json")
    say "ORDERED at production in all: certificates in the public logs: $total; checks that failed on day one: $failed"
    if [ "$total" = unknown ]; then say "NOT OBSERVED (3) crt.sh did not answer"
    elif ((total + failed <= 5)); then say "PASS (3) $total certificates of production and $failed orders that failed, at most 5"
    else say "FAIL (3) $total certificates and $failed failed orders of production"; fi
  fi
  trap - EXIT
  cleanup
  ;;
cleanup)
  OUT=$(cd "$2" && pwd)
  cleanup
  ;;
*) die "issue, renew or cleanup" ;;
esac
