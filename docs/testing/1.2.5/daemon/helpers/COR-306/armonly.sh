# An image with an arm64 manifest only, in the cluster's registry. Usage (cluster up): bash armonly.sh
set -eu
port=$(docker port "$LIVE_PREFIX-registry" 5000/tcp | head -1); d=$(mktemp -d)
echo x >"$d/x"; printf 'FROM scratch\nCOPY x /x\nCMD ["/x"]\n' >"$d/Dockerfile"
DOCKER_BUILDKIT=1 docker build --platform linux/arm64 --provenance=false -t "127.0.0.1:${port##*:}/live/armonly:1" "$d" 2>&1 | tail -2
docker push "127.0.0.1:${port##*:}/live/armonly:1" | tail -1
docker manifest inspect --insecure -v "127.0.0.1:${port##*:}/live/armonly:1" | grep -E '"architecture"' || true
