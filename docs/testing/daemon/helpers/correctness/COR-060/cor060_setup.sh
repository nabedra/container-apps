#!/usr/bin/env bash
# COR-060 fixture (tester): one public TLS registry (5101) and one private TLS basic-auth registry
# (5102) on the live network, each backed by a plain registry:2.8.3 and fronted by Caddy.
set -euo pipefail
P=${LIVE_PREFIX:-bbt-jobs}
SUB=${LIVE_SUBNET_PREFIX:-172.31.242}
NET=$P-net
W=${W:-$HOME/bbt-work/cor060}
mkdir -p "$W"; cd "$W"
openssl req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.pem -subj /CN=bbt-ca -days 2 2>/dev/null
openssl req -newkey rsa:2048 -nodes -keyout srv.key -out srv.csr -subj /CN=reg 2>/dev/null
printf 'subjectAltName=IP:%s.23\n' "$SUB" > ext.cnf
openssl x509 -req -in srv.csr -CA ca.pem -CAkey ca.key -CAcreateserial -out srv.pem -days 2 -extfile ext.cnf 2>/dev/null
chmod 644 srv.key
HASH=$(docker run --rm caddy:2.10.2 caddy hash-password --plaintext 'bbt-secret-pw')
cat > Caddyfile <<EOF
{
	auto_https off
}
https://:5101 {
	tls /c/srv.pem /c/srv.key
	log {
		output stdout
	}
	reverse_proxy $SUB.21:5000
}
https://:5102 {
	tls /c/srv.pem /c/srv.key
	log {
		output stdout
	}
	basic_auth {
		bbtuser $HASH
	}
	reverse_proxy $SUB.22:5000
}
EOF
docker run -d --name $P-regA --network $NET --ip $SUB.21 -p 127.0.0.1:5611:5000 registry:2.8.3 >/dev/null
docker run -d --name $P-regB --network $NET --ip $SUB.22 -p 127.0.0.1:5612:5000 registry:2.8.3 >/dev/null
docker run -d --name $P-regfront --network $NET --ip $SUB.23 -v "$W:/c:ro" caddy:2.10.2 caddy run --config /c/Caddyfile >/dev/null
sleep 4
for m in ${MACHS:-m1 m2 m3}; do
  for port in 5101 5102; do
    docker exec $P-$m mkdir -p /etc/docker/certs.d/$SUB.23:$port
    docker cp ca.pem $P-$m:/etc/docker/certs.d/$SUB.23:$port/ca.crt
  done
done
docker tag busybox:stable 127.0.0.1:5611/app:v1
docker tag busybox:stable 127.0.0.1:5612/app:v1
docker push -q 127.0.0.1:5611/app:v1
docker push -q 127.0.0.1:5612/app:v1
echo fixture ready
