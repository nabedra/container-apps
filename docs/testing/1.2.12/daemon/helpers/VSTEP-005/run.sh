#!/usr/bin/env bash
# VSTEP-005, all of it: ./run.sh OUT. For a try: SEED=1 RUNS=3 PART=0.02 ./run.sh OUT
# (1) to (4) and the control take a few minutes on 6 cores. (5) waits for a quiet machine.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
out=$(mkdir -p "$1" && cd "$1" && pwd)
seed=${SEED:-1212005} threads=${THREADS:-6} runs=${RUNS:-100} part=${PART:-1}
export CARGO_TARGET_DIR=${CARGO_TARGET_DIR:-$here/target}
cd "$here"
# The same versions of everything as in the daemon.
cp ../../../../../../daemon/Cargo.lock .
nice -n 19 cargo build --offline --release -j "$threads"
program=$CARGO_TARGET_DIR/release/vstep-005
rule=../../../../../../daemon/src/ingress
{
    echo "commit $(git rev-parse HEAD), daemon/ is tree $(git rev-parse HEAD:./../../../../../../daemon)"
    echo "changed in daemon/: $(git status --porcelain ../../../../../../daemon | wc -l) files"
    echo "git hash of daemon/src/ingress/rule.rs $(git hash-object $rule/rule.rs)"
    echo "git hash of daemon/src/ingress/trial.rs $(git hash-object $rule/trial.rs)"
    echo "sha256 of the program $(sha256sum < "$program" | cut -d ' ' -f 1)"
    rustc --version
    uname -srm
    grep -m 1 'model name' /proc/cpuinfo
} > "$out/environment.txt"

# The control runs the daemon's own text, letter by letter.
"$program" control > "$out/rule-of-1.2.6.rs"
python3 - "$out/rule-of-1.2.6.rs" $rule <<'PY' | tee -a "$out/environment.txt"
import pathlib, re, sys
text, rule = pathlib.Path(sys.argv[1]).read_text(), pathlib.Path(sys.argv[2])
items = re.split(r"^// (from \S+|around it)\n", text, flags=re.M)[1:]
items = [(h[5:], t) for h, t in zip(items[::2], items[1::2]) if h != "around it"]
for name, item in items:
    first = re.sub(r"[({<:].*", "", item.splitlines()[0].strip().removeprefix("pub(super) "))
    assert "\n" + item in (rule / name).read_text(), f"{first} is not the text of {name}"
    print(f"the control has {first}, {len(item.splitlines())} lines, as {name} has it")
assert len(items) == 11
PY

date -u '+(1)-(4) %FT%TZ' >> "$out/environment.txt"
nice -n 19 "$program" rules "$seed" "$threads" "$runs" "$part" "$out"
date -u '+ended %FT%TZ' >> "$out/environment.txt"

# (5) alone: with no other timed check, at a load below 8. The second lock is the harness's.
exec 8> "${LOCK:-$HOME/nca1212.lock}" 9> "${TMPDIR:-/tmp}/nca-timed.lock"
flock 8
flock 9
until awk '{ exit $1 >= 8 }' /proc/loadavg; do sleep 5; done
date -u "+(5) %FT%TZ, load $(cat /proc/loadavg)" >> "$out/environment.txt"
"$program" cost | tee "$out/cost.txt"
date -u "+ended %FT%TZ, load $(cat /proc/loadavg)" >> "$out/environment.txt"
