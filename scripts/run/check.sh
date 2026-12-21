#!/usr/bin/env bash
# Runs a record's command (written by command.py) with `bash -e` from the root of the product checkout,
# with RECORD_OUT set to an empty output directory. The console copy of the output has anything that
# looks like a key replaced; the file copy (check.log) is raw and is scanned before any upload.
#
# The result is the command's exit status. Many committed run.sh scripts keep the status of their
# steps in a file instead (`echo "run exit ${PIPESTATUS[0]}" >> "$OUT/uptime.txt"`) and exit 0, so a
# line "<step> exit <n>" with n other than 0 in a .txt file of RECORD_OUT also fails the check.
#
# Writes the check's own result lines (CHECK, STEP, RESULT, SUMMARY, PASS, FAIL, REQUIRED, VERDICT,
# CONTROL and the "<step> exit <n>" lines) and the timings to the job summary.
# Usage: check.sh PRODUCT_ROOT RECORD_DIR      (RECORD_DIR holds command.sh; out/ and check.log go there)
set -uo pipefail
product=$(realpath "$1")
dir=$(realpath "$2")
summary=${GITHUB_STEP_SUMMARY:-/dev/null}
export RECORD_OUT=$dir/out
mkdir -p "$RECORD_OUT"

redact() {
  sed -u -E 's/nca_v1\.[A-Za-z0-9_-]{16}[A-Za-z0-9_.-]*/[redacted]/g
    s/nca_[a-z]*_?[0-9a-f]{12}_[A-Za-z0-9]{16}[A-Za-z0-9]*/[redacted]/g
    s/-----BEGIN [A-Z ]*PRIVATE KEY-----/[redacted]/g'
}

cd "$product"
start=$(date +%s)
bash -e "$dir/command.sh" 2>&1 < /dev/null | tee "$dir/check.log" | redact
rc=${PIPESTATUS[0]}
seconds=$(($(date +%s) - start))
printf 'check_seconds=%s\n' "$seconds" >>"$dir/timings.txt"

exit_lines=$(grep -rhsE --include='*.txt' '^[A-Za-z0-9_.-]+ exit [0-9]+$' "$RECORD_OUT" || true)
failed_steps=$(printf '%s\n' "$exit_lines" | grep -E ' exit [1-9][0-9]*$' || true)
verdict=PASS
if [ "$rc" -ne 0 ]; then
  verdict="FAIL (the command exited $rc)"
elif [ -n "$failed_steps" ]; then
  verdict="FAIL (the check recorded: $(printf '%s' "$failed_steps" | tr '\n' ';'))"
  rc=1
fi

pattern='^(\[[^]]*\] *)?(CHECK|STEP|RESULT|SUMMARY|PASS|FAIL|FAILED|REQUIRED|VERDICT|CONTROL)\b'
{
  printf '### Check: %s\n\n' "$verdict"
  printf 'Check time %d min %02d s (cluster preparation and enrolment included, when the command does them).\n\n' \
    $((seconds / 60)) $((seconds % 60))
  printf 'Result lines of the check:\n\n```text\n'
  { grep -aE "$pattern" "$dir/check.log"; printf '%s\n' "$exit_lines"; } | grep -v '^$' |
    cut -c1-600 | head -n 300 | redact
  printf '```\n'
  if [ "$rc" -ne 0 ]; then
    printf '\nLast 60 lines of the output:\n\n```text\n'
    tail -n 60 "$dir/check.log" | cut -c1-600 | redact
    printf '```\n'
  fi
} >>"$summary"

printf '%s\n' "$verdict"
exit "$rc"
