#!/usr/bin/env bash
# VFAST-001 on a test machine (scripts/aws/check), with VSTART-001's samples, which are its part (1):
# the product, then 1.2.3 (part 1) and 1.2.4. The names under rel are the ones second/driver.sh asks for.
# minutes: 100
# timed: yes
# judged: no
# build: v123 e7db1b6f2c53ae30b2929443d2b2bf3d31d0f67d
# build: v124 573ac3c523a27337ced78e3afb02e4b2fccc8b1b
set -euo pipefail
here=$(dirname "$0")
for image in caddy:2.11.3 caddy:2.10.2; do docker pull -q "$image"; done
sudo apparmor_parser -R /etc/apparmor.d/wg # it keeps wg of 1.2.4 and older from reading its key
mkdir -p ~/nca127/rel ~/nca127/reports
ln -sf "$NCA_BIN" ~/nca127/rel/nca-125-6b8e39dc
ln -sf "$NCA_BIN_v123" ~/nca127/rel/nca-main-e7db1b6f
ln -sf "$NCA_BIN_v124" ~/nca127/rel/nca-124-573ac3c5
bash "$here/second/driver.sh" "$RECORD_OUT/run" 2>&1 | tee "$RECORD_OUT/driver.log"
python3 "$here/second/report.py" "$RECORD_OUT/run" | tee "$RECORD_OUT/report.log"
[ "$(grep -c 'run.sh exit 0' "$RECORD_OUT/driver.log")" = 3 ] || { echo "a part did not run to its end"; exit 1; }
