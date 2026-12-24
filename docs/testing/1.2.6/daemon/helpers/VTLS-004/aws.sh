#!/usr/bin/env bash
# minutes: 60
# public: yes
# keep: 6
#
# VTLS-004, the part on the AWS machine. run.sh (on the laptop) makes the DNS records and drives this through
# two objects in the run's folder of the bucket: this script writes `ready` (its public address) and reads
# `go` (the authority and the two names). Then: `nca setup`, one deploy, and what the machine itself sees.
# With a harness that knows `keep`, the machine of a good run is left stopped; at its next start it renews
# with no command from anybody, and vtls004-after writes what it saw to `after`.
#
# Exit 0: the certificate was issued and is a short-lived one of Let's Encrypt, so there is a renewal to wait
# for and the machine is worth keeping. The control's two sentences are judged by run.sh from the lines here: a
# failed one must not end the machine, or the renewal could only be seen with certificates ordered anew.
# SERVER=none is a dry run without an authority.
set -euo pipefail
out=${RECORD_OUT:?}
# The control: a public address that is plainly not this cluster's (a public resolver). A reserved one is
# refused by Let's Encrypt as a DNS error, before the product looks at where the name leads.
NEGATIVE_ADDRESS=8.8.8.8

# The time from bash itself: `date +%3N` drops leading zeros on Ubuntu 26.04.
say() {
  local now=${EPOCHREALTIME/,/.}
  local part=${now#*.}
  printf '%s.%sZ %s\n' "$(TZ=UTC printf '%(%Y-%m-%dT%H:%M:%S)T' "${now%.*}")" "${part:0:3}" "$*" | tee -a "$out/machine.txt"
}
epoch() { printf '%s' "${EPOCHREALTIME/,/.}"; }
imds() {
  local key
  key=$(curl -fsS -m 5 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 600' http://169.254.169.254/latest/api/token)
  curl -fsS -m 5 -H "X-aws-ec2-metadata-token: $key" "http://169.254.169.254/latest/$1"
}
at=$(imds user-data | sed -n "s/^export AT='\{0,1\}\([^']*\)'\{0,1\}$/\1/p")
address=$(imds meta-data/public-ipv4)

# Logs keep private addresses, the documentation range and this machine's own; a visitor's is nobody's business.
cat >/tmp/vtls004-redact.py <<'PY'
import ipaddress, re, sys
own = sys.argv[1]
def hide(m):
    try:
        ip = ipaddress.ip_address(m.group(0))
    except ValueError:
        return m.group(0)
    return m.group(0) if m.group(0) == own or ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10") else "[ip]"
for line in sys.stdin:
    line = re.sub(r"nca_[A-Za-z0-9_.-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----", "[redacted]", line)
    line = re.sub(r"(api key +).*", r"\1[redacted]", line)
    sys.stdout.write(re.sub(r"\b(\d{1,3}\.){3}\d{1,3}\b", hide, line))
    sys.stdout.flush()
PY
sudo install -m 755 /tmp/vtls004-redact.py /usr/local/bin/vtls004-redact.py
redact() { python3 -I /usr/local/bin/vtls004-redact.py "$address"; }

printf '%s\n' "$address" | aws s3 cp --quiet - "$at/ready"
say "waiting for the laptop (30 min at most)"
for ((i = 0; i < 360; i++)); do
  go=$(aws s3 cp --quiet "$at/go" - 2>/dev/null) && break
  sleep 5
done
server=$(sed -n 's/^SERVER=\(production\|staging\|none\)$/\1/p' <<<"${go:-}")
name=$(sed -n 's/^NAME=\([a-z0-9-]*\.testing\.nabedra\.com\)$/\1/p' <<<"${go:-}")
negative=$(sed -n 's/^NEGATIVE=\([a-z0-9-]*\.testing\.nabedra\.com\)$/\1/p' <<<"${go:-}")
# Rehearsal only: a third name at a reserved address, to see what is said about it. It decides nothing.
reserved=$(sed -n 's/^RESERVED=\([a-z0-9-]*\.testing\.nabedra\.com\)$/\1/p' <<<"${go:-}")
[ "$server" != production ] || reserved=''
[ -n "$server" ] && [ -n "$name" ] && [ -n "$negative" ] || { say "FAIL setup: no go from the laptop"; exit 1; }

# The only settings: which authority, and which of its profiles. Production's address is the built-in one.
case $server in
  production) config='{"acme_profile": "shortlived"}' ;;
  staging) config='{"acme_directory": "https://acme-staging-v02.api.letsencrypt.org/directory", "acme_profile": "shortlived"}' ;;
  none) config='' ;;
esac
if [ -n "$config" ]; then
  sudo install -d -m 700 /etc/nca
  printf '%s\n' "$config" | sudo install -m 600 /dev/stdin /etc/nca/config.json
fi
sudo install -m 755 "${NCA_BIN:?}" /usr/local/bin/nca
say "nca $(nca version | tr '\n' ' ')authority=$server name=$name negative=$negative"
sudo nca setup --name vtls004 2>&1 | redact
for ((i = 0; i < 60; i++)); do sudo nca status >/dev/null 2>&1 && break; sleep 2; done

