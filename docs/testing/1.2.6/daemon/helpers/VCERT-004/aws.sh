#!/usr/bin/env bash
# VCERT-004 on a test machine: its fixed tests and its live part (scripts/live/vcert_more.py), on three Docker machines.
# minutes: 70
. docs/testing/1.2.6/daemon/helpers/shared/older-a/common.sh
sudo apt-get install -y -q python3-cryptography >/dev/null
# VCERT-005 (backup and restore) is not this record: its last part is skipped.
VCERT_MORE_D_UNTIL=0 timeout 1800 python3 "$LIVE/vcert_more.py" "$NCA_BIN" "$RECORD_OUT/live" >"$RECORD_OUT/live.log" 2>&1
rows "$RECORD_OUT/live/results.json" VCERT-004
verdict "VCERT-004 live observations" "$?" "scripts/live/vcert_more.py"
fixed_tests authorization_and_secrecy

# A remark, no sentence of the row and no part of the verdict: with a program that only root may run (mode 0700),
# `nca setup` on a fresh machine and the ingress after it.
cluster nca-bl-mode 172.31.244
if "$HOME/nca123/bin/live" prepare >"$RECORD_OUT/mode-0700.log" 2>&1; then
    m=$LIVE_PREFIX-m1
    ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$m")
    docker cp "$NCA_BIN" "$m:/usr/local/bin/nca"
    docker exec "$m" sh -c 'chown root:root /usr/local/bin/nca && chmod 0700 /usr/local/bin/nca'
    mode=$(docker exec "$m" stat -c '%a %U' /usr/local/bin/nca)
    # the output of setup holds the key: it is dropped
    timeout 300 docker exec "$m" nca --json setup --name mode --advertise "$ip:7400" >/dev/null 2>&1
    status=$?
    sleep 15
    units=$(docker exec "$m" systemctl list-units --plain --no-legend --state=running 'nca-ingress@*' | awk '{print $1}' | tr '\n' ' ')
    program=$(docker exec "$m" sh -c 'p=$(pgrep -nf "nca ingress --numbe[r]"); [ -n "$p" ] && stat -c "%a" "$(readlink /proc/$p/exe)" && readlink /proc/$p/exe' | tr '\n' ' ')
    code=$(curl -s -m 5 -o /dev/null -w '%{http_code}' "http://$ip:80/")
    echo "REMARK nca at mode $mode: nca setup exit $status; ingress units running: ${units:-none}; the program they run (mode, path): ${program:-none}; port 80 answers $code" |
        tee -a "$RECORD_OUT/mode-0700.log"
    "$HOME/nca123/bin/live" clean >/dev/null 2>&1
else
    echo "REMARK mode 0700 not observed: the fixture did not start"
fi
finish
