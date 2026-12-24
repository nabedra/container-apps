source "$(dirname "$0")/env.sh"
test -z "$(git status --porcelain --untracked-files=no)"
git apply --check "$CONTROL"
git apply --check "$SHARED/to-127.patch"
mkdir "$HOME/build"
git rev-parse HEAD > "$HOME/build/ref"
git archive HEAD daemon LICENSE README.md | tar -xf - -C "$HOME/build"
case ${1:-ship} in
  ship) ;;
  fast) export CARGO_PROFILE_RELEASE_LTO=false CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16 ;;
  *) exit 2 ;;
esac
function build_one {
  echo "building $1 ($(date +%T))"
  (cd "$HOME/build/daemon"
   nice -n 10 cargo build --release --locked --offline --bin nca -j 6 --quiet
   cp "$CARGO_TARGET_DIR/release/nca" "$HOME/build/$1"
   "$HOME/build/$1" --version)
  echo "built $1 ($(date +%T))"
}
build_one a
(cd "$HOME/build" && git apply "$base/upd/$SHARED/to-127.patch")
build_one b
(cd "$HOME/build" && git apply -R "$base/upd/$SHARED/to-127.patch" && git apply "$base/upd/$CONTROL")
build_one control
