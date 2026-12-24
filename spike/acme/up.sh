set -u
P=nca-128b
docker rm -f $P-pebble $P-dns >/dev/null 2>&1
docker network create $P-net --subnet 10.97.128.0/24 >/dev/null 2>&1
docker run -d --name $P-dns --network $P-net --ip 10.97.128.3 ghcr.io/letsencrypt/pebble-challtestsrv:latest -defaultIPv6 "" -defaultIPv4 10.97.128.1 -http01 "" -https01 "" -tlsalpn01 "" -doh ""
cat > ~/nca128/b/.run/pebble/config.json <<'J'
{"pebble":{"listenAddress":"0.0.0.0:14000","managementListenAddress":"0.0.0.0:15000",
"certificate":"test/certs/localhost/cert.pem","privateKey":"test/certs/localhost/key.pem",
"httpPort":5002,"tlsPort":5001,"ocspResponderURL":"","externalAccountBindingRequired":false,
"domainBlocklist":["blocked-domain.example"],"retryAfter":{"authz":3,"order":5},"keyAlgorithm":"ecdsa",
"profiles":{"default":{"description":"the default","validityPeriod":7776000},"shortlived":{"description":"short","validityPeriod":518400},"minutes":{"description":"6 minutes","validityPeriod":360}}}}
J
docker run -d --name $P-pebble --network $P-net --ip 10.97.128.2 -e PEBBLE_VA_NOSLEEP=1 -e PEBBLE_WFE_NONCEREJECT=${NONCEREJECT:-5} -e PEBBLE_AUTHZREUSE=${AUTHZREUSE:-50} -v ~/nca128/b/.run/pebble/config.json:/c.json:ro ghcr.io/letsencrypt/pebble:latest -config /c.json -dnsserver 10.97.128.3:8053 -strict=${STRICT:-false}
sleep 2; docker logs $P-pebble 2>&1 | tail -20
docker cp $P-pebble:/test/certs/pebble.minica.pem ~/nca128/b/.run/pebble/minica.pem
docker image inspect ghcr.io/letsencrypt/pebble:latest --format '{{json .Config.Labels}} {{.Created}}'
curl -sk https://10.97.128.2:14000/dir | python3 -m json.tool
docker info 2>/dev/null | grep -i "operating system\|server version"
date -u