# One deploy, with nothing but the routes. The dry run asks for internal certificates: no authority is called.
python3 -I - "$server" "$name" "$negative" $reserved >"$out/deploy.json" <<'PY'
import json, sys
server, names = sys.argv[1], sys.argv[2:]
route = lambda n: {"domain": n, "https": "internal"} if server == "none" else n
apps = [{"kind": "app", "spec": {"id": i, "image": "nginx:alpine", "port": 80, "routes": [route(n)]}}
        for i, n in zip(("web", "elsewhere", "reserved"), names)]
print(json.dumps({"resources": apps}))
PY
say "deploy begins epoch=$(epoch)"
sudo nca deploy -f "$out/deploy.json" 2>&1 | redact | tee -a "$out/machine.txt"
say "deploy answered epoch=$(epoch)"

# The certificate this machine serves for a name: "serial=.. issuer=.. notBefore=.. notAfter=..", or nothing.
served() {
  local said
  said=$(echo | timeout 8 openssl s_client -connect 127.0.0.1:443 -servername "$1" 2>/dev/null |
    openssl x509 -noout -serial -issuer -startdate -enddate -checkhost "$1" 2>/dev/null)
  [[ $said == *"does match"* ]] && grep -v '^Hostname ' <<<"$said" | tr '\n' ' '
}
seen='' code=000 reason=''
began=$(date +%s)
while (($(date +%s) - began < 120)); do
  if [ -z "$seen" ]; then
    seen=$(served "$name" || true)
    [[ $seen == serial=* ]] && say "certificate served epoch=$(epoch) $seen" || seen=''
  fi
  [ -z "$seen" ] || code=$(curl -sk -m 5 -o /dev/null -w '%{http_code}' --resolve "$name:443:127.0.0.1" "https://$name/" || true)
  reason=$(sudo nca --json app status elsewhere 2>/dev/null | jq -r '[.certificates[]? | .reason // empty] | join("; ")' 2>/dev/null || true)
  [ -n "$seen" ] && [ "$code" = 200 ] && { [ -n "$reason" ] || { [ "$server" = none ] && (($(date +%s) - began > 20)); }; } && break
  sleep 2
done

sudo nca --json app status web 2>&1 | redact >"$out/status-web.json"
sudo nca --json app status elsewhere 2>&1 | redact >"$out/status-elsewhere.json"
sudo nca --json cert list 2>&1 | redact >"$out/cert-list.json"
other=$(served "$negative" || true)
if [ -n "$reserved" ]; then
  say "for information, the reserved address: reason='$(sudo nca --json app status reserved 2>/dev/null | jq -r '[.certificates[]? | .reason // empty] | join("; ")')'"
fi

# The product's own table: the only record of checks that failed, which are orders at the authority too, and of
# the time it chose to renew. No key or order address is read.
sudo install -m 755 /dev/stdin /usr/local/bin/vtls004-state <<'PY'
#!/usr/bin/env python3
import json, sqlite3
db = sqlite3.connect("file:/var/lib/nca/state.db?mode=ro", uri=True, timeout=30)
cols = ("domain,state,cause,reason,directory,not_before,not_after,renew_at,window_start,window_end,"
        "next_try,tries,port,checks,issued_at")
rows = [dict(zip(cols.split(","), r)) for r in db.execute(f"SELECT {cols} FROM automatic_certificate")]
for row in rows:
    row["checks"] = json.loads(row["checks"] or "[]")
print(json.dumps(rows, indent=1))
PY
sudo vtls004-state 2>&1 | redact >"$out/certificates-state.json"

set +e # from here every sentence is looked at, whatever the one before it said
failed=0
check() { # sentence, "true"/"false" as a command's status, what was seen
  if [ "$server" = none ]; then say "NOT OBSERVED $1 (dry run, here it would be $([ "$2" = 0 ] && echo PASS || echo FAIL)): $3"; elif [ "$2" = 0 ]; then say "PASS $1: $3"; else say "FAIL $1: $3"; [[ $1 == control* ]] || failed=1; fi
}
[ "$code" = 200 ]; check "served-on-the-machine" $? "https answers $code; $seen"
hours=-1
if [ -n "$seen" ]; then
  from=$(sed -n 's/.*notBefore=\(.* GMT\) notAfter.*/\1/p' <<<"$seen")
  till=$(sed -n 's/.*notAfter=\(.* GMT\).*/\1/p' <<<"$seen")
  hours=$((($(date -d "$till" +%s) - $(date -d "$from" +%s)) / 3600))
fi
((hours >= 100 && hours <= 168)); check "(2) short-lived profile" $? "the certificate lasts $hours h (shortlived: 160 h)"
[[ $seen == *"Let's Encrypt"* ]]; check "issued-by-lets-encrypt" $? "${seen#*issuer=}"
[[ $other != serial=* ]]; check "control: no certificate for the other name" $? "${other:-no certificate for $negative is served}"
[[ $reason == *"$negative"* && $reason == *"points at"*"$NEGATIVE_ADDRESS"* ]]
check "control: the status says where it points" $? "reason='${reason}'"

