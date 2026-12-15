#!/usr/bin/env bash
# COR-027: a client container whose libc runs the 1.2.2 CLI (the fixture's own client has glibc 2.36),
# with two users, alice and bob, each with an own HOME and no contexts file.
set -euo pipefail
P=${LIVE_PREFIX:-nca-bl-cor027}; S=${LIVE_SUBNET_PREFIX:-172.31.246}
docker rm -f "$P-cli" >/dev/null 2>&1 || true
docker run -d --name "$P-cli" --network "$P-net" --ip "$S.31" --cpus 1 --memory 512m \
  python:3.14-slim-trixie sleep infinity >/dev/null
docker cp "${NCA_BIN:-$(cat ~/nca123/rel/CURRENT)}" "$P-cli:/usr/local/bin/nca"
docker exec "$P-cli" sh -c 'useradd -m alice && useradd -m bob && nca --version && ls /run/nca 2>&1; id'
