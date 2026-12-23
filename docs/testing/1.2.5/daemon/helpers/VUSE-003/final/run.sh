#!/usr/bin/env bash
# VUSE-003 on the commit that ships, on a GitHub runner (record.yml). See EXPECTED.md.
# Usage, from the root of the checkout:  run.sh check|control OUT_DIR
# check:   the three tests of daemon/tests/v3_usage_backlog.rs; exits with cargo's status.
# control: the outage test on a tree with the mutant patch; exits 0 when that test failed on the
#          changed rows of usage_outbox, as the record says it must.
set -uo pipefail
mode=$1
out=$(realpath -m "$2")
mkdir -p "$out"
patch=docs/testing/1.2.3/daemon/helpers/VUSE-003/cut-record-while-undelivered.patch
args=(--locked --features integration-faults --test v3_usage_backlog)

say() { printf '[%s] %s\n' "$(date -u +%FT%TZ)" "$*" | tee -a "$out/run.log"; }

say "mode $mode, commit $(git rev-parse HEAD), nproc $(nproc), $(. /etc/os-release && echo "$PRETTY_NAME")"
say "uptime:$(uptime)"
# The product must be F's: the tree hashes of 982a4fc9.
while read -r dir want; do
  got=$(git rev-parse "HEAD:$dir")
  say "tree $dir $got (F has $want)"
  [ "$got" = "$want" ] || { say "STEP product differs from F in $dir"; exit 3; }
done <<'TREES'
daemon 162e70bc205d74b0ad05d7131145c102758962c7
sdk c3798eec6217f4727abc6ff4b966dd7d8053a545
scripts 03371ab0c7f332ea77da0a58bd10e1b1e6deb6cb
aws-handler 33e42eff3fb5331c12d10a8931f4f4996fc64035
TREES
say "shipping binary built by the workflow: $(sha256sum daemon/target/release/nca | cut -d' ' -f1), $(stat -c %s daemon/target/release/nca) bytes, $(daemon/target/release/nca --version)"
sha256sum daemon/tests/v3_usage_backlog.rs "$patch" | tee -a "$out/run.log"

filter=()
case $mode in
  check) filter=(--nocapture --test-threads=1) ;;
  control)
    git apply "$patch" || { say "STEP the mutant patch does not apply"; exit 3; }
    git diff -- daemon/src | tee "$out/applied.diff"
    filter=(--nocapture a_receiver_that_is_down)
    ;;
  *) echo "usage: run.sh check|control OUT_DIR" >&2; exit 2 ;;
esac

cd daemon
say "build start: cargo test ${args[*]} --no-run"
cargo test "${args[@]}" --no-run 2>&1 | tee "$out/build.log"
[ "${PIPESTATUS[0]}" = 0 ] || { say "STEP build failed"; exit 4; }
binary=$(sed -n 's/.*Executable tests\/v3_usage_backlog\.rs (\(.*\))$/\1/p' "$out/build.log")
say "test binary $binary sha256 $(sha256sum "$binary" | cut -d' ' -f1)"

say "test start: cargo test ${args[*]} -- ${filter[*]}; uptime:$(uptime)"
cargo test "${args[@]}" -- "${filter[@]}" 2>&1 | tee "$out/test.log"
status=${PIPESTATUS[0]}
say "test end, cargo status $status; uptime:$(uptime)"
cd ..

grep -aE '^test [a-z_]+ \.\.\.|test [a-z_]+ \.\.\. |^test result|^(ok|FAILED)$' "$out/test.log" | tee -a "$out/run.log"
say "lines starting OK: $(grep -ac '^OK ' "$out/test.log"), lines starting FAIL: $(grep -ac '^FAIL ' "$out/test.log")"

if [ "$mode" = check ]; then
  exit "$status"
fi
git checkout -q -- daemon/src
grep -a '^OBS  window ' "$out/test.log" >"$out/windows.txt"
say "control_test_status=$status"
if [ "$status" != 0 ] && grep -aq '^FAIL .*rows of usage_outbox changed' "$out/test.log"; then
  say "CONTROL caught: the outage test failed on the changed rows of usage_outbox"
  exit 0
fi
say "CONTROL not caught"
exit 1
