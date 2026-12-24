#!/usr/bin/env bash
# The static part of "nothing may add a key or skip a check": the API document, the routes and the
# environment and options read by the daemon. Run in a clone of the product commit; no cluster.
# The command line and the SDK's names are recorded by run.sh (help_walk.sh, sdk_names.py).
cd "$(dirname "$0")/../../../../../../.." || exit 1
WORDS='key|signature|signing|sign\b|skip|verify|verified|trust|insecure|force|updates_from|sha256|checksum|downgrade'

echo "== docs/api/v3.md, section Updates: lines with a search word"
awk '/^## Updates/ {f = 1} /^## Quotas/ {f = 0} f {print NR": "$0}' docs/api/v3.md | grep -iE "$WORDS" | cut -c1-260
echo "== docs/api/v3.md: every route line that names update, release or key"
grep -nE '(GET|PUT|POST|PATCH|DELETE) +/v3/[^ |`]*' docs/api/v3.md | grep -iE 'update|release|key|trust|sign' | cut -c1-220
echo "== routes registered in daemon/src/api"
grep -rhoE '\.(route|nest|nest_service)\(\s*[^,]+,' daemon/src/api | sort -u
grep -rhE -A2 '\.route(_service)?\($' daemon/src/api | grep -oE '"/[^"]*"|[A-Z_]+_PATH' | sort -u
echo "== paths of release, key or trust among them"
grep -rnE '"/[^"]*(update|release|trust|sign|keys?)[^"]*"' daemon/src/api | cut -c1-200
echo "== the updates declaration on the wire"
grep -n -B4 -A8 'pub struct Updates' daemon/src/v2/wire.rs
echo "== environment variables, options and configuration read in daemon/src/update"
grep -rnE 'env::|env!\(|var_os|getenv|option_env|NCA_[A-Z_]+|clap|cfg\.[a-z_]+|cfg!\(|cfg\(feature' daemon/src/update
echo "== where the trusted keys and the checks are defined and used"
grep -rnE 'TRUSTED_KEYS|release-keys|release_keys|Release::verified|\.verify\(\)|\.accepts\(' daemon/src daemon/build.rs 2>/dev/null
echo "== cargo features"
awk '/^\[features\]/ {f = 1; print; next} /^\[/ {f = 0} f' daemon/Cargo.toml
