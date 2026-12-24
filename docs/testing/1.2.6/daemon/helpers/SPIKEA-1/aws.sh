#!/usr/bin/env bash
# The experiment of package 3: the throwaway ingress beside Caddy 2.11.3. It judges nothing.
# minutes: 60
# timed: yes
# judged: no
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
sudo apt-get install -y -q wrk nghttp2-client >/dev/null
echo "127.0.0.1 plain.test tls.test" | sudo tee -a /etc/hosts >/dev/null
for image in caddy:2.11.3 coredns/coredns:1.13.1; do docker image inspect $image >/dev/null 2>&1 || docker pull -q $image; done
mkdir -p ~/spike
for pair in caddy:2.11.3=/usr/bin/caddy coredns/coredns:1.13.1=/coredns; do
  id=$(docker create "${pair%%=*}"); docker cp -q "$id:${pair#*=}" ~/spike/; docker rm "$id" >/dev/null
done
sudo setcap -r ~/spike/caddy 2>/dev/null || true
bash "$here/bench.sh" "$NCA_BIN" ~/spike "$RECORD_OUT"
