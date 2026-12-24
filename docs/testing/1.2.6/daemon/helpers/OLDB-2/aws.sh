#!/usr/bin/env bash
# minutes: 45
# judged: no
# A SMOKE run, not a record: nothing here is counted. It shows that the parts of the older records' checks come
# up on 1.2.6. Removed again after the run.

echo "=== a binary only root can execute (install -m 700), then nca setup"
sudo install -m 700 "$NCA_BIN" /usr/local/bin/nca
sudo nca setup >/dev/null 2>&1 </dev/null; echo "OBS nca setup exit $?"
sleep 20
echo "OBS port 80 with mode 700: $(curl -s -o /dev/null -m 10 -w '%{http_code}' http://127.0.0.1/)"
sudo journalctl -u 'nca-ingress*' -o cat --no-pager | grep -iE "denied|EXEC|fail" | sort | uniq -c | head -6
sudo cat /var/lib/nca/ingress.json 2>/dev/null; echo
sudo nca machines 2>&1 | head -5
sudo chmod 755 /usr/local/bin/nca; sudo systemctl restart nca; sleep 20
echo "OBS port 80 after chmod 755: $(curl -s -o /dev/null -m 10 -w '%{http_code}' http://127.0.0.1/)"
sudo nca uninstall --purge >/dev/null 2>&1; echo "uninstall --purge exit $?"; sudo rm -f /usr/local/bin/nca
H=docs/testing/1.2.6/daemon/helpers
sed -e 's/^for s in "chk enrolled" .*; do$/for s in "chk enrolled" workload control; do/' \
    -e 's/fixture enrolled workload daemons machine removed/fixture enrolled workload/' $H/SEC-001/aws.sh >"$HOME/sec001-smoke.sh"
RECORD_OUT=$RECORD_OUT/sec001 bash -c 'mkdir -p "$RECORD_OUT"; bash "$HOME/sec001-smoke.sh"'
sed 's/^KEEP=1 timeout 1500 bash/STAGES=deploy,inventory,post KEEP=1 timeout 1500 bash/' $H/SEC-014/aws.sh >"$HOME/sec014-smoke.sh"
RECORD_OUT=$RECORD_OUT/sec014 bash -c 'mkdir -p "$RECORD_OUT"; bash "$HOME/sec014-smoke.sh"'
