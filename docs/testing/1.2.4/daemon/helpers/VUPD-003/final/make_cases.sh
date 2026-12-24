#!/usr/bin/env bash
# The releases of VUPD-003's cases, in $CASES (default ~/nca127/rel/t-u3/cases). Uses the shared
# fixture's signer; the test key and the "other" key stay in ~/nca127/keys and are never printed.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
S=$HERE/../../shared/final
UPD=$HOME/nca127/rel/updF
CASES=${CASES:-$HOME/nca127/rel/f-u3/cases}
KEYS=$HOME/nca127/keys
B=$UPD/B

rm -rf "$CASES"
mkdir -p "$CASES"

good() { bash "$S/releases.sh" sign "$B" "${2:-1.2.6}" "$1" --updates-from "${3:-1.2.5}"; }

bash "$S/releases.sh" sign "$B" 1.2.6 "$CASES/c1" --key t-u3-other --updates-from 1.2.5

good "$CASES/c2"
cp "$CASES/c2/release.json" "$CASES/c2.signed.json"
sed -i 's/"version": "1\.2\.6"/"version": "1.2.9"/' "$CASES/c2/release.json"
echo "c2: bytes that differ from the signed release.json: $(cmp -l "$CASES/c2.signed.json" "$CASES/c2/release.json" | wc -l)"

good "$CASES/c3"
rm "$CASES/c3/release.json.sig"

good "$CASES/c4"
python3 -I - "$CASES/c4/nca-linux-amd64" <<'PY'
import sys
with open(sys.argv[1], "r+b") as f:
    f.seek(0, 2)
    at = f.tell() // 2
    f.seek(at)
    byte = f.read(1)[0]
    f.seek(at)
    f.write(bytes([byte ^ 1]))
PY
echo "c4: bytes that differ from B: $(cmp -l "$B" "$CASES/c4/nca-linux-amd64" | wc -l)"

good "$CASES/c5"
full=$(stat -c %s "$B")
truncate -s $((full / 2)) "$CASES/c5/nca-linux-amd64"
printf '{"full": %s, "half": %s}\n' "$full" $((full / 2)) >"$CASES/sizes.json"

good "$CASES/c6a" 1.2.4 1.2.5
good "$CASES/c6b" 1.2.5 1.2.5
good "$CASES/c7" 1.2.6 1.2.4

good "$CASES/c9"
python3 -I - "$CASES/c9/release.json" <<'PY'
import sys
with open(sys.argv[1], "r+b") as f:
    body = f.read()
    f.write(b" " * (104_857_600 - len(body)))
PY
openssl pkeyutl -sign -rawin -inkey "$KEYS/test.key" -in "$CASES/c9/release.json" -out "$CASES/c9.sig"
base64 -w0 "$CASES/c9.sig" >"$CASES/c9/release.json.sig"
openssl pkeyutl -verify -rawin -pubin -inkey "$KEYS/test.pub.pem" \
    -in "$CASES/c9/release.json" -sigfile "$CASES/c9.sig"
rm "$CASES/c9.sig" "$CASES/c2.signed.json"
chmod 644 "$CASES"/c*/*

# What is served, for the record. Signatures are public, keys are not here.
(cd "$CASES" && for d in c*/; do for f in "$d"*; do
    printf '%s %s %s\n' "$(sha256sum "$f" | cut -d' ' -f1)" "$(stat -c %s "$f")" "$f"
done; done) | tee "$CASES/files.txt"
for d in c1 c2 c3 c4 c5 c6a c6b c7; do
    [ ! -f "$CASES/$d/release.json" ] || { echo "== $d release.json"; cat "$CASES/$d/release.json"; }
done
