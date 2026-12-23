#!/usr/bin/env bash
# IDM-001 on a GitHub-hosted Ubuntu runner: the runner itself is the machine. See EXPECTED.md.
#   run.sh product OUT     `sudo nca setup` run again and again on the runner
#   run.sh control OUT     the same first steps with the build of control.patch, on a runner of its own
#
# Through .github/workflows/record.yml:
#   gh workflow run record.yml --ref check/125-IDM-001-runner -f record=IDM-001 -f ref=check/125-IDM-001-runner \
#     -f command='bash docs/testing/1.2.5/daemon/helpers/IDM-001/runner/run.sh product "$RECORD_OUT"'
set -euo pipefail
mode=${1:?product or control}
mkdir -p "${2:?output directory}"
out=$(cd "$2" && pwd)
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=$(cd "$here/../../../../../../.." && pwd)
product_sha=3b5e15ada0f87cafcbd99911d75ec3fcf58ade64
[ "$mode" = product ] || [ "$mode" = control ] || { echo "product or control" >&2; exit 2; }
[ "${RUNNER_ENVIRONMENT:-}" = github-hosted ] || { echo "only for a GitHub-hosted runner: it sets up NCA on this host" >&2; exit 2; }

echo "RESULT runner: $(. /etc/os-release && echo "$PRETTY_NAME"), kernel $(uname -r), $(nproc) CPUs, RUNNER_ENVIRONMENT=$RUNNER_ENVIRONMENT, image ${ImageOS:-?} ${ImageVersion:-?}"
echo "RESULT runner: PID 1 is $(ps -p 1 -o comm=), $(systemctl --version | head -1), is-system-running: $(systemctl is-system-running || true)"
echo "RESULT run: ${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-}"
git -C "$root" cat-file -e "$product_sha^{commit}" 2>/dev/null || git -C "$root" fetch -q --depth=1 origin "$product_sha"
echo "RESULT commit built: $(git -C "$root" rev-parse HEAD); files that differ from $product_sha outside docs/: [$(git -C "$root" diff --name-only "$product_sha" HEAD -- . ':!docs' | tr '\n' ' ')]"

missing=()
for pair in wg:wireguard-tools nft:nftables ip:iproute2 sqlite3:sqlite3 openssl:openssl; do
    if sudo sh -c "command -v ${pair%:*}" >/dev/null; then
        echo "RESULT runner program ${pair%:*}: present on the image"
    else
        echo "RESULT runner program ${pair%:*}: missing, installing ${pair#*:}"
        missing+=("${pair#*:}")
    fi
done
if [ ${#missing[@]} -gt 0 ]; then
    sudo apt-get update -qq
    sudo apt-get install -y -qq --no-install-recommends "${missing[@]}" >/dev/null
fi

built=$(cat "$HOME/nca123/rel/CURRENT")
echo "RESULT product binary: sha256 $(sha256sum "$built" | cut -c1-64), $("$built" version)"
binary=$built
if [ "$mode" = control ]; then
    wt=${RUNNER_TEMP:?}/idm001-control
    git -C "$root" worktree add -q --detach "$wt" HEAD
    git -C "$wt" apply "$here/control.patch"
    start=$SECONDS
    (cd "$wt/daemon" && CARGO_TARGET_DIR="$root/daemon/target" cargo build --release --locked) >"$out/build-control.log" 2>&1 ||
        { tail -30 "$out/build-control.log"; exit 1; }
    mkdir -p "$HOME/idm001-bin"
    install -m 0755 "$root/daemon/target/release/nca" "$HOME/idm001-bin/nca-control"
    binary=$HOME/idm001-bin/nca-control
    echo "RESULT control binary: built in $((SECONDS - start)) s, sha256 $(sha256sum "$binary" | cut -c1-64), $("$binary" version)"
fi
sudo install -m 0755 "$binary" /usr/local/bin/nca

# The app image, from a registry on the runner: no pull from outside during a counted part.
docker run -d --name idm001-registry -p 127.0.0.1:5000:5000 registry:2.8.3 >/dev/null
timeout 60 sh -c 'until curl -fsS --noproxy "*" http://127.0.0.1:5000/v2/ >/dev/null 2>&1; do sleep 1; done'
docker tag busybox:stable 127.0.0.1:5000/live/busybox:stable
docker push -q 127.0.0.1:5000/live/busybox:stable >/dev/null

journal() {
    sudo journalctl -u nca -u nca-update-guard --no-pager -o short-precise 2>&1 |
        sed -E 's/nca_v1\.[A-Za-z0-9_.=-]+/<admin key>/g; s/ncal_[A-Za-z0-9_-]+/<link token>/g; s/ncaj_[A-Za-z0-9_=-]+/<join token>/g' \
            >"$out/journal-runner.log" || true
}
trap journal EXIT

python3 -I -B "$here/check.py" "$mode" "$binary" "$out"