# Its failed checks would go on at the authority, so the app goes as soon as its status was read.
sudo nca app remove elsewhere 2>&1 | redact | tee -a "$out/machine.txt" || true
[ -z "$reserved" ] || sudo nca app remove reserved 2>&1 | redact | tee -a "$out/machine.txt" || true
sudo nca events 2>&1 | redact >"$out/events.txt" || true
sudo journalctl -u nca -u 'nca-ingress*' --no-pager -o short-iso-precise 2>/dev/null |
  grep -iE 'acme|certificate|challenge|order' | redact >"$out/journal-certificates.log" || true
[ -z "$seen" ] || sed -n 's/^serial=\([0-9A-F]*\).*/\1/p' <<<"$seen" >"$out/serial"

# For the renewal, days later, after a stop and a start.
set -e
if [ "$server" != none ] && [ -s "$out/serial" ]; then
  # A server keeps its address; this one gets a new one at each start. The daemon waits until the name points
  # here again, so that its first renewal is not checked at an address that is no longer ours.
  sudo install -m 755 /dev/stdin /usr/local/bin/vtls004-address <<'SH'
#!/usr/bin/env bash
key=$(curl -fsS -m 5 -X PUT -H 'X-aws-ec2-metadata-token-ttl-seconds: 1200' http://169.254.169.254/latest/api/token)
mine=$(curl -fsS -m 5 -H "X-aws-ec2-metadata-token: $key" http://169.254.169.254/latest/meta-data/public-ipv4)
for ((i = 0; i < 180; i++)); do
  given=$(curl -fsS -m 5 -H 'accept: application/dns-json' "https://1.1.1.1/dns-query?name=$1&type=A" | jq -r '.Answer[]?.data')
  [ "$given" = "$mine" ] && exit 0
  sleep 5
done
exit 0
SH
  sudo install -m 755 /dev/stdin /usr/local/bin/vtls004-after <<SH
#!/usr/bin/env bash
old=$(cat "$out/serial")
for ((i = 0; i < 270; i++)); do
  now=\$(echo | timeout 8 openssl s_client -connect 127.0.0.1:443 -servername $name 2>/dev/null |
    openssl x509 -noout -serial -issuer -startdate -enddate 2>/dev/null | tr '\n' ' ')
  [[ \$now == serial=* && \$now != "serial=\$old "* ]] && break
  sleep 10
done
address=\$(getent hosts $name | cut -d' ' -f1)
{
  echo "old serial=\$old"
  echo "now \$now"
  echo "booted \$(uptime -s)"
  journalctl -u nca -u 'nca-ingress*' -b --no-pager -o short-iso-precise | grep -iE 'acme|certificate|challenge|order'
} 2>&1 | python3 -I /usr/local/bin/vtls004-redact.py "\$address" | aws s3 cp --quiet - $at/after
# As JSON: the table cuts an event's data short, and \`renewed\` is in it.
nca --json events --types 'certificate.*' 2>&1 | python3 -I /usr/local/bin/vtls004-redact.py "\$address" |
  aws s3 cp --quiet - $at/after-events
vtls004-state 2>&1 | python3 -I /usr/local/bin/vtls004-redact.py "\$address" | aws s3 cp --quiet - $at/after-state
SH
  sudo install -d /etc/systemd/system/nca.service.d
  printf '[Service]\nExecStartPre=/usr/local/bin/vtls004-address %s\nTimeoutStartSec=1200\n' "$name" |
    sudo tee /etc/systemd/system/nca.service.d/vtls004.conf >/dev/null
  if [ "$server" = staging ]; then
    # Rehearsal only, never in production: at the next start the certificate counts as due, so that the whole
    # path of a real renewal is walked in minutes. Due is `renew_at`, and an hour after it was issued.
    sudo install -m 755 /dev/stdin /usr/local/bin/vtls004-due <<'PY'
#!/usr/bin/env python3
import os, sqlite3, sys
marker = "/var/lib/vtls004-was-due"
if not os.path.exists(marker):
    db = sqlite3.connect("/var/lib/nca/state.db", timeout=30)
    with db:
        n = db.execute("UPDATE automatic_certificate SET renew_at = 0, issued_at = issued_at - 7200000 "
                       "WHERE domain = ? AND id IS NOT NULL", (sys.argv[1],)).rowcount
    print(f"rehearsal: {n} certificate made due")
    open(marker, "w").close()
PY
    printf 'ExecStartPre=/usr/local/bin/vtls004-due %s\n' "$name" |
      sudo tee -a /etc/systemd/system/nca.service.d/vtls004.conf >/dev/null
  fi
  printf '[Unit]\nAfter=nca.service\n[Service]\nType=oneshot\nEnvironment=HOME=/root\nExecStart=/usr/local/bin/vtls004-after\n[Install]\nWantedBy=multi-user.target\n' |
    sudo tee /etc/systemd/system/vtls004-after.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable -q vtls004-after.service
fi
say "machine part done, failed=$failed"
exit "$failed"
