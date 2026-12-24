#!/usr/bin/env bash
# VTLS-004, the client on another network: a GitHub runner (record.yml with this as its command).
#   client.sh production|staging|none NAME [OLD_SERIAL]
# Waits until the zone's own servers give NAME an address (never asking the system's resolver before, which
# would remember "no such name"), then asks https://NAME/ once a second. production trusts only the system's
# roots. With OLD_SERIAL it waits for a certificate with another serial. none is the dry run: the machine
# can't be reached, so no answer is expected.
set -uo pipefail
server=$1 name=$2 old=${3:-}
[[ $name =~ ^[a-z0-9-]+\.testing\.nabedra\.com$ ]] || { echo "not a test name: $name"; exit 1; }
out=${RECORD_OUT:-.}
say() { printf 'RESULT %s epoch=%s %s\n' "$(date -u +%FT%TZ)" "${EPOCHREALTIME/,/.}" "$*" | tee -a "$out/client.txt"; }

servers=$(dig +short NS nabedra.com)
say "waiting for $name at the zone's servers (30 min at most)"
for ((i = 0; i < 900; i++)); do
  given=$(dig +short +norecurse "@${servers%%$'\n'*}" "$name" A | head -n 1)
  [[ $given =~ ^[0-9.]+$ && $given != 192.0.2.* ]] && break
  sleep 2
done
[[ ${given:-} =~ ^[0-9.]+$ && $given != 192.0.2.* ]] || { say "FAIL no address for $name"; exit 1; }
say "the zone gives an address"

curl_roots=() tls_roots=(-CApath /etc/ssl/certs)
case $server in
  production) ;;
  staging) # nobody's system trusts these; the old hierarchy and the new one
    for r in letsencrypt-stg-root-x1 letsencrypt-stg-root-x2 gen-y/root-ye gen-y/root-yr; do
      curl -fsS "https://letsencrypt.org/certs/staging/$r.pem" >>"$RUNNER_TEMP/staging.pem" || say "no staging root $r"
      echo >>"$RUNNER_TEMP/staging.pem"
    done
    curl_roots=(--cacert "$RUNNER_TEMP/staging.pem") tls_roots=(-CAfile "$RUNNER_TEMP/staging.pem" -no-CApath) ;;
  none) curl_roots=(-k) ;;
  *) echo "unknown authority $server"; exit 1 ;;
esac

limit=600
[ "$server" = none ] && limit=90
began=$(date +%s) tries=0 last='' told=''
while (($(date +%s) - began < limit)); do
  tries=$((tries + 1))
  code=$(curl -s -m 4 -o /dev/null -w '%{http_code}' "${curl_roots[@]}" "https://$name/")
  exit_code=$?
  if [ "$code" = 200 ]; then
    at200=${EPOCHREALTIME/,/.}
    cert=$(echo | timeout 8 openssl s_client "${tls_roots[@]}" -verify_hostname "$name" -connect "$name:443" -servername "$name" 2>"$out/s_client.err")
    verify=$(sed -n 's/^ *Verify return code: \([0-9]*\).*/\1/p' <<<"$cert" | tail -n 1)
    said=$(openssl x509 -noout -serial -issuer -startdate -enddate <<<"$cert" 2>/dev/null | tr '\n' ' ')
    # A second connection reads the certificate. When that one fails, the next second asks again.
    if [[ $said == serial=* ]] && { [ -z "$old" ] || [[ $said != "serial=$old "* ]]; }; then
      say "200 tries=$tries at=$at200 verify=$verify roots=$server $said"
      [ "$server" = none ] || [ "$verify" = 0 ]
      exit $?
    fi
    if [ -n "$old" ] && [ -z "$told" ] && [[ $said == "serial=$old "* ]]; then
      told=yes
      say "200 with the certificate of before, tries=$tries verify=$verify"
    fi
  fi
  [ "$code/$exit_code" = "$last" ] || say "try $tries: http=$code curl=$exit_code"
  last="$code/$exit_code"
  sleep 1
done
say "no ${old:+new }certificate and 200 after $tries tries in $limit s"
[ "$server" = none ]
