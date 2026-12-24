#!/usr/bin/env bash
# minutes: 110
# timed: yes
# judged: no
# The repository's fixed test suites (the `test` job of ci.yml), each test program by itself, on a machine
# nobody else uses. Records only; a failed program runs once more alone, to tell a flake from a defect.
set -u
sudo apt-get install -y -q build-essential cmake pkg-config curl >/dev/null
curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal --default-toolchain none >/dev/null 2>&1
. ~/.cargo/env
rustup toolchain install "$(sed -n 's/^channel *= *"\(.*\)"/\1/p' rust-toolchain.toml)" --profile minimal --component clippy --component rustfmt >/dev/null 2>&1
export CARGO_INCREMENTAL=0 CARGO_PROFILE_DEV_DEBUG=0 CARGO_PROFILE_TEST_DEBUG=0
cd daemon
cargo fmt --all -- --check >"$RECORD_OUT/fmt.log" 2>&1 && echo "fmt: clean" || echo "fmt: differs"
cargo test --locked --features integration-faults --no-run >"$RECORD_OUT/build.log" 2>&1 || { tail -40 "$RECORD_OUT/build.log"; echo "the tests do not build"; exit 1; }
echo "built after ${SECONDS}s"
sed -n 's/^ *Executable .*(\(.*\))$/\1/p' "$RECORD_OUT/build.log" >"$RECORD_OUT/programs"
one() { timeout 1500 "$1" >"$2" 2>&1; }
while read -r program; do
  name=$(basename "$program" | sed 's/-[0-9a-f]*$//'); log=$RECORD_OUT/$name.log; began=$SECONDS
  if one "$program" "$log"; then state=ok; else
    state="FAILED ($(grep -E '^test .*FAILED$' "$log" | awk '{print $2}' | tr '\n' ' '))"
    if one "$program" "$log.again"; then state="$state, passes alone the second time"; else
      state="$state, AGAIN ($(grep -E '^test .*FAILED$' "$log.again" | awk '{print $2}' | tr '\n' ' '))"; fi
  fi
  echo "$name: $state, $((SECONDS - began))s, $(grep -E '^test result' "$log" | tail -1 | cut -c1-90)"
done <"$RECORD_OUT/programs"
cd ../sdk/python && python3 -m unittest discover -s tests >"$RECORD_OUT/sdk.log" 2>&1; echo "sdk: $(tail -1 "$RECORD_OUT/sdk.log")"
echo "done after ${SECONDS}s"
