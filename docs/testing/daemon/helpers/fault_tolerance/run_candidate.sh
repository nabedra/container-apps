#!/usr/bin/env bash
# Run after the isolated laptop timing window releases the host.
set -euo pipefail
umask 077

root=$1
mode=${2:-all}
followup="$root/followup"
out="$followup/fault"
stock="$followup/f510c3d5a2e4"
fixture=docs/testing/daemon/helpers/fault_tolerance/fault_models.rs
export RUST_TEST_THREADS=1

run_one() {
    local executable=$1 scenario=$2 output=$3 seconds=$4 source_digest=$5 result=0
    {
        printf 'start=%s\n' "$(date -u +%FT%TZ)"
        sha256sum "$executable"
        printf 'test=%s\ncap_seconds=%s\nproduct_source_sha256=%s\n' "$scenario" "$seconds" "$source_digest"
        /usr/bin/time -p timeout --kill-after=8s "$seconds" "$executable" --exact "$scenario" --nocapture || result=$?
        printf 'exit=%s\n' "$result"
    } > "$output" 2>&1
    grep -E '^(test=|FT[0-9]|IDM[0-9]|EDGE-029|test result:|real |exit=)' "$output"
}

source_manifest=$(sha256sum "$followup/f510c3d5a2e4.sha256" | cut -d' ' -f1)
if [[ "$mode" != candidate-only ]]; then
    stock_bin=$(jq -r 'select(.target.name=="review_manual_scale" and .executable!=null)|.executable' "$followup/perf-test-bins.jsonl")
    if [[ -z "$stock_bin" ]]; then
        stock_bin=$(jq -r 'select(.target.name=="review_manual_scale" and .executable!=null)|.executable' "$followup/core-test-bins.jsonl")
    fi
    test -x "$stock_bin"
    edge_case=$("$stock_bin" --list | awk -F': ' '/: test$/ {print $1}')
    test "$(printf '%s\n' "$edge_case" | wc -l)" -eq 1
    run_one "$stock_bin" "$edge_case" "$out/model-edge029-stock.log" 90 "$source_manifest"
fi
if [[ "$mode" == edge-only ]]; then
    exit 0
fi

scratch=${NCA_FT_CANDIDATE_DIRECTORY:-}
if [[ -z "$scratch" ]]; then
    scratch=$(mktemp -d "$out/fault-candidate.XXXXXX")
else
    [[ "$(dirname "$scratch")" == "$out" && "$(basename "$scratch")" == fault-candidate.* ]]
fi
source="$scratch/source"
if [[ ! -d "$source" ]]; then
    cp -a --reflink=auto "$stock" "$source"
fi
{
    for product in daemon/src/webhooks/mod.rs daemon/src/state/webhook.rs; do
        diff -u --label "a/$product" --label "b/$product" "$stock/$product" "$product" || test "$?" -eq 1
        cp "$product" "$source/$product"
    done
} > "$out/ft034-product.patch"
test -s "$out/ft034-product.patch"
cp "$fixture" "$source/daemon/tests/followup_fault_models.rs"
cd "$source/daemon"
rustfmt --edition 2024 --config skip_children=true tests/followup_fault_models.rs
{
    printf 'clean_source_manifest_sha256=%s\n' "$source_manifest"
    sha256sum "$out/ft034-product.patch" src/webhooks/mod.rs src/state/webhook.rs tests/followup_fault_models.rs
} > "$out/ft034-candidate-inputs.txt"
candidate_manifest=$(sha256sum "$out/ft034-candidate-inputs.txt" | cut -d' ' -f1)
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$HOME/.cache/nabedra-pr1-target}"
timeout --kill-after=15s 280 cargo test --locked --jobs 2 --test followup_fault_models --no-run --message-format=json \
    > "$out/model-bins-candidate.jsonl" 2> "$out/model-build-candidate.err"
bin=$(jq -r 'select(.target.name=="followup_fault_models" and .executable != null)|.executable' "$out/model-bins-candidate.jsonl")
test -x "$bin"
for scenario in legacy_eight_attempt_dead_letter_replays_and_keeps_cursor \
                one_declined_event_dead_letters_and_later_events_arrive \
                stable_runtime_and_regular_resync_have_no_duplicate_transitions \
                repeated_resume_retains_occurrence_due_between_requests; do
    run_one "$bin" "$scenario" "$out/model-$scenario-candidate.log" 75 "$candidate_manifest"
done
