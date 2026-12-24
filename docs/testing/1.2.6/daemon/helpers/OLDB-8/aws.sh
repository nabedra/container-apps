#!/usr/bin/env bash
# minutes: 35
# timed: yes
# judged: no
# build: head 3d1b31d61
# build: control 5b7df656ffd70ac7bfdfb10cde59e87e79b0c337
# A SMOKE run, not a record: REC-019's parts on the head of release/1.2.6. Removed again after the run.
export NCA_BIN=$NCA_BIN_head
echo "head: $("$NCA_BIN" --version) $(sha256sum "$NCA_BIN" | cut -c1-16)"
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

sed -e 's/^round product .*/round product "$PRODUCT" "n1 a1 c1 e1 f1" "$OUT\/product"/' \
    -e 's/^round mutant .*/round mutant "$HOME\/nca123\/rel\/mut-REC-019" "a1 e1" "$OUT\/control"/' \
    docs/testing/1.2.6/daemon/helpers/REC-019/aws.sh >"$HOME/rec019-smoke.sh"
bash "$HOME/rec019-smoke.sh"
