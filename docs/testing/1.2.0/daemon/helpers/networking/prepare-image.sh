#!/usr/bin/env bash
# Publish the cached fixture Python image to the loopback-mapped fixture registry.
set -euo pipefail

prefix=${LIVE_PREFIX:-nca-v3check}
image=python:3.11-slim-bookworm
port=$(docker port "$prefix-registry" 5000/tcp)
[[ $port =~ ^127\.0\.0\.1:[0-9]+$ ]]
ref=$port/live/python:3.11
docker image inspect "$image" >/dev/null
docker tag "$image" "$ref"
trap 'docker image rm "$ref" >/dev/null' EXIT
docker push "$ref"
